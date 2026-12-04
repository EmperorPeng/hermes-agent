"""Read user-selected OneDrive and SharePoint files using a delegated Microsoft Graph session."""

import json
import re
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from gateway.attachment_privacy import AttachmentPrivacyError, validate_attachment_name
from hermes_cli import kanban_db as kb
from hermes_cli.kanban_document_sources import require_open_plan, store_source_snapshot


GRAPH = "https://graph.microsoft.com/v1.0"
FIELDS = "id,name,size,eTag,lastModifiedDateTime,file,folder,remoteItem,parentReference,deleted"
_JSON_LIMIT = 4 * 1024 * 1024


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GraphRequestError(ValueError):
    def __init__(self, status):
        super().__init__(f"Microsoft file request failed (HTTP {status})")
        self.status = status


def collect_graph_items(read_json, url, *, limit, validate_id, service):
    """Collect unique items from delegated list responses, checking for continuation loops."""
    if limit < 1:
        raise ValueError("Supply a positive result limit")
    pages, items = set(), set()
    results = []
    while url:
        if not isinstance(url, str) or url in pages:
            raise ValueError(f"{service} returned an invalid continuation")
        pages.add(url)
        page = read_json(url)
        if not isinstance(page.get("value"), list):
            raise ValueError(f"Invalid {service} collection")
        for row in page["value"]:
            if not isinstance(row, dict):
                raise ValueError(f"Invalid {service} item")
            validate_id(row.get("id"))
            if row["id"] in items:
                continue
            if len(results) == limit:
                return results, True
            items.add(row["id"])
            results.append(row)
        url = page.get("@odata.nextLink")
    return results, False


def _segment(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9!,._~-]{1,512}", value) or value in (".", ".."):
        raise ValueError("Expected a Microsoft Graph resource ID")
    return quote(value, safe="")


def _file(item, drive):
    if (not isinstance(item, dict) or not isinstance(item.get("file"), dict)
            or any(item.get(key) is not None for key in ("folder", "remoteItem", "deleted"))
            or (item.get("parentReference") or {}).get("driveId") != drive):
        return None
    name = item.get("name")
    if not isinstance(name, str) or not name.strip() or "/" in name or "\\" in name:
        return None
    validate_attachment_name(name)
    _segment(item.get("id"))
    if not item.get("eTag") or type(item.get("size")) is not int or item["size"] < 0:
        return None
    return {"drive_id": drive, "item_id": item["id"], "name": name, "etag": item["eTag"],
            "size": item["size"], "last_modified": item.get("lastModifiedDateTime")}


class GraphFiles:
    def __init__(self, token):
        if not token or not token.isascii() or any(c.isspace() or not c.isprintable() for c in token):
            raise ValueError("Supply a delegated Graph access token on standard input")
        self._token = token
        self._opener = build_opener(_NoRedirect())

    def _request(self, url, limit, *, graph=True, content=False, prefer=None, media_type=None, meeting_query=None):
        parts = urlsplit(url)
        if graph:
            if not url.startswith(GRAPH + "/") or parts.netloc != "graph.microsoft.com" or parts.fragment:
                raise ValueError("Invalid Microsoft Graph continuation URL")
            headers = {"Authorization": "Bearer " + self._token}
            if prefer:
                headers["Prefer"] = prefer
            if media_type:
                headers["Accept"] = media_type
        else:
            host = parts.hostname or ""
            if (parts.scheme != "https" or parts.username is not None or parts.password is not None
                    or parts.port not in (None, 443) or parts.fragment
                    or not host.endswith((".sharepoint.com", ".1drv.com", ".onedrive.com"))):
                raise ValueError("Graph returned an unsupported file download location")
            headers = {}
        body = None
        if meeting_query is not None:
            if not graph or url != GRAPH + "/me/findMeetingTimes":
                raise ValueError("Meeting availability can only be queried for the delegated organizer")
            body = json.dumps(meeting_query).encode("utf-8")
            headers["Content-Type"] = "application/json"
        try:
            with self._opener.open(Request(url, headers=headers, data=body), timeout=30) as response:
                if response.status != 200:
                    raise ValueError(f"Unexpected file service response (HTTP {response.status})")
                if media_type and response.headers.get_content_type() != media_type:
                    raise ValueError("Graph returned a different representation of the selected source")
                data = response.read(limit + 1)
        except HTTPError as exc:
            with exc:
                if graph and content and exc.code == 302 and exc.headers.get("Location"):
                    return self._request(exc.headers["Location"], limit, graph=False)
                raise GraphRequestError(exc.code) from None
        except (URLError, OSError, HTTPException):
            raise ValueError("Could not read the Microsoft file service response") from None
        if len(data) > limit:
            raise ValueError("Microsoft file service response exceeds the size limit")
        return data

    def _json(self, url, *, prefer=None):
        result = json.loads(self._request(url, _JSON_LIMIT, prefer=prefer))
        if not isinstance(result, dict):
            raise ValueError("Invalid Microsoft Graph response")
        return result

    def find_meeting_times(self, query):
        data = self._request(GRAPH + "/me/findMeetingTimes", _JSON_LIMIT, meeting_query=query,
                             prefer='outlook.timezone="UTC"', media_type="application/json")
        result = json.loads(data)
        if not isinstance(result, dict) or not isinstance(result.get("meetingTimeSuggestions"), list):
            raise ValueError("Invalid meeting availability response")
        return result

    def require_user(self):
        # The /me namespace requires delegated authentication. Listing drives uses file permissions.
        response = self._json(GRAPH + "/me/drives?$select=id&$top=1")
        if not isinstance(response.get("value"), list):
            raise ValueError("Unable to confirm delegated file access")

    def compare_source(self, version):
        origin = version["origin"]
        try:
            drive, item_id = origin["drive_id"], origin["item_id"]
            uri = GRAPH + "/drives/" + _segment(drive) + "/items/" + _segment(item_id)
            if uri != origin["uri"]:
                raise ValueError("The recorded source location and item ID disagree")
            item = _file(self._json(uri + "?$select=" + FIELDS), drive)
            if not item or item["item_id"] != item_id:
                raise ValueError("Could not identify the recorded file in this drive")
        except GraphRequestError as exc:
            # A 404 can also conceal an item to which this user no longer has access.
            return {"status": "unavailable", "http_status": exc.status}
        except (ValueError, KeyError) as exc:
            return {"status": "unavailable", "error": str(exc)}
        matches = item["etag"] == origin["etag"] and item["size"] == version["size"]
        return {"status": "match" if matches else "changed", "expected_etag": origin["etag"],
                "observed_etag": item["etag"], "observed_size": item["size"], "last_modified": item["last_modified"]}

    def search(self, query, *, drive=None, site=None, limit=30):
        if not query.strip() or limit < 1:
            raise ValueError("Supply a search term and a positive result limit")
        if drive is not None and site is not None:
            raise ValueError("Select one drive or one site for this search")
        if drive or site:
            self.require_user()
        if not drive:
            scope = "/sites/" + _segment(site) if site else "/me"
            drive = self._json(GRAPH + scope + "/drive?$select=id").get("id")
        base = GRAPH + "/drives/" + _segment(drive) + "/root/search(q='"
        url = base + quote(query.replace("'", "''"), safe="") + "')?$select=" + FIELDS
        results = []
        seen_pages = set()
        seen_items = set()
        while url:
            if url in seen_pages:
                raise ValueError("Graph repeated a search page")
            seen_pages.add(url)
            page = self._json(url)
            if not isinstance(page.get("value"), list):
                raise ValueError("Invalid Graph file search response")
            for item in page["value"]:
                try:
                    match = _file(item, drive)
                except AttachmentPrivacyError:
                    continue
                if match and match["item_id"] not in seen_items:
                    if len(results) == limit:
                        return {"drive_id": drive, "matches": results, "more": True}
                    seen_items.add(match["item_id"])
                    results.append(match)
            url = page.get("@odata.nextLink")
        return {"drive_id": drive, "matches": results, "more": False}

    def selected_file(self, drive, item_id, etag):
        uri = GRAPH + "/drives/" + _segment(drive) + "/items/" + _segment(item_id)
        self.require_user()
        metadata_url = uri + "?$select=" + FIELDS
        raw = self._json(metadata_url)
        item = _file(raw, drive)
        if not item or item["item_id"] != item_id:
            raise ValueError("The selected item is not a regular file in this drive")
        if etag is not None and item["etag"] != etag:
            raise ValueError("The selected file changed after the search")
        if item["size"] > kb.KANBAN_ATTACHMENT_MAX_BYTES:
            raise ValueError("The remote file exceeds the board attachment limit")
        data = self._request(uri + "/content", item["size"], content=True)
        if len(data) != item["size"] or _file(self._json(metadata_url), drive) != item:
            raise ValueError("The selected file changed during download")
        origin = {"uri": uri, "provider": "microsoft-graph", "drive_id": drive, "item_id": item_id,
                  "etag": item["etag"], "last_modified": item["last_modified"]}
        mime = raw["file"].get("mimeType") or "application/octet-stream"
        return item["name"], data, mime, origin

    def capture(self, conn, task_id, drive, item_id, etag, author):
        require_open_plan(conn, task_id)
        name, data, mime, origin = self.selected_file(drive, item_id, etag)
        return store_source_snapshot(conn, task_id, name, data, mime, origin, author)
