"""Bind a local generator's receipt and its actual inputs to a production handoff."""

from collections import Counter
import json
import re

from hermes_cli.kanban_document_review import _attachment_version


def authoring_evidence(conn, directory, spec, manifest):
    if not isinstance(spec, dict):
        raise ValueError("Supply metadata.document.authoring with the generator receipt and input attachment IDs")
    output = manifest["output"]
    template = manifest.get("template")
    pinned = [*manifest["sources"], *([template] if template else [])]
    inputs = spec.get("input_attachment_ids", [])
    if (not isinstance(inputs, list) or any(type(aid) is not int or aid < 1 for aid in inputs)
            or len(inputs) != len(set(inputs))):
        raise ValueError("List distinct additional authoring input attachment IDs on the production card")
    generated_id = spec.get("generated_attachment_id", output["attachment_id"])
    receipt_id = spec.get("receipt_attachment_id")
    if (any(type(aid) is not int or aid < 1 for aid in (receipt_id, generated_id))
            or receipt_id in (output["attachment_id"], generated_id)
            or {receipt_id, generated_id, output["attachment_id"]}.intersection(inputs)):
        raise ValueError("The receipt, inputs, and generated DOCX need distinct attachment IDs")
    receipt_file, size, raw = _attachment_version(conn, directory, receipt_id, output=False)
    if size != len(raw) or len(raw) > 256 * 1024:
        raise ValueError("Select an intact JSON authoring receipt of at most 256 KiB")
    receipt = json.loads(raw)
    recipe = manifest.get("production_recipe") or {}
    if (not isinstance(receipt, dict) or receipt.get("schema") != "hermes-docx-authoring-v1"
            or receipt.get("tool") not in ("docx_create.py", "docx_template.py")
            or (recipe and receipt["tool"] != recipe["authoring_tool"])
            or not isinstance(receipt.get("tool_sha256"), str) or not re.fullmatch("[0-9a-f]{64}", receipt["tool_sha256"])
            or not isinstance(receipt.get("python_docx"), str) or not receipt["python_docx"].strip()):
        raise ValueError("The authoring receipt must identify the selected generator and its library version")
    generated = output
    if generated_id != output["attachment_id"]:
        generated, size, _ = _attachment_version(conn, directory, generated_id, output=True)
        if size != generated["size"]:
            raise ValueError("The generated DOCX differs from its attachment record")
    if (receipt.get("output_sha256") != generated["sha256"] or type(receipt.get("output_size")) is not int
            or receipt["output_size"] != generated["size"]):
        raise ValueError("The authoring receipt does not match the attached generated DOCX")

    additional = []
    for aid in inputs:
        version, size, _ = _attachment_version(conn, directory, aid, output=False)
        if size != version["size"] or any(f["attachment_id"] == aid for f in pinned):
            raise ValueError("Additional authoring inputs must be intact and separate from pinned plan inputs")
        additional.append(version)
    candidates = {(v["sha256"], v["size"]): v for v in [*pinned, *additional]}
    citations = {(v["sha256"], v["size"]): v for v in manifest["sources"]
                 if (v.get("origin") or {}).get("provider") == "kanban-project-passage"}
    evidence = []
    counts = Counter()
    records = receipt.get("inputs")
    if not isinstance(records, list):
        raise ValueError("The authoring receipt must list its inputs in generation order")
    for item in records:
        if (not isinstance(item, dict) or not isinstance(item.get("role"), str)
                or not isinstance(item.get("sha256"), str) or type(item.get("size")) is not int):
            raise ValueError("Invalid authoring input in the receipt")
        role = item["role"]
        version = candidates.get((item["sha256"], item["size"]))
        if role == "project-citation":
            version = citations.get((item["sha256"], item["size"]))
        if role == "template":
            version = template
            if version and (version["sha256"], version["size"]) != (item["sha256"], item["size"]):
                version = None
        if version is None:
            raise ValueError(f"Attach the exact {role} bytes identified by the authoring receipt")
        counts[role] += 1
        evidence.append({"role": role, "attachment_id": version["attachment_id"], "sha256": item["sha256"]})
    if receipt["tool"] == "docx_create.py":
        valid = counts["spec"] == 1 and set(counts) <= {"spec", "image", "project-citation"}
    else:
        valid = (counts["template"] == counts["values"] == 1 and counts["controls"] <= 1
                 and set(counts) <= {"template", "values", "controls", "project-citation"})
    if not valid or not set(inputs) <= {e["attachment_id"] for e in evidence}:
        raise ValueError("The supplied inputs must match the generator's receipt")
    return {"receipt": receipt_file, "tool": receipt["tool"], "tool_sha256": receipt["tool_sha256"],
            "python_docx": receipt["python_docx"], "inputs": evidence, "additional_inputs": additional,
            "generated": generated, "matches_final": generated["sha256"] == output["sha256"]}
