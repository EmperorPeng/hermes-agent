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
        report.append({"evidence_key": row["key"], "claim": row.get("claim"), "organization_id": original["organization_id"],
                       "issue_id": issue_id, "pinned_revision": original["revision"],
                       "pinned_provider_resolution": provider_status(original), **finding})
    return report
