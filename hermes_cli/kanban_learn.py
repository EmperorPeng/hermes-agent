"""Search public Microsoft Learn documentation with an explicit operator query."""

import asyncio
import json
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from hermes_cli import kanban_db as kb


def article_url(value):
    if not isinstance(value, str) or not value.isascii() or not value.isprintable():
        raise ValueError("Select an HTTPS Microsoft Learn article URL")
    url = urlsplit(value)
    segments = url.path.strip("/").split("/")
    if (url.scheme != "https" or url.netloc != "learn.microsoft.com" or len(segments) < 3
            or not re.fullmatch(r"[a-z]{2,3}-[a-z]{2,4}", segments[0], re.I)
            or segments[1].lower() in ("answers", "users", "community")
            or any(not re.fullmatch(r"[A-Za-z0-9._~(),+-]+", s) or s in (".", "..") for s in segments[1:])):
        raise ValueError("Select an official Microsoft Learn article")
    query = parse_qsl(url.query, keep_blank_values=True)
    if query and (len(query) != 1 or query[0][0] != "view" or not re.fullmatch(r"[A-Za-z0-9._-]+", query[0][1])):
        raise ValueError("Microsoft Learn article URLs may specify a documentation view only")
    return urlunsplit(("https", "learn.microsoft.com", url.path, urlencode(query), ""))


def _matches(result, limit):
    from tools.mcp.common import mcp_field
    if mcp_field(result, "is_error", "isError"):
        raise ValueError("Microsoft Learn search reported an error")
    payloads = []
    structured = mcp_field(result, "structured_content", "structuredContent")
    if structured:
        payloads.append(structured)
    for block in result.content:
        if getattr(block, "type", None) == "text":
            try:
                payloads.append(json.loads(block.text))
            except (ValueError, RecursionError):
                continue
    found, seen = [], set()
    recognized = False
    for payload in payloads:
        if isinstance(payload, dict):
            payload = payload.get("results", [payload] if "contentUrl" in payload else None)
        if not isinstance(payload, list):
            continue
        recognized = True
        for item in payload:
            if not isinstance(item, dict) or not isinstance(item.get("title"), str):
                continue
            try:
                url = article_url(item.get("contentUrl"))
            except ValueError:
                continue
            if url not in seen:
                seen.add(url)
                found.append({"title": kb.redact_review_value(item["title"]), "url": url})
                if len(found) == limit:
                    return found
    if not recognized:
        raise ValueError("Microsoft Learn returned an unrecognized search response")
    return found


async def search(query, limit):
    if not query.strip() or len(query) > 1000 or not query.isprintable() or kb.redact_review_value(query) != query:
        raise ValueError("Enter a public search query of up to 1000 characters without credentials")
    if not 1 <= limit <= 50:
        raise ValueError("Choose a result limit from 1 to 50")
    try:
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client
        from tools.mcp.client import _paginate_full_list, sdk_httpx
        from tools.mcp.common import mcp_field
    except ImportError:
        raise ValueError("Install the Hermes mcp extra to search Microsoft Learn") from None

    failure = "Microsoft Learn search is unavailable"
    try:
        async with asyncio.timeout(45), sdk_httpx().AsyncClient(trust_env=False, follow_redirects=False) as client:
            async with streamable_http_client("https://learn.microsoft.com/api/mcp", http_client=client) as streams:
                async with ClientSession(streams[0], streams[1]) as session:
                    await session.initialize()
                    listing = await _paginate_full_list(session.list_tools, "tools", "microsoft-learn")
                    tool = next((t for t in listing if t.name == "microsoft_docs_search"), None)
                    schema = mcp_field(tool, "input_schema", "inputSchema") if tool else {}
                    properties = (schema or {}).get("properties", {})
                    required = (schema or {}).get("required", [])
                    # Learn has exposed both spellings. Use only an advertised string
                    # parameter and never populate a newly required context field.
                    key = next((name for name in ("query", "question") if properties.get(name, {}).get("type") == "string"
                                and set(required) <= {name}), None)
                    if not key:
                        failure = "Microsoft Learn did not advertise its documentation search query"
                        raise ValueError(failure)
                    result = await session.call_tool(tool.name, arguments={key: query.strip()})
    except Exception:
        raise ValueError(failure) from None
    return _matches(result, limit)
