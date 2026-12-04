"""Capture a selected message or calendar occurrence from the signed-in user's own mailbox."""

from datetime import datetime, timezone
import hashlib
from html.parser import HTMLParser
import json
from math import ceil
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
    def __init__(self, graph, *, show_account=False):
        self.graph = graph
        fields = "id,userPrincipalName,displayName" if show_account else "id"
        self.account = graph._json(GRAPH + "/me?$select=" + fields)
        self.mailbox_id = self.account.get("id")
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

    def _calendar_intervals(self, start, end, extra_fields=""):
        params = {"startDateTime": start.isoformat(), "endDateTime": end.isoformat(),
                  "$select": "id,start,end,showAs,isCancelled" + extra_fields}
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
            yield row, tuple(bounds)

    def busy_periods(self, start, end):
        for row, bounds in self._calendar_intervals(start, end, ",responseStatus"):
            if (row.get("responseStatus") or {}).get("response") != "declined":
                yield bounds

    def attention_periods(self, start, end):
        for row, (begin, finish) in self._calendar_intervals(start, end, ",isOnlineMeeting,responseStatus"):
            if (row.get("responseStatus") or {}).get("response") == "declined":
                continue
            if row.get("showAs") == "oof":
                mode = "away"
            elif row.get("showAs") == "busy":
                mode = "meeting" if row.get("isOnlineMeeting") is True else "busy"
            else:
                continue
            left, right = max(start, begin), min(end, finish)
            if left < right:
                yield (int(left.timestamp()), ceil(right.timestamp()), mode)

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

    def selected_snapshot(self, kind, mailbox, item_id, change_key):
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
        origin = {"uri": uri, "provider": "outlook", "kind": kind, "mailbox_id": mailbox, "item_id": item_id,
                  "change_key": change_key, "last_modified": item.get("lastModifiedDateTime")}
        return snapshot, origin

    def capture(self, conn, task_id, kind, mailbox, item_id, change_key, author):
        require_open_plan(conn, task_id)
        snapshot, origin = self.selected_snapshot(kind, mailbox, item_id, change_key)
        data = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8")
        suffix = hashlib.sha256(origin["uri"].encode("ascii")).hexdigest()[:16]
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

    def sent_replies(self, mailbox, inquiry_id, reply_id=None):
        """Yield evidence for a directly addressed reply to this specific incoming message."""
        url, _ = self._addresses("mail", mailbox, inquiry_id)
        fields = "id,isDraft,parentFolderId,internetMessageId,conversationId,receivedDateTime,from,replyTo"
        inquiry = self.graph._json(url + "?$select=" + fields, prefer=_PREFER)
        sent_folder = self.graph._json(GRAPH + "/me/mailFolders/sentitems?$select=id", prefer=_PREFER).get("id")
        me = self.graph._json(GRAPH + "/me?$select=id,mail,userPrincipalName")
        if (me.get("id") != mailbox or not sent_folder or inquiry.get("id") != inquiry_id
                or inquiry.get("isDraft") is not False or inquiry.get("parentFolderId") == sent_folder
                or not inquiry.get("internetMessageId") or not inquiry.get("conversationId")):
            raise ValueError("Could not identify an incoming customer inquiry in this mailbox")
        received = _timestamp(inquiry["receivedDateTime"]).astimezone(timezone.utc)

        def addresses(recipients):
            return {address.strip().casefold() for person in recipients
                    if (address := ((person or {}).get("emailAddress") or {}).get("address"))}

        customer = addresses(inquiry.get("replyTo") or [inquiry.get("from")])
        own = {value.strip().casefold() for value in (me.get("mail"), me.get("userPrincipalName")) if value}
        if not customer or not own or not customer - own:
            raise ValueError("Could not distinguish the customer reply address from this mailbox")
        if reply_id:
            candidates = (reply_id,)
        else:
            params = {"$select": "id,conversationId", "$filter": "sentDateTime ge " + received.isoformat(),
                      "$top": 100, "$orderby": "sentDateTime asc"}
            candidates = (row["id"] for row in self._rows("mailFolders/sentitems/messages", params)
                          if row.get("conversationId") == inquiry["conversationId"])
        fields = "id,parentFolderId,isDraft,sentDateTime,internetMessageId,internetMessageHeaders,toRecipients,ccRecipients,from"
        for candidate in candidates:
            reply_url, _ = self._addresses("mail", mailbox, candidate)
            row = self.graph._json(reply_url + "?$select=" + fields, prefer=_PREFER)
            references = {token for header in row.get("internetMessageHeaders") or []
                          if header.get("name", "").casefold() == "in-reply-to"
                          for token in re.findall(r"<[^<>\s]+>", header.get("value", ""))}
            recipients = addresses((row.get("toRecipients") or []) + (row.get("ccRecipients") or []))
            if (row.get("id") != candidate or candidate == inquiry_id or row.get("parentFolderId") != sent_folder
                    or row.get("isDraft") is not False or not row.get("internetMessageId") or not row.get("sentDateTime")
                    or inquiry["internetMessageId"] not in references or not (customer - own) & recipients
                    or not own & addresses([row.get("from")])):
                if reply_id:
                    raise ValueError("The selected message does not establish a sent reply to the customer inquiry")
                continue
            sent = _timestamp(row["sentDateTime"]).astimezone(timezone.utc)
            if sent < received:
                if reply_id:
                    raise ValueError("The reply predates the inquiry")
                continue
            yield {"mailbox_id": mailbox, "inquiry_id": inquiry_id, "reply_id": candidate,
                   "sent_at": sent.isoformat(), "internet_message_id": row["internetMessageId"]}
