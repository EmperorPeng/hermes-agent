"""Evaluate a proposed cause against evidence and investigation attempts from the customer case."""

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_commitments import _identity, _owner, _text


OUTCOMES = ("supported", "contradicted", "inconclusive")


def assessment_fields(data):
    if data.get("outcome") not in OUTCOMES:
        raise ValueError("Choose supported, contradicted or inconclusive")
    result = {"hypothesis_key": _identity(data.get("hypothesis_key"), "hypothesis key"),
              "outcome": data["outcome"], "recorded_by": _owner()}
    for field in ("evidence_keys", "attempt_keys"):
        keys = data.get(field, [])
        if not isinstance(keys, list):
            raise ValueError("Supply evidence and investigation attempt keys as lists")
        result[field] = list(dict.fromkeys(_identity(k, field) for k in keys))
    if not result["evidence_keys"] and not result["attempt_keys"] and result["outcome"] != "inconclusive":
        raise ValueError("Cite a recorded source or investigation result supporting this assessment")
    if result["outcome"] == "inconclusive" or "remaining_question" in data:
        result["remaining_question"] = kb.redact_review_value(_text(data.get("remaining_question"), "unanswered question", 1500))
    if "replaces" in data:
        result["replaces"] = _identity(data["replaces"], "previous assessment key")
    return result


def validate(assessment, entries):
    episode = entries[next((i for i in range(len(entries) - 1, -1, -1) if entries[i]["kind"] == "reopen"), 0):]
    hypothesis = assessment["hypothesis_key"]
    if not any(row["kind"] == "hypothesis" and row["key"] == hypothesis for row in episode):
        raise ValueError("Select a hypothesis from the current investigation episode")
    attempts = {row["key"] for row in episode if row["kind"] == "attempt"}
    if set(assessment["attempt_keys"]) - attempts:
        raise ValueError("Select investigation attempts recorded in this episode")
    previous = next((row["key"] for row in reversed(episode) if row["kind"] == "hypothesis-assessment"
                     and row["hypothesis_key"] == hypothesis), None)
    if assessment.get("replaces") != previous:
        raise ValueError("Select the current assessment in replaces before revising the conclusion")


def report(entries, episode, applicability):
    sources = {row["key"]: row for row in entries if row["kind"] == "evidence"}
    attempts = {row["key"]: row for row in episode if row["kind"] == "attempt"}
    hypotheses = {}
    for row in episode:
        if row["kind"] == "hypothesis":
            hypotheses[row["key"]] = {"key": row["key"], "proposed_cause": row["summary"],
                                      "expected_observation": row.get("expected_observation"),
                                      "contrary_observation": row.get("contrary_observation"),
                                      "outcome": "unassessed", "latest_assessment": None, "assessments": []}
        elif row["kind"] == "hypothesis-assessment" and row["hypothesis_key"] in hypotheses:
            observations = []
            for key in row["evidence_keys"]:
                obs = sources[key]
                observations.append({"key": key, "source_type": obs["source_type"], "reference": obs["reference"],
                                     "source_summary": obs["summary"], "applicability": applicability[key]["state"]})
            assessment = {"key": row["key"], "outcome": row["outcome"], "reason": row["summary"],
                          "assessed_by": row["recorded_by"], "recorded_at": row["recorded_at"], "replaces": row.get("replaces"),
                          "remaining_question": row.get("remaining_question"), "evidence": observations,
                          "attempts": [{"key": k, "method": attempts[k]["method"], "reported_result": attempts[k]["summary"]}
                                       for k in row["attempt_keys"]]}
            item = hypotheses[row["hypothesis_key"]]
            item["outcome"] = row["outcome"]
            item["latest_assessment"] = row["key"]
            item["assessments"].append(assessment)
    return list(hypotheses.values())
