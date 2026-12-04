"""Prepare an operator investigation brief and customer reply from locally recorded observations."""

from hermes_cli.kanban_support import DOCUMENTED_PRECEDENCE, customer_case, history, investigation


def prepare_brief(conn, task_id, tenant, evidence_keys):
    case = customer_case(conn, task_id, tenant)
    entries = history(conn, task_id)
    start = max((index for index, row in enumerate(entries) if row["kind"] == "reopen"), default=0)
    episode = entries[start:]
    evidence = [row for row in episode if row["kind"] == "evidence"]
    draft = next((row for row in reversed(episode) if row["kind"] == "reply-draft"), None)

    # Notes can include private runbooks and customer diagnostics. Only explicitly selected
    # wording crosses from evidence into a reply. References stay in the operator's report.
    available = {row["key"]: row for row in entries if row["kind"] == "evidence"}
    selected = []
    for key in dict.fromkeys(evidence_keys):
        if key not in available:
            raise ValueError(f"No evidence with key {key!r} on this customer case")
        selected.append(available[key])

    paragraphs = [draft["summary"]] if draft else []
    if selected:
        if not draft:
            paragraphs.append("안녕하세요. 문의하신 내용에 대한 조사 내용을 공유드립니다.")
        paragraphs.append("\n".join(f"- {row['summary']}" for row in selected))
    by_claim = {}
    for row in evidence:
        by_claim.setdefault(row.get("claim"), []).append({
            "key": row["key"], "source_type": row["source_type"], "reference": row["reference"],
            "summary": row["summary"], "documented_precedence": DOCUMENTED_PRECEDENCE.get(row["source_type"]),
            **({"learn_article": row["learn_article"]} if "learn_article" in row else {}),
        })
    return {
        "task_id": task_id, "title": case["title"], "card_status": case["status"],
        "inquiry": next((row["summary"] for row in reversed(entries) if row["kind"] == "inquiry"), None),
        "investigation": investigation(episode),
        "hypotheses": [row["summary"] for row in episode if row["kind"] == "hypothesis"],
        "evidence_by_claim": [{"claim": claim, "sources": rows} for claim, rows in by_claim.items()],
        "attempts": [{"method": row["method"], "outcome": row["summary"]} for row in episode if row["kind"] == "attempt"],
        "decisions": [{"kind": row["kind"], "summary": row["summary"]} for row in episode
                      if row["kind"] in ("missing-information", "risk", "resume", "resolution", "reopen")],
        "reply": {"body": "\n\n".join(paragraphs) or None, "draft_key": draft["key"] if draft else None,
                  "draft_evidence_keys": draft.get("evidence_keys") if draft else None,
                  "selected_sources": [{"key": row["key"], "source_type": row["source_type"],
                                        "reference": row["reference"]} for row in selected],
                  "entries_since_draft": [row["key"] for row in episode if draft and row["id"] > draft["id"]]},
    }
