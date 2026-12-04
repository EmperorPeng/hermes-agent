"""Capture a selected message or calendar occurrence from the signed-in user's own mailbox."""

from datetime import datetime, timezone
import hashlib
from html.parser import HTMLParser
import json
import re
from urllib.parse import quote, urlencode

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_document_sources import require_open_plan, store_source_snapshot
from hermes_cli.kanban_graph_sources import GRAPH, GraphRequestError, _segment


_PREFER = 'IdType="ImmutableId"'
_COLLECTION = {"mail": "messages", "meeting": "events"}
_SUMMARY = {"mail": ("from", "receivedDateTime"), "meeting": ("organizer", "start", "end", "isCancelled")}
_COMMON = ("id", "subject", "changeKey")


class _BodyText(HTMLParser):
    """Read text nodes only. Outlook can return calendar descriptions as HTML."""

    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = []

    def handle_starttag(self, tag, attrs):
        if tag in ("head", "script", "style", "template"):
            self.hidden.append(tag)
        elif not self.hidden and tag in ("br", "p", "div", "li", "tr", "td", "th"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if self.hidden and tag == self.hidden[-1]:
            self.hidden.pop()
        elif not self.hidden and tag in ("p", "div", "li", "tr", "td", "th"):
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def _outlook_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_+/=~-]{1,2048}", value):
        raise ValueError("Expected an immutable Outlook item ID")
    return quote(value, safe="")


def _timestamp(value):
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("Supply the calendar time with a UTC offset")
    return stamp


class OutlookSources:
    def __init__(self, graph):
        self.graph = graph
        self.mailbox_id = graph._json(GRAPH + "/me?$select=id").get("id")
        _segment(self.mailbox_id)

    def _rows(self, path, params, prefer=_PREFER):
        url = GRAPH + "/me/" + path + "?" + urlencode(params, quote_via=quote)
        seen_pages, seen_items = set(), set()
        while url:
            if url in seen_pages:
                raise ValueError("Outlook returned a repeated results page")
            seen_pages.add(url)
            page = self.graph._json(url, prefer=prefer)
            if not isinstance(page.get("value"), list):
                raise ValueError("Invalid Outlook search response")
            for row in page["value"]:
                item_id = row["id"]
                _outlook_id(item_id)
                if item_id in seen_items:
                    continue
                seen_items.add(item_id)
                yield row
            url = page.get("@odata.nextLink")

    def _search(self, kind, path, params, limit, subject=None):
        if limit < 1:
            raise ValueError("Supply a positive result limit")
        fields = (*_COMMON, *_SUMMARY[kind])
        matches = []
        for row in self._rows(path, {**params, "$select": ",".join(fields)}):
            if subject and subject.casefold() not in (row.get("subject") or "").casefold():
                continue
            if len(matches) == limit:
                return {"kind": kind, "mailbox_id": self.mailbox_id, "matches": matches, "more": True}
            matches.append({field: kb.redact_review_value(row.get(field)) if field not in ("id", "changeKey")
                            else row.get(field) for field in fields})
        return {"kind": kind, "mailbox_id": self.mailbox_id, "matches": matches, "more": False}

    def busy_periods(self, start, end):
        params = {"startDateTime": start.isoformat(), "endDateTime": end.isoformat(),
                  "$select": "id,start,end,showAs,isCancelled"}
        for row in self._rows("calendarView", params, prefer=_PREFER + ', outlook.timezone="UTC"'):
            if row.get("isCancelled") or row.get("showAs") == "free":
                continue
            bounds = []
            for key in ("start", "end"):
                value = row.get(key) or {}
                stamp = datetime.fromisoformat(str(value.get("dateTime", "")).replace("Z", "+00:00"))
                if stamp.tzinfo is None:
                    if value.get("timeZone") not in ("UTC", "Etc/UTC"):
                        raise ValueError("Outlook returned an ambiguous calendar time")
                    stamp = stamp.replace(tzinfo=timezone.utc)
                bounds.append(stamp)
            if bounds[1] < bounds[0]:
                raise ValueError("Outlook returned an inverted calendar interval")
            yield tuple(bounds)

    def find_mail(self, query, limit):
        if not query.strip():
            raise ValueError("Supply an Outlook mail search expression")
        return self._search("mail", "messages", {"$search": json.dumps(query, ensure_ascii=False)}, limit)

    def find_meetings(self, start, end, subject, limit):
        if _timestamp(end) <= _timestamp(start):
            raise ValueError("The calendar end must follow the start")
        return self._search("meeting", "calendarView", {"startDateTime": start, "endDateTime": end}, limit, subject)

    def _addresses(self, kind, mailbox, item_id):
        if mailbox != self.mailbox_id or kind not in _COLLECTION:
            raise ValueError("The selected Outlook item belongs to a different mailbox or collection")
        suffix = "/" + _COLLECTION[kind] + "/" + _outlook_id(item_id)
        return GRAPH + "/me" + suffix, GRAPH + "/users/" + _segment(mailbox) + suffix

    def capture(self, conn, task_id, kind, mailbox, item_id, change_key, author):
        require_open_plan(conn, task_id)
        url, uri = self._addresses(kind, mailbox, item_id)
        fields = (*_COMMON, *_SUMMARY[kind], "lastModifiedDateTime", "body")
        item = self.graph._json(url + "?$select=" + ",".join(fields), prefer=_PREFER + ', outlook.body-content-type="text"')
        if item.get("id") != item_id or not item.get("changeKey") or item["changeKey"] != change_key:
            raise ValueError("The selected Outlook revision has changed. Select the current search result.")
        body = item.get("body")
        if (not isinstance(body, dict) or str(body.get("contentType")).casefold() not in ("text", "html")
                or not isinstance(body.get("content"), str)):
            raise ValueError("Outlook did not return a readable body for the selected item")
        snapshot = {field: item.get(field) for field in ("subject", *_SUMMARY[kind])}
        snapshot["source_type"] = "calendar_event" if kind == "meeting" else "mail_message"
        snapshot["original_body_format"] = body["contentType"].lower()
        if snapshot["original_body_format"] == "html":
            parser = _BodyText()
            parser.feed(body["content"])
            parser.close()
            snapshot["body"] = "".join(parser.parts).strip()
        else:
            snapshot["body"] = body["content"]
        data = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8")
        suffix = hashlib.sha256(uri.encode("ascii")).hexdigest()[:16]
        origin = {"uri": uri, "provider": "outlook", "kind": kind, "mailbox_id": mailbox, "item_id": item_id,
                  "change_key": change_key, "last_modified": item.get("lastModifiedDateTime")}
        return store_source_snapshot(conn, task_id, f"outlook-{kind}-{suffix}.json", data, "application/json", origin, author)

    def compare_source(self, version):
        origin = version["origin"]
        try:
            url, uri = self._addresses(origin["kind"], origin["mailbox_id"], origin["item_id"])
            if origin["uri"] != uri:
                raise ValueError("The recorded Outlook item and location disagree")
            item = self.graph._json(url + "?$select=id,changeKey,lastModifiedDateTime", prefer=_PREFER)
            if item.get("id") != origin["item_id"] or not item.get("changeKey"):
                raise ValueError("Could not identify the recorded Outlook revision")
        except GraphRequestError as exc:
            return {"status": "unavailable", "http_status": exc.status}
        except (ValueError, KeyError) as exc:
            return {"status": "unavailable", "error": str(exc)}
        return {"status": "match" if origin["change_key"] == item["changeKey"] else "changed",
                "expected_change_key": origin["change_key"], "observed_change_key": item["changeKey"],
                "last_modified": item.get("lastModifiedDateTime")}
