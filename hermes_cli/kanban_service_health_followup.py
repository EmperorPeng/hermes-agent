"""Compare provider notices without inferring that a customer replied or their environment recovered."""

from hermes_cli.kanban_service_health import DifferentOrganization, ServiceHealth, ServiceHealthAccessError, case_organization


def pins(entries):
    return [row for row in entries if row["kind"] == "evidence" and row.get("service_health_issue")]


def provider_status(issue):
    if issue.get("isResolved") is True:
        return "resolved"
    if issue.get("isResolved") is False:
        return "not_resolved"
    return "unconfirmed"


def case_followups(entries):
    """Latest operator-observed customer and field evidence in the current investigation episode."""
    linked = {row["key"]: row["service_health_issue"] for row in pins(entries)}
    groups = {}
    reopened_at = None
    for row in entries:
        if row["kind"] == "reopen":
            reopened_at = row["recorded_at"]
            groups.clear()
            continue
        evidence_key = row.get("issue_evidence_key", row["key"])
        issue = linked.get(evidence_key)
        if issue is None:
            continue
        group = groups.setdefault((issue["organization_id"], issue["id"]), {
            "organization_id": issue["organization_id"], "issue_id": issue["id"],
            "customer_reply": {"state": "unconfirmed"}, "field_recovery": {"state": "unconfirmed"}})
        if row["kind"] == "evidence" or "last_linked_provider_evidence" not in group:
            group["last_linked_provider_evidence"] = {"key": evidence_key, "revision": issue["revision"],
                                                     "provider_resolution": provider_status(issue)}
        if row["kind"] not in ("customer-reply", "field-recovery-check"):
            continue
        field = "customer_reply" if row["kind"] == "customer-reply" else "field_recovery"
        observed_at = row["observed_at"]
        if ((reopened_at is not None and observed_at < reopened_at)
                or observed_at < group[field].get("observed_at", observed_at)):
            continue
        group[field] = {"state": "operator_recorded", "key": row["key"], "observed_at": observed_at,
                        "reference": row["reference"], "summary": row["summary"],
                        "issue_evidence_key": evidence_key, "pinned_revision": issue["revision"],
                        "outcome": row.get("outcome", "reply_received")}
    return groups


def _failure(error, operation):
    result = {"state": "unavailable", "operation": operation, "provider_resolution": "unconfirmed"}
    if isinstance(error, DifferentOrganization):
        result["state"] = "different_organization"
    elif isinstance(error, ServiceHealthAccessError):
        states = {401: "authentication_required", 403: "access_denied"}
        if operation == "read_issue":
            states[404] = "not_found_or_inaccessible"
        result.update(state=states.get(error.status, "unavailable"), http_status=error.status)
    return result


def check(entries, tenant, graph_session):
    selected = pins(entries)
    if not selected:
        return []
    service = None
    identity_error = None
    try:
        organization = case_organization(tenant)
        if any(row["service_health_issue"]["organization_id"] == organization for row in selected):
            service = ServiceHealth(graph_session(), organization)
    except ValueError as exc:
        identity_error = _failure(exc, "verify_organization")
    followups = case_followups(entries)
    cached, report = {}, []
    for row in selected:
        original = row["service_health_issue"]
        issue_id = original["id"]
        if identity_error:
            finding = identity_error
        elif service is None or original["organization_id"] != service.organization:
            finding = {"state": "different_organization", "provider_resolution": "unconfirmed"}
        else:
            if issue_id not in cached:
                try:
                    current = service.current_issue(issue_id)
                    cached[issue_id] = {"current": current, "provider_resolution": provider_status(current)}
                except ValueError as exc:
                    cached[issue_id] = _failure(exc, "read_issue")
            finding = cached[issue_id]
            if "current" in finding:
                state = "unchanged" if finding["current"]["revision"] == original["revision"] else "changed"
                finding = {**finding, "state": state}
        evidence = followups.get((original["organization_id"], issue_id), {})
        report.append({"evidence_key": row["key"], "claim": row.get("claim"), "organization_id": original["organization_id"],
                       "issue_id": issue_id, "pinned_revision": original["revision"],
                       "customer_reply": evidence.get("customer_reply", {"state": "unconfirmed"}),
                       "field_recovery": evidence.get("field_recovery", {"state": "unconfirmed"}),
                       "pinned_provider_resolution": provider_status(original), **finding})
    return report
