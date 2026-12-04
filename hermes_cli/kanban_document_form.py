"""Signed document design requirements and their production review evidence."""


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
        if part != "body" or kind not in ("text", "control"):
            raise ValueError("Choose a body paragraph (text) or a Word content-control tag (control)")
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


def check_form_elements(body, ns, elements):
    """Match named content controls or exact paragraphs across ordinary Word run boundaries."""
    controls = {tag.get(ns + "val") for tag in body.findall(f".//{ns}sdt/{ns}sdtPr/{ns}tag")}
    paragraphs = {
        " ".join("".join(node.text or "" for node in p.iter(ns + "t")).split())
        for p in body.iter(ns + "p")
    }
    for item in elements:
        candidates = controls if item["type"] == "control" else paragraphs
        if item["value"] not in candidates:
            raise ValueError(f"Required Word body {item['type']} is missing: {item['value']}")
