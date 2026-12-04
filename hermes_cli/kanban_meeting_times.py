"""Offer meeting candidates in explicit work windows using delegated Outlook free/busy information."""

from datetime import datetime, timedelta, timezone
import json
import re

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_commitments import detail
from hermes_cli.kanban_graph_identity import mapped_organization, verify_organization
from hermes_cli.kanban_graph_sources import GRAPH, _segment
from hermes_cli.kanban_outlook_sources import _timestamp
from hermes_cli.kanban_passage_review import display_review, operator_terminal


def _addresses(value):
    result = []
    for part in value.split(","):
        address = part.strip().casefold()
        if (len(address) > 254 or not address.isprintable()
                or not re.fullmatch(r"[^\s@,;<>]+@[^\s@,;<>]+", address)):
            raise ValueError("Enter each selected participant's complete email address, separated by commas")
        if address not in result:
            result.append(address)
    return result


def _utc_time(value):
    return {"dateTime": value.astimezone(timezone.utc).replace(tzinfo=None).isoformat(), "timeZone": "UTC"}


def _observed_time(item):
    if not isinstance(item, dict) or item.get("timeZone") != "UTC" or not isinstance(item.get("dateTime"), str):
        return None
    try:
        stamp = datetime.fromisoformat(item["dateTime"].replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is not None and stamp.utcoffset() != timedelta():
        return None
    return stamp.replace(tzinfo=timezone.utc)


def _all_free(suggestion, participants):
    if suggestion.get("organizerAvailability") != "free":
        return False
    availabilities = suggestion.get("attendeeAvailability")
    if not isinstance(availabilities, list):
        return False
    observed = set()
    for row in availabilities:
        if not isinstance(row, dict) or row.get("availability") != "free":
            return False
        person = row.get("attendee")
        identity = person.get("emailAddress") if isinstance(person, dict) else None
        address = identity.get("address") if isinstance(identity, dict) else None
        if not isinstance(address, str):
            return False
        normalized = address.strip().casefold()
        if normalized in observed:
            return False
        observed.add(normalized)
    return observed == participants


def suggestions(graph, participants, windows, minutes):
    duration = timedelta(minutes=minutes)
    query = {
        "attendees": [{"type": "required", "emailAddress": {"address": address}} for address in participants],
        "timeConstraint": {"activityDomain": "work", "timeSlots": [
            {"start": _utc_time(start), "end": _utc_time(end)} for start, end in windows]},
        "meetingDuration": f"PT{minutes}M", "minimumAttendeePercentage": 100,
        "isOrganizerOptional": False, "returnSuggestionReasons": False, "maxCandidates": 10,
    }
    result = graph.find_meeting_times(query)
    matches, rejected = {}, 0
    required = set(participants)
    now = datetime.now(timezone.utc)
    for row in result["meetingTimeSuggestions"]:
        if not isinstance(row, dict) or not _all_free(row, required):
            rejected += 1
            continue
        slot = row.get("meetingTimeSlot")
        if not isinstance(slot, dict):
            rejected += 1
            continue
        start, end = _observed_time(slot.get("start")), _observed_time(slot.get("end"))
        if start is None or end is None or start < now or end - start != duration:
            rejected += 1
            continue
        window = next(((left, right) for left, right in windows if left <= start and end <= right), None)
        if window is None:
            rejected += 1
            continue
        left, right = window
        tz = left.tzinfo if left.utcoffset() == right.utcoffset() else timezone.utc
        matches[start, end] = {"start": start.astimezone(tz).isoformat(), "end": end.astimezone(tz).isoformat()}
    reason = result.get("emptySuggestionsReason")
    if reason not in ("attendeesUnavailable", "attendeesUnavailableOrUnknown", "locationsUnavailable",
                      "organizerUnavailable", "unknown"):
        reason = None
    return {"status": "candidates" if matches else "no_confirmed_candidate", "checked_at": now.isoformat(),
            "candidates": [matches[slot] for slot in sorted(matches)],
            "required_participants": len(required), "unconfirmed_or_out_of_window": rejected,
            "provider_reason": reason if not matches else None}


def review_meeting_times(graph_session, connect, tenant, task):
    with operator_terminal() as ask:
        board = kb.get_current_board()
        if task:
            with connect(board=board) as conn:
                detail(conn, task, tenant)
        graph = graph_session()
        organization = mapped_organization(tenant, "outlook_work_organizations")
        verify_organization(graph._json, organization)
        account = graph._json(GRAPH + "/me?$select=id,mail,userPrincipalName")
        _segment(account.get("id"))
        display_review({"tenant": tenant, "organization_id": organization, "account_id": account["id"],
                        "organizer": account.get("mail") or account.get("userPrincipalName")})
        attendees = _addresses(ask("필수 참여자 이메일 주소 (주최자 제외, 쉼표 구분)"))
        own = {v.casefold() for v in (account.get("mail"), account.get("userPrincipalName")) if isinstance(v, str)}
        if own.intersection(attendees):
            raise ValueError("The signed-in organizer is included automatically")
        minutes = int(ask("회의 소요 시간 (분)"))
        if minutes < 1:
            raise ValueError("Choose a positive meeting duration in minutes")
        windows = []
        while True:
            left = ask("허용할 근무 구간 시작 (UTC 오프셋 포함, Enter=입력 마침)")
            if not left:
                break
            start, end = _timestamp(left), _timestamp(ask("근무 구간 종료 (UTC 오프셋 포함)"))
            if (end - start).total_seconds() < minutes * 60:
                raise ValueError("Each selected working window must fit the requested duration")
            windows.append((start, end))
        if not windows:
            return
        display_review({"required_attendees": attendees, "duration_minutes": minutes,
                        "windows": [{"start": left.isoformat(), "end": right.isoformat()} for left, right in windows]})
        if ask("이 참여자와 근무 구간의 가용성을 Microsoft 365에 조회하려면 yes") != "yes":
            return
        result = suggestions(graph, attendees, windows, minutes)
        display_review(result)
        if task:
            display_review({"board": board, "task_id": task, "tenant": tenant})
            if ask("참여자 주소를 제외한 후보 시간과 확인 시각을 이 업무 카드에 기록하려면 yes") == "yes":
                with connect(board=board) as conn, kb.write_txn(conn):
                    card = detail(conn, task, tenant)
                    kb._append_event(conn, task, "meeting_candidates_reviewed",
                                     {k: result[k] for k in ("checked_at", "status", "candidates", "required_participants")}
                                     | {"owner": card["owner"], "tenant": tenant, "duration_minutes": minutes})


def card_candidates(conn, task, tenant):
    card = detail(conn, task, tenant)
    row = conn.execute("SELECT created_at,payload FROM task_events WHERE task_id=? AND kind='meeting_candidates_reviewed' "
                       "AND json_extract(payload,'$.owner')=? AND json_extract(payload,'$.tenant')=? ORDER BY id DESC LIMIT 1",
                       (task, card["owner"], tenant)).fetchone()
    now = datetime.now(timezone.utc)
    if not row:
        return {"task_id": task, "status": "no_shared_review", "as_of": now.isoformat()}
    review = json.loads(row["payload"])
    remaining = [slot for slot in review["candidates"] if _timestamp(slot["start"]) > now]
    return {"task_id": task, "status": "saved_availability_snapshot", "checked_at": review["checked_at"],
            "shared_at": kb._to_epoch(row["created_at"]), "as_of": now.isoformat(),
            "observed_status": review["status"], "duration_minutes": review["duration_minutes"],
            "required_participants": review["required_participants"], "upcoming_candidates": remaining,
            "elapsed_candidates": len(review["candidates"]) - len(remaining)}
