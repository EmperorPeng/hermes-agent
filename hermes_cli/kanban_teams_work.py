"""Review selected, unattributed Teams transcript cues in a local operator terminal."""

import hashlib
import json
import re

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_graph_identity import mapped_organization, verify_organization
from hermes_cli.kanban_passage_review import choose_actions, display_review, operator_terminal, register_passages
from hermes_cli.kanban_teams_transcripts import TeamsTranscripts


_OFFSET = r"-?\d{2,}:\d{2}:\d{2}\.\d{3}"
_INTERVAL = re.compile(rf"({_OFFSET})\s+-->\s+({_OFFSET})")


def _cues(data):
    """Read Graph's timestamped speaker-free text format, including negative offsets."""
    locations, passages = {}, {}
    interval, lines = None, []
    for line in data.decode("utf-8-sig").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if _INTERVAL.fullmatch(stripped):
            if interval is not None:
                _append_cue(locations, passages, interval, lines)
            interval, lines = stripped, []
        elif interval is None:
            raise ValueError("The transcript does not begin with a supported cue timestamp")
        else:
            lines.append(stripped)
    if interval is not None:
        _append_cue(locations, passages, interval, lines)
    if not passages:
        raise ValueError("The selected transcript contains no readable cues")
    return passages, locations


def _append_cue(locations, passages, interval, lines):
    if not lines:
        raise ValueError("The transcript contains a timestamp without a readable cue")
    number = len(passages) + 1
    locations[number] = f"cue {number} [{interval}]"
    passages[number] = kb.redact_review_value(" ".join(lines))


def review_teams_work(graph_session, connect, args):
    with operator_terminal() as ask:
        graph = graph_session()
        organization = mapped_organization(args.tenant, "teams_work_organizations")
        verify_organization(graph._json, organization)
        teams = TeamsTranscripts(graph)
        if teams.user_id != args.user_id:
            raise ValueError("The selected transcript belongs to a different Teams account")
        board = kb.get_current_board()
        display_review({"board": board, "tenant": args.tenant, "organization_id": organization, "account_id": args.user_id,
                  "meeting_id": args.meeting_id, "transcript_id": args.transcript_id})
        if ask("조직의 동의 요건을 충족했고 이 회의의 화자 이름 없는 전사를 검토하려면 yes") != "yes":
            return
        source_ids = args.user_id, args.meeting_id, args.transcript_id, "unattributed"
        data, _, _, origin = teams._source(*source_ids)
        digest = hashlib.sha256(data).hexdigest()
        passages, locations = _cues(data)
        del data
        display_review({"cues": len(passages), "sha256": digest})
        actions = []
        while True:
            first = ask("검토할 첫 발언 번호 (최대 10개씩 표시, Enter=검토 마침)")
            if not first:
                break
            first = int(first)
            if first not in passages:
                raise ValueError("The selected cue is outside this transcript")
            page = {i: passages[i] for i in range(first, min(len(passages) + 1, first + 10))}
            actions.extend(choose_actions(ask, page, locations=locations))
        if not actions:
            return
        for action in actions:
            display_review(action)
        if ask("선택한 발언의 인용문과 담당 판단을 확인했습니다. 처리하려면 yes") != "yes":
            return
        verify_organization(graph._json, organization)
        current = TeamsTranscripts(graph).compare_source({"origin": origin, "sha256": digest})
        if current["status"] != "match":
            raise ValueError(f"The reviewed transcript is {current['status']}. Reopen it before registering actions.")
        source = {"provider": "teams-transcript",
                  "container_id": json.dumps([args.user_id, args.meeting_id], separators=(",", ":")),
                  "item_id": args.transcript_id, "revision": digest}
        with kb.scoped_current_board(board):
            if kb.get_current_board() != board:
                raise ValueError("The selected board is no longer available")
            with connect(board=board) as conn:
                results = register_passages(conn, source, passages, actions, tenant=args.tenant, board=board,
                                            locations=locations)
        display_review(results)
