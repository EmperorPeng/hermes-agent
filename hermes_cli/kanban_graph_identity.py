"""Verify the organization selected by an operator against the delegated Graph session."""

from uuid import UUID

from hermes_cli.kanban_graph_sources import GRAPH


class DifferentOrganization(ValueError):
    pass


def directory_id(value):
    if not isinstance(value, str):
        raise ValueError("Supply the Microsoft Entra organization GUID")
    try:
        return str(UUID(value))
    except ValueError:
        raise ValueError("Supply the Microsoft Entra organization GUID") from None


def mapped_organization(tenant, setting):
    from hermes_cli.config import load_config_readonly
    try:
        return directory_id(tenant)
    except ValueError:
        config = load_config_readonly().get("kanban")
        aliases = config.get(setting, {}) if isinstance(config, dict) else {}
        if not isinstance(aliases, dict) or (tenant or "") not in aliases:
            raise ValueError(f"Map this board tenant to its Entra GUID in kanban.{setting}") from None
        return directory_id(aliases[tenant or ""])


def verify_organization(read_json, expected):
    directory = read_json(GRAPH + "/organization?$select=id")
    organizations = directory.get("value")
    if (directory.get("@odata.nextLink") or not isinstance(organizations, list)
            or len(organizations) != 1 or not isinstance(organizations[0], dict)):
        raise ValueError("Microsoft Graph did not confirm a single organization identity")
    if directory_id(organizations[0].get("id")) != expected:
        raise DifferentOrganization("The delegated account is not operating in the selected organization")
