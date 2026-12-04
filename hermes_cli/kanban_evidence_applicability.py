"""Assess recorded evidence against an explicitly described customer environment."""

from datetime import datetime, timezone

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_commitments import _identity, _owner, _text


FIELDS = ("product", "version", "tenant")


def _date(value):
    stamp = datetime.fromisoformat(_text(value, "validity timestamp").replace("Z", "+00:00"))
    if stamp.utcoffset() is None:
        raise ValueError("Source validity timestamps require UTC offsets")
    return stamp.astimezone(timezone.utc).isoformat(timespec="microseconds")


def metadata(data):
    fields = {"product", "version", "replaces"}
    if data["kind"] == "evidence-scope":
        fields.update(("evidence_key", "tenant", "source_author", "valid_from", "valid_until", "no_expiry", "unrestricted"))
    if data.keys() - (fields | {"kind", "key", "summary"}):
        raise ValueError("Unknown environment or evidence scope field")
    result = {k: _identity(data[k], k) for k in (*FIELDS, "replaces", "evidence_key") if k in data}
    result["recorded_by"] = _owner()
    if data["kind"] == "case-environment":
        if not result.get("product"):
            raise ValueError("Identify the case product; omit version if it is unknown")
        return result
    if not result.get("evidence_key"):
        raise ValueError("Select one existing source evidence key")
    if "source_author" in data:
        result["source_author"] = kb.redact_review_value(_text(data["source_author"], "source author", 256))
    for key in ("valid_from", "valid_until"):
        if key in data:
            result[key] = _date(data[key])
    if "no_expiry" in data:
        if data["no_expiry"] is not True or "valid_until" in data:
            raise ValueError("Use no_expiry=true only for a documented open-ended source")
        result["no_expiry"] = True
    if "valid_from" in result and "valid_until" in result and result["valid_from"] >= result["valid_until"]:
        raise ValueError("Source validity must end after it starts")
    unrestricted = data.get("unrestricted", [])
    if (not isinstance(unrestricted, list) or any(k not in FIELDS for k in unrestricted)
            or any(k in result for k in unrestricted)):
        raise ValueError("Specify each scope dimension as an exact value, documented unrestricted, or unknown")
    result["unrestricted"] = sorted(set(unrestricted))
    return result


def validate(note, entries, tenant):
    kind = note["kind"]
    key = note.get("evidence_key")
    if kind == "evidence-scope":
        evidence = next((e for e in entries if e["kind"] == "evidence" and e["key"] == key), None)
        if not evidence:
            raise ValueError("The selected evidence must be on this customer case")
        if evidence.get("service_health_issue") and ("tenant" in note["unrestricted"] or note.get("tenant", tenant) != tenant):
            raise ValueError("The selected service notice is bound to its verified organization")
    prior = None
    for row in entries:
        if kind == "case-environment" and row["kind"] == "reopen":
            prior = None
        elif row["kind"] == kind and row.get("evidence_key") == key:
            prior = row["key"]
    if note.get("replaces") != prior:
        raise ValueError("Name the latest scope or environment entry in replaces before revising it")


def assess(entries, episode, keys, tenant):
    environment = next((e for e in reversed(episode) if e["kind"] == "case-environment"), {})
    target = {field: environment.get(field) for field in ("product", "version")}
    target["tenant"] = tenant
    scopes = {e["evidence_key"]: e for e in entries if e["kind"] == "evidence-scope"}
    reviews = {e["learn_review"]["evidence_key"]: e["learn_review"] for e in entries if e.get("learn_review")}
    now = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    assessments = {}
    for evidence in entries:
        if evidence["kind"] != "evidence" or evidence["key"] not in keys:
            continue
        key = evidence["key"]
        note = scopes.get(key, {})
        notice = evidence.get("service_health_issue") or {}
        coverage = {}
        for field in FIELDS:
            expected = note.get(field)
            if field == "tenant" and notice:
                coverage[field] = "verified_case_organization"
            elif field in note.get("unrestricted", []):
                coverage[field] = "recorded_unrestricted"
            elif expected is None or target[field] is None:
                coverage[field] = "unknown"
            else:
                matches = expected.casefold() == target[field].casefold() if field == "product" else expected == target[field]
                coverage[field] = "matches" if matches else "different"
        until, since = note.get("valid_until"), note.get("valid_from")
        if until and now >= until:
            validity = "expired"
        elif since and now < since:
            validity = "not_yet_valid"
        elif until:
            validity = "within_recorded_window"
        elif note.get("no_expiry"):
            validity = "recorded_open_end"
        else:
            validity = "no_expiry_recorded"
        review = reviews.get(key, {}).get("decision")
        if validity in ("expired", "not_yet_valid") or "different" in coverage.values():
            state = "outside_recorded_scope"
        elif (not note.get("source_author") or validity == "no_expiry_recorded"
              or "unknown" in coverage.values() or review in ("revise", "defer")):
            state = "needs_review"
        else:
            state = "matches_recorded_scope"
        assessments[key] = {"state": state, "dimensions": coverage, "validity": validity,
                            "source_author": note.get("source_author"), "recorded_by": note.get("recorded_by"),
                            "scope_key": note.get("key"), "scope_basis": note.get("summary"),
                            "recorded_scope": {f: note[f] for f in (*FIELDS, "unrestricted", "valid_from", "valid_until", "no_expiry") if f in note},
                            "organization_id": notice.get("organization_id"), "learn_review": review,
                            "learn_revision": (evidence.get("learn_article") or {}).get("revision")}
    return {"environment": target, "environment_key": environment.get("key"),
            "environment_recorded_by": environment.get("recorded_by"), "as_of": now, "sources": assessments}
