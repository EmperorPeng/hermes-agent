"""Capture one selected Teams transcript as versioned document-plan evidence."""

import hashlib
import re
from urllib.parse import quote, urlencode

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_document_sources import require_open_plan, store_source_snapshot
from hermes_cli.kanban_graph_sources import GRAPH, GraphRequestError, _segment


_FORMATS = {"unattributed": ("application/vnd.microsoft.graph.transcript+text", "txt"),
            "attributed": ("text/vtt", "vtt")}


def _id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_+/=~-]{1,2048}", value):
        raise ValueError("Expected an online meeting or transcript resource ID")
    return quote(value, safe="")


class TeamsTranscripts:
    def __init__(self, graph):
        self.graph = graph
        self.user_id = graph._json(GRAPH + "/me?$select=id").get("id")
        _segment(self.user_id)

    def find(self, meeting, use_join_id, limit):
        if limit < 1:
            raise ValueError("Select a positive transcript limit")
        if use_join_id:
            if not re.fullmatch(r"[0-9]{1,32}", meeting):
                raise ValueError("Supply the meeting invitation's numeric join ID without spaces")
            query = urlencode({"$filter": f"joinMeetingIdSettings/joinMeetingId eq '{meeting}'"}, quote_via=quote)
            page = self.graph._json(GRAPH + "/me/onlineMeetings?" + query)
            rows = page.get("value")
            if not isinstance(rows, list) or len(rows) != 1 or page.get("@odata.nextLink"):
                raise ValueError("The join ID did not resolve to exactly one accessible online meeting")
            meeting = rows[0]["id"]
        url = GRAPH + "/me/onlineMeetings/" + _id(meeting) + "/transcripts"
        matches, seen, pages = [], set(), set()
        while url:
            if url in pages:
                raise ValueError("Graph repeated a transcript results page")
            pages.add(url)
            page = self.graph._json(url)
            if not isinstance(page.get("value"), list):
                raise ValueError("Invalid transcript listing from Graph")
            for row in page["value"]:
                if row.get("meetingId") != meeting:
                    raise ValueError("Graph returned a transcript from a different meeting")
                item_id = row.get("id")
                _id(item_id)
                if item_id in seen:
                    continue
                if len(matches) == limit:
                    return {"user_id": self.user_id, "meeting_id": meeting, "matches": matches, "more": True}
                seen.add(item_id)
                matches.append({"transcript_id": item_id, "created_at": row.get("createdDateTime"),
                                "ended_at": row.get("endDateTime")})
            url = page.get("@odata.nextLink")
        return {"user_id": self.user_id, "meeting_id": meeting, "matches": matches, "more": False}

    def _source(self, user, meeting, transcript, representation):
        if user != self.user_id or representation not in _FORMATS:
            raise ValueError("Select the recorded Teams account and transcript format")
        path = "/onlineMeetings/" + _id(meeting) + "/transcripts/" + _id(transcript)
        url = GRAPH + "/me" + path
        item = self.graph._json(url)
        if item.get("id") != transcript or item.get("meetingId") != meeting:
            raise ValueError("Could not identify the selected transcript in this meeting")
        mime, extension = _FORMATS[representation]
        data = self.graph._request(url + "/content", kb.KANBAN_ATTACHMENT_MAX_BYTES, media_type=mime)
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise ValueError("Teams returned an unreadable transcript") from None
        if not text.strip() or (representation == "attributed" and not text.startswith("WEBVTT")):
            raise ValueError("Teams returned an empty or invalid transcript")
        origin = {"provider": "teams-transcript", "user_id": user, "meeting_id": meeting,
                  "transcript_id": transcript, "representation": representation,
                  "uri": GRAPH + "/users/" + _segment(user) + path + "/content",
                  "created_at": item.get("createdDateTime"), "ended_at": item.get("endDateTime")}
        return data, mime, extension, origin

    def capture(self, conn, task_id, user, meeting, transcript, representation, author):
        require_open_plan(conn, task_id)
        data, mime, extension, origin = self._source(user, meeting, transcript, representation)
        key = hashlib.sha256(origin["uri"].encode("ascii")).hexdigest()[:16]
        return store_source_snapshot(conn, task_id, f"teams-transcript-{key}.{extension}", data, mime, origin, author)

    def compare_source(self, version):
        origin = version["origin"]
        try:
            data, _, _, observed = self._source(origin["user_id"], origin["meeting_id"], origin["transcript_id"],
                                                origin["representation"])
            if observed["uri"] != origin["uri"]:
                raise ValueError("The stored Teams transcript location disagrees with the selected IDs")
        except GraphRequestError as exc:
            return {"status": "unavailable", "http_status": exc.status}
        except (KeyError, ValueError) as exc:
            return {"status": "unavailable", "error": str(exc)}
        digest = hashlib.sha256(data).hexdigest()
        return {"status": "match" if digest == version["sha256"] else "changed",
                "observed_sha256": digest, "observed_size": len(data)}
