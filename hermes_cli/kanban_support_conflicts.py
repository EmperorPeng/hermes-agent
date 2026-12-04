"""Compare explicitly disputed positions using the evidence recorded on a support case."""

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_commitments import _identity, _text


def positions(data):
    if not isinstance(data, list) or len(data) < 2:
        raise ValueError("Describe at least two competing positions, each with its own cited evidence")
    result, cited, statements = [], set(), set()
    for position in data:
        if not isinstance(position, dict) or set(position) != {"statement", "evidence_keys"}:
            raise ValueError("Each position needs its statement and evidence_keys")
        statement = kb.redact_review_value(_text(position["statement"], "disputed statement", 1500))
        keys = position["evidence_keys"]
        if not isinstance(keys, list) or not keys:
            raise ValueError("Cite recorded evidence for each side of the disagreement")
        keys = sorted({_identity(key, "evidence key") for key in keys})
        if statement.casefold() in statements or cited.intersection(keys):
            raise ValueError("Choose distinct positions and distinct observations for each")
        cited.update(keys)
        statements.add(statement.casefold())
        result.append({"statement": statement, "evidence_keys": keys})
    return result


def validate_evidence(conflict, entries):
    evidence = {row["key"]: row for row in entries if row["kind"] == "evidence"}
    for position in conflict["positions"]:
        for key in position["evidence_keys"]:
            row = evidence.get(key)
            if not row or row.get("claim") not in (None, conflict["claim"]):
                raise ValueError("Each position must cite evidence on this case for the same claim")


def comparisons(entries, episode, selected=()):
    from hermes_cli.kanban_support import DOCUMENTED_PRECEDENCE

    evidence = {row["key"]: row for row in entries if row["kind"] == "evidence"}
    reviews = {row["learn_review"]["evidence_key"]: row for row in entries if row.get("learn_review")}
    current = {row["key"] for row in episode if row["kind"] == "evidence-conflict"}
    result = []
    for conflict in entries:
        if conflict["kind"] != "evidence-conflict":
            continue
        keys = {k for p in conflict["positions"] for k in p["evidence_keys"]}
        cited = sorted(keys.intersection(selected))
        if conflict["key"] not in current and not cited:
            continue
        sides = []
        for index, position in enumerate(conflict["positions"], 1):
            sources = []
            for key in position["evidence_keys"]:
                obs = evidence.get(key)
                if not obs:
                    sources.append({"key": key, "available": False, "rank": None})
                    continue
                review = reviews.get(key)
                sources.append({"key": key, "available": True, "source_type": obs["source_type"],
                                "reference": obs["reference"], "observed_summary": obs["summary"],
                                "rank": DOCUMENTED_PRECEDENCE.get(obs["source_type"]),
                                "learn_revision": (obs.get("learn_article") or {}).get("revision"),
                                "latest_learn_decision": review["learn_review"]["decision"] if review else None})
            tier = min((s["rank"] for s in sources if s["rank"] is not None), default=None)
            sides.append({"position": index, "statement": position["statement"], "sources": sources, "best_rank": tier})
        best = min((s["best_rank"] for s in sides if s["best_rank"] is not None), default=None)
        leading = [s["position"] for s in sides if best is not None and s["best_rank"] == best]
        pending = [src["key"] for side in sides for src in side["sources"]
                   if not src["available"] or src.get("latest_learn_decision") in ("revise", "defer")]
        if not leading:
            precedence = "no_ranked_evidence"
        elif len(leading) > 1:
            precedence = "equal_precedence"
        else:
            precedence = "single_leading_position"
        result.append({"key": conflict["key"], "claim": conflict["claim"], "disagreement": conflict["summary"],
                       "positions": sides, "leading_positions_by_source_rank": leading,
                       "precedence_result": precedence, "source_review_needed": pending,
                       "used_by_draft_or_selection": cited})
    return result
