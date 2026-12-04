"""Signed document design requirements and their production review evidence."""

import posixpath
from urllib.parse import urlsplit

_PACKAGE_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_OFFICE_RELS = ("http://schemas.openxmlformats.org/officeDocument/2006/relationships",
                "http://purl.oclc.org/ooxml/officeDocument/relationships")


def document_form_policy(policy: dict, render_engine) -> dict:
    if isinstance(policy, dict) and policy.get("kind") == "purpose-designed":
        if set(policy) != {"kind", "design_brief"}:
            raise ValueError("A purpose-designed plan needs kind and design_brief")
        brief = policy["design_brief"]
        if not isinstance(brief, str) or not brief.strip() or len(brief) > 2000:
            raise ValueError("Describe the design purpose in 1 to 2000 characters")
        if render_engine not in ("word", "libreoffice"):
            raise ValueError("Select a render_engine to review the purpose-designed document")
        return {"kind": "purpose-designed", "design_brief": brief.strip()}
    if not isinstance(policy, dict) or set(policy) != {"kind", "required_elements"} or policy["kind"] != "official":
        raise ValueError("An official form policy requires kind=official and required_elements")
    elements = policy["required_elements"]
    if not isinstance(elements, list) or not 1 <= len(elements) <= 32:
        raise ValueError("Specify between 1 and 32 required Word form elements")
    normalized = []
    for element in elements:
        if not isinstance(element, dict) or set(element) != {"part", "type", "value"}:
            raise ValueError("Each required form element needs part, type and value")
        part, kind, value = element["part"], element["type"], element["value"]
        if part not in ("body", "header", "footer") or kind not in ("text", "control"):
            raise ValueError("Choose body, header or footer and a paragraph (text) or content-control tag (control)")
        if not isinstance(value, str) or not value.strip() or len(value) > 256:
            raise ValueError("A form element value must contain 1 to 256 characters")
        item = {"part": part, "type": kind, "value": " ".join(value.split()) if kind == "text" else value}
        if item in normalized:
            raise ValueError("List each required form element once")
        normalized.append(item)
    return {"kind": "official", "required_elements": normalized}


def document_design_review(review, page_count: int) -> dict:
    if not isinstance(review, dict) or set(review) != {"pages", "finding"}:
        raise ValueError("Submit design_review.pages and a finding against the signed design brief")
    pages, finding = review["pages"], review["finding"]
    if (not isinstance(pages, list) or not pages
            or any(type(page) is not int or not 1 <= page <= page_count for page in pages)
            or len(set(pages)) != len(pages)):
        raise ValueError("Identify distinct page numbers from the submitted render for the design finding")
    if not isinstance(finding, str) or not finding.strip() or len(finding) > 2000:
        raise ValueError("Describe the observed design result in 1 to 2000 characters")
    return {"pages": sorted(pages), "finding": finding.strip()}


def _linked_form_parts(body, ns, roles, main, xml):
    if "body" in roles:
        yield "body", body
    roles = roles - {"body"}
    if not roles:
        return
    directory, filename = posixpath.split(main)
    rels = xml(posixpath.join(directory, "_rels", filename + ".rels"), form_part=True)
    by_id = {}
    for rel in rels.findall(_PACKAGE_REL + "Relationship"):
        rid = rel.get("Id")
        if not rid or rid in by_id:
            raise ValueError("Invalid Word part relationship ID")
        by_id[rid] = rel
    sections = body.findall(ns + "sectPr") + body.findall(f".//{ns}p/{ns}pPr/{ns}sectPr")
    visited = set()
    for section in sections:
        for role in roles:
            for ref in section.findall(ns + role + "Reference"):
                rid = next((ref.get(f"{{{uri}}}id") for uri in _OFFICE_RELS if ref.get(f"{{{uri}}}id")), None)
                rel = by_id.get(rid)
                if (rel is None or rel.get("TargetMode", "Internal") != "Internal"
                        or rel.get("Type") not in {f"{uri}/{role}" for uri in _OFFICE_RELS}):
                    raise ValueError(f"Invalid Word {role} reference")
                target = rel.get("Target", "")
                url = urlsplit(target)
                if not target or url.scheme or url.netloc or url.query or url.fragment or "\\" in target:
                    raise ValueError(f"Invalid Word {role} target")
                path = posixpath.normpath(posixpath.join(directory, target)).removeprefix("/")
                if path in ("", ".", "..") or path.startswith("../"):
                    raise ValueError(f"Word {role} target is outside the package")
                if (role, path) in visited:
                    continue
                visited.add((role, path))
                root = xml(path, form_part=True)
                if root.tag != ns + ("hdr" if role == "header" else "ftr"):
                    raise ValueError(f"Invalid Word {role} part")
                yield role, root


def check_form_elements(body, ns, elements, main, xml):
    """Match named controls and complete paragraphs only in the selected Word parts."""
    missing = {(item["part"], item["type"], item["value"]) for item in elements}
    roles = {role for role, _, _ in missing}
    for role, root in _linked_form_parts(body, ns, roles, main, xml):
        for tag in root.findall(f".//{ns}sdt/{ns}sdtPr/{ns}tag"):
            missing.discard((role, "control", tag.get(ns + "val")))
        for p in root.iter(ns + "p"):
            text = "".join((node.text or "") if node.tag == ns + "t" else " " for node in p.iter()
                           if node.tag in (ns + "t", ns + "tab", ns + "br", ns + "cr"))
            missing.discard((role, "text", " ".join(text.split())))
    if missing:
        role, kind, value = sorted(missing)[0]
        raise ValueError(f"Required Word {role} {kind} is missing: {value}")
