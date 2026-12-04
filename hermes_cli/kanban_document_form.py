"""Operator-selected Word form elements for a signed official document plan."""


def official_form_policy(policy: dict) -> dict:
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
