"""Read service incidents and advisories for an explicitly selected Microsoft 365 organization."""

from uuid import UUID
from urllib.parse import urlencode

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_graph_sources import GRAPH, GraphRequestError, _segment, collect_graph_items
from hermes_cli.kanban_operator_review import review_digest


_ISSUES = GRAPH + "/admin/serviceAnnouncement/issues"
_FIELDS = ("id", "title", "service", "classification", "status", "isResolved", "startDateTime",
           "endDateTime", "lastModifiedDateTime", "origin")
_SELECT = "?" + urlencode({"$select": ",".join(_FIELDS)})


def directory_id(value):
    if not isinstance(value, str):
        raise ValueError("Supply the Microsoft Entra organization GUID")
    try:
        return str(UUID(value))
    except ValueError:
        raise ValueError("Supply the Microsoft Entra organization GUID") from None


class ServiceHealth:
    def __init__(self, graph, organization):
        self.graph = graph
        self.organization = directory_id(organization)
        self.user_id = directory_id(self._read(GRAPH + "/me?$select=id").get("id"))
        organizations = self._read(GRAPH + "/organization?$select=id").get("value")
        if (not isinstance(organizations, list) or len(organizations) != 1 or not isinstance(organizations[0], dict)
                or directory_id(organizations[0].get("id")) != self.organization):
            raise ValueError("The delegated account is not operating in the selected organization")

    def _read(self, url):
        try:
            return self.graph._json(url)
        except GraphRequestError as exc:
            if exc.status in (401, 403):
                raise ValueError(f"Microsoft 365 access denied (HTTP {exc.status}). Check the delegated work or school "
                                 "account, tenant access, User.Read and ServiceHealth.Read.All permissions.") from None
            raise ValueError(f"Microsoft 365 service health read failed (HTTP {exc.status})") from None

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
