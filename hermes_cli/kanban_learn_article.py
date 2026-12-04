"""Inspect the canonical location, freshness metadata and content of a public Learn article."""

import hashlib
from html.parser import HTMLParser
from http.client import HTTPException
import re
from urllib.error import HTTPError
from urllib.parse import urljoin
from urllib.request import ProxyHandler, Request, build_opener

from hermes_cli.kanban_graph_sources import _NoRedirect
from hermes_cli.kanban_learn import article_url
from hermes_cli.kanban_operator_review import review_digest


class _Article(HTMLParser):
    def __init__(self):
        super().__init__()
        self.meta = {}
        self.canonical = None
        self.in_main = False
        self.content_depth = 0
        self.text = []
        self.hidden = False

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        if tag == "meta":
            key = (attr.get("name") or attr.get("property") or "").lower()
            if key in ("og:title", "ms.date", "updated_at", "gitcommit", "document_id"):
                self.meta[key] = attr.get("content")
        elif tag == "link" and "canonical" in (attr.get("rel") or "").lower().split():
            self.canonical = attr.get("href")
        elif tag == "main":
            self.in_main = True
        elif self.in_main and tag == "div" and (self.content_depth or "content" in (attr.get("class") or "").split()):
            self.content_depth += 1
        elif tag in ("script", "style"):
            self.hidden = True

    def handle_endtag(self, tag):
        if tag == "main":
            self.in_main = False
            self.content_depth = 0
        elif tag == "div" and self.content_depth:
            self.content_depth -= 1
        elif tag in ("script", "style"):
            self.hidden = False

    def handle_data(self, data):
        if self.content_depth and not self.hidden:
            self.text.append(data)


class LearnHttpError(ValueError):
    def __init__(self, status, location):
        super().__init__(f"Microsoft Learn article unavailable (HTTP {status}). Select a current article URL.")
        self.status = status
        self.location = location


def inspect_article(url, *, excerpt=False):
    selected = article_url(url)
    request = Request(selected, headers={"Accept": "text/html"})
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    limit = 4 * 1024 * 1024
    try:
        with opener.open(request, timeout=20) as response:
            if response.status != 200 or response.headers.get_content_type() != "text/html":
                raise ValueError("Microsoft Learn did not return an HTML article")
            body = response.read(limit + 1)
    except HTTPError as exc:
        with exc:
            location = None
            if exc.code in (301, 302, 303, 307, 308) and exc.headers.get("Location"):
                try:
                    location = article_url(urljoin(selected, exc.headers["Location"]))
                except ValueError:
                    pass
            raise LearnHttpError(exc.code, location) from None
    except (OSError, HTTPException):
        raise ValueError("Could not read the selected Microsoft Learn article") from None
    if len(body) > limit:
        raise ValueError("Microsoft Learn article exceeds 4 MiB")
    page = _Article()
    page.feed(body.decode("utf-8-sig"))
    page.close()
    canonical = article_url(page.canonical)
    content = " ".join(" ".join(page.text).split())
    if not page.meta.get("document_id") or not page.meta.get("og:title") or not content:
        raise ValueError("The page did not expose a published Learn document identity, title and article content")
    commit = re.search(r"/(?:blob|commit)/([a-fA-F0-9]{40})(?:/|$)", page.meta.get("gitcommit") or "")
    metadata = {"selected_url": selected, "canonical_url": canonical, "title": page.meta["og:title"],
                "document_id": page.meta["document_id"], "editorial_date": page.meta.get("ms.date"),
                "updated_at": page.meta.get("updated_at"), "source_commit": commit.group(1) if commit else None,
                "content_sha256": hashlib.sha256(content.encode()).hexdigest()}
    result = {**metadata, "revision": review_digest(metadata)}
    if excerpt:
        from hermes_cli import kanban_db as kb
        result["excerpt"] = kb.redact_review_value(content)[:240]
    return result
