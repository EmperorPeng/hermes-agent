"""Read service incidents and advisories for an explicitly selected Microsoft 365 organization."""

from urllib.parse import urlencode

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_graph_identity import DifferentOrganization, directory_id, mapped_organization, verify_organization
from hermes_cli.kanban_graph_sources import GRAPH, GraphRequestError, _segment, collect_graph_items
from hermes_cli.kanban_operator_review import review_digest


_ISSUES = GRAPH + "/admin/serviceAnnouncement/issues"
_FIELDS = ("id", "title", "service", "classification", "status", "isResolved", "startDateTime",
           "endDateTime", "lastModifiedDateTime", "origin")
_SELECT = "?" + urlencode({"$select": ",".join(_FIELDS)})


def case_organization(tenant):
    """Resolve only an operator-configured alias or an exact Entra directory ID."""
    return mapped_organization(tenant, "service_health_organizations")


class ServiceHealthAccessError(ValueError):
    def __init__(self, status):
        message = f"Microsoft 365 service health read failed (HTTP {status})"
        if status in (401, 403):
            message += ". Check the delegated work or school account, tenant access, User.Read and ServiceHealth.Read.All."
        super().__init__(message)
        self.status = status


class ServiceHealth:
    def __init__(self, graph, organization):
        self.graph = graph
        self.organization = directory_id(organization)
        self.user_id = directory_id(self._read(GRAPH + "/me?$select=id").get("id"))
        verify_organization(self._read, self.organization)

    def _read(self, url):
        try:
            return self.graph._json(url)
        except GraphRequestError as exc:
            raise ServiceHealthAccessError(exc.status) from None

    def _summary(self, row):
        _segment(row.get("id"))
        if not all(isinstance(row.get(field), str) and row[field].strip() for field in ("title", "lastModifiedDateTime")):
            raise ValueError("Microsoft 365 did not return a service health issue title and modification time")
        fields = {key: row.get(key) for key in _FIELDS}
        return {**kb.redact_review_value(fields),
                "revision": review_digest([self.organization, fields])}

    def issues(self, limit):
        rows, more = collect_graph_items(self._read, _ISSUES + _SELECT, limit=limit,
                                         validate_id=_segment, service="Microsoft 365 service health")
        return {"organization_id": self.organization, "user_id": self.user_id, "more": more,
                "issues": [self._summary(row) for row in rows]}

    def current_issue(self, issue_id):
        url = _ISSUES + "/" + _segment(issue_id)
        row = self._read(url + _SELECT)
        if row.get("id") != issue_id:
            raise ValueError("Microsoft 365 returned a different service issue")
        return {"organization_id": self.organization, "url": url, **self._summary(row)}

    def selection(self, user_id, issue_id, revision):
        if directory_id(user_id) != self.user_id:
            raise ValueError("Select the issue with the same delegated user who listed it")
        summary = self.current_issue(issue_id)
        if summary["revision"] != revision:
            raise ValueError("The service issue changed. Select its current listed revision.")
        return summary


def record_issue(conn, task_id, tenant, issue, claim):
    from hermes_cli.kanban_support import record_entry

    reference = f"urn:microsoft:service-health:{issue['organization_id']}:{issue['id']}"
    key = "service-health-" + review_digest([reference, issue["revision"], claim])
    data = {"key": key, "kind": "evidence", "source_type": "customer-environment", "reference": reference,
            "summary": f"{issue['id']} — {issue['title']} ({issue['lastModifiedDateTime']})"}
    if claim is not None:
        data["claim"] = claim
    receipt = record_entry(conn, task_id, tenant, data, service_issue=issue)
    return {**receipt, "evidence_key": key, "revision": issue["revision"]}
