"""Select a preconfigured project directory from a signed document classification."""

from pathlib import Path


def signed_filing(value, tenant):
    fields = ("customer", "project", "document_type")
    if not isinstance(value, dict) or set(value) != set(fields):
        raise ValueError("Document filing requires customer, project and document_type")
    for field in fields:
        name = value[field]
        if (not isinstance(name, str) or not 1 <= len(name) <= 128
                or name != name.strip() or not name.isprintable()):
            raise ValueError(f"Invalid document filing value for {field}")
    return {"tenant": tenant, **value}


def project_directory(filing, tenant):
    from hermes_cli.config import load_config_readonly

    if not filing or filing["tenant"] != tenant:
        raise ValueError("The selected card needs a signed filing classification for its current tenant")
    routes = load_config_readonly().get("kanban", {}).get("document_routes", [])
    if not isinstance(routes, list):
        raise ValueError("kanban.document_routes must be a list")
    matches = [route for route in routes if isinstance(route, dict)
               and all(key in route and route[key] == value for key, value in filing.items())]
    if len(matches) != 1 or not isinstance(matches[0].get("directory"), str):
        raise ValueError("Configure exactly one project directory matching the signed tenant and classification")
    folder = Path(matches[0]["directory"])
    if (not folder.is_absolute() or ".." in folder.parts or folder.resolve(strict=True) != folder
            or not folder.is_dir()):
        raise ValueError("The configured route must be an existing absolute project directory without redirection")
    return folder


def publication_intent(mode, filing, tenant, output):
    if mode not in ("original", "versioned"):
        raise ValueError("Select original or versioned for project_publication")
    folder = project_directory(filing, tenant)
    filename = output["filename"] if mode == "original" else f"final-r{{review_event_id}}-{output['sha256']}.docx"
    return {"directory_uri": folder.as_uri(), "mode": mode, "filename": filename, "output_sha256": output["sha256"]}
