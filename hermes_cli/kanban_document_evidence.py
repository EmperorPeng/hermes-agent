"""Import one reported test outcome from an explicitly configured evidence directory."""

from contextlib import ExitStack
import hashlib
import io
import json
from pathlib import Path
import posixpath
import re
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree as ET

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_document_review import read_version_bytes
from hermes_cli.kanban_document_sources import _relative_file, require_open_plan, store_source_snapshot
from hermes_cli.kanban_operator_review import review_digest


def _visible(value, field):
    if (not isinstance(value, str) or not 0 < len(value) <= 300 or not value.isprintable()
            or kb.redact_review_value(value) != value):
        raise ValueError(f"Choose a {field} without protected information or control characters")
    return value


def _directory(task, environment):
    from hermes_cli.config import load_config_readonly
    from hermes_cli.profiles import current_profile_name

    scope = {"environment": _visible(environment, "test environment"), "tenant": task.tenant,
             "board": kb.get_current_board(), "profile": current_profile_name("default") or "default"}
    routes = load_config_readonly().get("kanban", {}).get("test_evidence_directories", [])
    if not isinstance(routes, list):
        raise ValueError("Configure kanban.test_evidence_directories as a list")
    entries = [route for route in routes if isinstance(route, dict) and scope.items() <= route.items()]
    if len(entries) != 1 or not isinstance(entries[0].get("directory"), str):
        raise ValueError("Choose one configured test environment for this profile, board and tenant")
    root = Path(entries[0]["directory"])
    if not root.is_absolute() or root.resolve(strict=True) != root or not root.is_dir():
        raise ValueError("The evidence directory must be an existing absolute directory without redirection")
    return root


def _case(raw, classname, name):
    if len(raw) > 8 * 1024 * 1024:
        raise ValueError("Select a JUnit XML report of at most 8 MiB")
    xml = raw.decode("utf-8-sig")
    if "\x00" in xml or re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", xml, re.I):
        raise ValueError("Use a UTF-8 JUnit report without entity declarations")
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as exc:
        raise ValueError("The selected JUnit report is incomplete or invalid") from exc
    if root.tag not in ("testsuite", "testsuites"):
        raise ValueError("Select a JUnit testsuite or testsuites report")
    suites = [root] if root.tag == "testsuite" else root.findall("testsuite")
    for suite in suites:
        suites.extend(suite.findall("testsuite"))
    matches = [case for suite in suites for case in suite.findall("testcase")
               if case.get("classname", "") == classname and case.get("name") == name]
    if len(matches) != 1:
        raise ValueError("Select one unique classname and test name from the recorded run")
    case = matches[0]
    kinds = {node.tag for node in case} - {"properties", "system-out", "system-err"}
    outcomes = {"failure": "failed", "error": "error", "skipped": "skipped"}
    if kinds - outcomes.keys() or len(kinds) > 1:
        raise ValueError("Resolve an ambiguous or unsupported test outcome before importing evidence")
    result = outcomes[next(iter(kinds))] if kinds else "passed"
    status = case.get("status", "").lower()
    valid = {"passed": {"passed", "pass"}, "failed": {"failed", "failure"}, "skipped": {"skipped", "notrun", "disabled"},
             "error": {"error"}}[result]
    if status and status not in {"run", *valid}:
        raise ValueError("The JUnit status is unsupported or disagrees with the recorded test outcome")
    reported = case.get("result", "").lower()
    if reported and reported not in valid and not (reported == "completed" and result != "skipped"):
        raise ValueError("The test runner's result disagrees with its JUnit outcome markers")
    if case.get("executed", "true").lower() != "true" and result != "skipped":
        raise ValueError("An unexecuted test cannot establish an observed outcome")
    return case, result


def _capture(root, path, case):
    from PIL import Image

    file = _relative_file(root, path)
    uri = file.as_uri()
    if kb.redact_review_value(str(file)) != str(file) or kb.redact_review_value(uri) != uri:
        raise ValueError("The capture location contains protected information")
    data = read_version_bytes(file)
    digest = hashlib.sha256(data).hexdigest()
    claims = [p.get("value") for p in case.findall("properties/property") if p.get("name") == "adele_capture_sha256"]
    if claims != [digest]:
        raise ValueError("The selected case must identify the exact PNG bytes in adele_capture_sha256")
    with Image.open(io.BytesIO(data), formats=["PNG"]) as image:
        if image.width * image.height > 32_000_000 or getattr(image, "is_animated", False):
            raise ValueError("Choose a single PNG frame of at most 32 megapixels")
        image.verify()
    return data, digest, uri


def import_evidence(conn, task_id, environment, report_path, classname, name, capture_path, author, *, pinned_tenant=None):
    with ExitStack() as cleanup, kb.write_txn(conn):
        require_open_plan(conn, task_id)
        task = kb.get_task(conn, task_id)
        if pinned_tenant and task.tenant != pinned_tenant:
            raise ValueError("No matching plan in this tenant")
        root = _directory(task, environment)
        report = _relative_file(root, report_path)
        raw = read_version_bytes(report)
        classname = _visible(classname, "class name") if classname else ""
        name = _visible(name, "case name")
        case, result = _case(raw, classname, name)
        report_uri = report.as_uri()
        if kb.redact_review_value(str(report)) != str(report) or kb.redact_review_value(report_uri) != report_uri:
            raise ValueError("The test report location contains protected information")
        summary = {"environment": environment, "classname": classname, "case": name, "outcome": result,
                   "report_uri": report_uri, "report_sha256": hashlib.sha256(raw).hexdigest()}
        summary["caption"] = f"{environment} | {classname + '::' if classname else ''}{name} | {result} | {summary['report_sha256'][:12]}"
        uri = report_uri + "#junit-" + review_digest([classname, name])
        origin = {"provider": "junit-case", "uri": uri, **summary}
        image_receipt = None
        if capture_path:
            data, digest, capture_uri = _capture(root, capture_path, case)
            image_receipt = store_source_snapshot(conn, task_id, "test-capture.png", data, "image/png",
                                                  {**origin, "provider": "junit-capture", "uri": uri + "-png",
                                                   "capture_uri": capture_uri},
                                                  author, cleanup=cleanup)
            origin["capture_sha256"] = digest
            origin["capture_attachment_id"] = image_receipt["attachment_id"]
        encoded = json.dumps({**summary, "capture_sha256": origin.get("capture_sha256")}, ensure_ascii=False,
                             indent=2).encode("utf-8")
        receipt = store_source_snapshot(conn, task_id, "test-outcome.json", encoded, "application/json", origin,
                                        author, cleanup=cleanup)
        return {"outcome": receipt, "capture": image_receipt}


def source_reader(task):
    """Compare only files under the currently configured directory for the plan's scope."""
    observed = {}

    def file_status(root, uri, expected):
        if not uri:
            return "location_unknown"
        prefix = root.as_uri().rstrip("/") + "/"
        if not uri.startswith(prefix):
            return "outside_directory"
        path = _relative_file(root, unquote(uri[len(prefix):], errors="strict"))
        if path.as_uri() != uri:
            return "outside_directory"
        if uri not in observed:
            try:
                observed[uri] = hashlib.sha256(read_version_bytes(path)).hexdigest()
            except FileNotFoundError:
                return "missing"
        return "match" if observed[uri] == expected else "changed"

    def compare(version):
        origin = version["origin"]
        try:
            root = _directory(task, origin["environment"])
            report = file_status(root, origin["report_uri"], origin["report_sha256"])
            checks = {"report": report}
            if origin["provider"] == "junit-capture":
                checks["capture"] = file_status(root, origin.get("capture_uri"), version["sha256"])
        except (KeyError, OSError, RuntimeError, ValueError):
            return {"status": "unavailable"}
        status = next((v for v in ("missing", "changed", "outside_directory", "location_unknown")
                       if v in checks.values()), "match")
        return {"status": status, **checks}

    return compare


def evidence_manifest(sources):
    captures = {s["attachment_id"]: s for s in sources if (s.get("origin") or {}).get("provider") == "junit-capture"}
    entries = []
    for source in sources:
        origin = source.get("origin") or {}
        if origin.get("provider") != "junit-case":
            continue
        entry = {key: origin[key] for key in ("environment", "classname", "case", "outcome", "caption", "report_sha256")}
        entry["outcome_attachment_id"] = source["attachment_id"]
        if "capture_attachment_id" in origin:
            capture = captures.pop(origin["capture_attachment_id"], None)
            if (not capture or capture["sha256"] != origin["capture_sha256"]
                    or capture["origin"]["uri"] != origin["uri"] + "-png"
                    or capture["origin"]["report_sha256"] != origin["report_sha256"]):
                raise ValueError("Include the matching captured image alongside its selected JUnit result")
            entry.update(capture_attachment_id=capture["attachment_id"], capture_sha256=capture["sha256"], size=capture["size"])
        entries.append(entry)
    if captures:
        raise ValueError("Include the recorded test outcome for every selected JUnit capture")
    if len({e["caption"] for e in entries}) != len(entries):
        raise ValueError("Select each test case revision once")
    return entries


def check_word_evidence(body, ns, main, package, xml, expected):
    """Require each reported outcome and, when selected, its embedded image beside the caption."""
    office = ("http://schemas.openxmlformats.org/officeDocument/2006/relationships",
              "http://purl.oclc.org/ooxml/officeDocument/relationships")
    drawings = ("http://schemas.openxmlformats.org/drawingml/2006/main",
                "http://purl.oclc.org/ooxml/drawingml/main")
    directory, name = posixpath.split(main)
    references = {}
    if any("capture_sha256" in entry for entry in expected):
        rels = xml(posixpath.join(directory, "_rels", name + ".rels"))
        for rel in rels.findall("{http://schemas.openxmlformats.org/package/2006/relationships}Relationship"):
            if rel.get("TargetMode", "Internal") != "Internal" or rel.get("Type") not in {u + "/image" for u in office}:
                continue
            target = rel.get("Target", "")
            parsed = urlsplit(target)
            if not target or parsed.scheme or parsed.netloc or parsed.query or parsed.fragment or "\\" in target:
                continue
            part = posixpath.normpath(posixpath.join(directory, target)).lstrip("/")
            rid = rel.get("Id")
            if rid in references or part.startswith("../") or part in (".", ".."):
                raise ValueError("Invalid embedded image relationship in the evidence document")
            references[rid] = part
    media = {}
    filenames = set()
    duplicates = set()
    for item in package.infolist():
        if item.filename in filenames:
            duplicates.add(item.filename)
        filenames.add(item.filename)
    captions = {e["caption"]: e for e in expected}
    seen = set()
    for parent in body.iter():
        children = list(parent)
        for index, para in enumerate(children):
            if para.tag != ns + "p":
                continue
            caption = "".join(n.text or "" for n in para.iter(ns + "t"))
            entry = captions.get(caption)
            if entry is None:
                continue
            if caption in seen:
                raise ValueError("Include each evidence caption exactly once")
            seen.add(caption)
            if "capture_sha256" not in entry:
                continue
            nearby = [p for p in children[max(0, index-1):index+2] if p.tag == ns + "p"]
            parts = {references.get(blip.get("{" + uri + "}embed")) for p in nearby for drawing in p.iter(ns + "drawing")
                     for dn in drawings for blip in drawing.iter("{" + dn + "}blip") for uri in office}
            for part in parts - {None}:
                if part in duplicates or part not in filenames or package.getinfo(part).file_size != entry["size"]:
                    continue
                if part not in media:
                    media[part] = hashlib.sha256(package.read(part)).hexdigest()
                if media[part] == entry["capture_sha256"]:
                    break
            else:
                raise ValueError("Embed the selected PNG next to its exact test outcome caption")
    if seen != captions.keys():
        raise ValueError("Include each approved test outcome caption as a paragraph in the submitted DOCX")
