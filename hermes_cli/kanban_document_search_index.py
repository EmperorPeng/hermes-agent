"""Opt-in per-project substring filters. Every positive candidate still requires the signed DOCX."""

import hashlib
import os
from pathlib import Path

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_document_library import cited_files, project_reviews
from hermes_cli.kanban_document_review import DOCUMENT_CONTRACTS, _approved_review
from hermes_cli.kanban_document_search import _paragraphs


_FORMAT = 2
_BYTES = 16384


def _scope(conn, tenant, customer, project):
    row = conn.execute("SELECT id FROM document_search_scopes WHERE tenant=? AND customer=? AND project=?",
                       (tenant or "", customer, project)).fetchone()
    return row[0] if row else None


def _positions(gram, salt):
    digest = hashlib.blake2s(gram.encode("utf-8"), key=salt, digest_size=8).digest()
    return (int.from_bytes(digest[:4], "little") % (_BYTES * 8),
            int.from_bytes(digest[4:], "little") % (_BYTES * 8))


def _checksum(version, salt, bits):
    return hashlib.sha256(version.encode("ascii") + salt + bits).digest()


def _make_filter(conn, task, version):
    salt, bits, seen = os.urandom(16), bytearray(_BYTES), set()
    characters = 0
    for _, text in _paragraphs(conn, task, version):
        folded = text.casefold()
        characters += len(folded)
        if characters > 2_000_000:
            return None
        for start in range(len(folded) - 2):
            gram = folded[start:start+3]
            if gram in seen:
                continue
            seen.add(gram)
            if len(seen) > 75_000:
                return None
            for bit in _positions(gram, salt):
                bits[bit // 8] |= 1 << (bit % 8)
    return salt, bytes(bits)


def index_reader(conn, tenant, customer, project, terms):
    # Previous board versions can still be opened as read-only snapshots.
    exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='document_search_filters'").fetchone()
    scope = _scope(conn, tenant, customer, project) if exists else None
    grams = {term[i:i+3] for term in terms for i in range(len(term) - 2)}

    def excludes(task, file, approval):
        if scope is None or not grams:
            return False
        row = conn.execute("SELECT salt,bits,checksum FROM document_search_filters WHERE scope_id=? AND task_id=? "
                           "AND attachment_id=? AND revision=? AND format=? AND approval_id=?",
                           (scope, task, file["attachment_id"], file["sha256"], _FORMAT, approval)).fetchone()
        if not row:
            return False
        salt, bits, checksum = row
        if (not isinstance(salt, bytes) or len(salt) != 16 or not isinstance(bits, bytes) or len(bits) != _BYTES
                or checksum != _checksum(file["sha256"], salt, bits)):
            return False
        return any(not bits[bit // 8] & (1 << (bit % 8)) for gram in grams for bit in _positions(gram, salt))
    return excludes


def refresh_card(conn, task_id, *, expected_scope=None):
    results = {"prepared": 0, "unchanged": 0, "unavailable": 0, "over_budget": 0}
    if not conn.execute("SELECT 1 FROM document_search_scopes LIMIT 1").fetchone():
        return results
    task = kb.get_task(conn, task_id)
    if not task or task.status != "done" or task.completion_contract not in DOCUMENT_CONTRACTS:
        return results
    row, binding, metadata = _approved_review(conn, task_id, task.completion_contract)
    versions = metadata["document_versions"]
    filing = versions.get("filing")
    if row["handoff_digest"] is None or not filing or filing["tenant"] != task.tenant:
        return results
    scope = _scope(conn, filing["tenant"], filing["customer"], filing["project"])
    if scope is None or expected_scope is not None and scope != expected_scope:
        return results
    approval = binding["approval_event_id"]
    files = [v for _, v in cited_files(versions)] if not versions.get("plan") else []
    if versions.get("output"):
        files.append(versions["output"])
    for file in files:
        if Path(file["filename"]).suffix.lower() != ".docx":
            continue
        key = (file["attachment_id"], task_id, scope, approval, file["sha256"], _FORMAT)
        prior = conn.execute("SELECT salt,bits,checksum FROM document_search_filters WHERE attachment_id=? AND task_id=? "
                             "AND scope_id=? AND approval_id=? AND revision=? AND format=?", key).fetchone()
        if (prior and isinstance(prior[0], bytes) and len(prior[0]) == 16 and isinstance(prior[1], bytes)
                and len(prior[1]) == _BYTES and prior[2] == _checksum(file["sha256"], prior[0], prior[1])):
            results["unchanged"] += 1
            continue
        try:
            compiled = _make_filter(conn, task_id, file)
        except (ValueError, OSError, RuntimeError):
            results["unavailable"] += 1
            continue
        if compiled is None:
            results["over_budget"] += 1
            continue
        salt, bits = compiled
        with kb.write_txn(conn):
            # Revocation, archive or re-approval while analyzing a file must win.
            current, current_binding, _ = _approved_review(conn, task_id, task.completion_contract)
            if (current["status"] != "done" or current_binding != binding or current["handoff_digest"] != row["handoff_digest"]
                    or _scope(conn, filing["tenant"], filing["customer"], filing["project"]) != scope
                    or not conn.execute("SELECT 1 FROM task_attachments WHERE id=? AND task_id=?",
                                        (file["attachment_id"], task_id)).fetchone()):
                results["unavailable"] += 1
                continue
            conn.execute("INSERT OR REPLACE INTO document_search_filters "
                         "(attachment_id,task_id,scope_id,approval_id,revision,format,salt,bits,checksum) "
                         "VALUES (?,?,?,?,?,?,?,?,?)", (*key, salt, bits, _checksum(file["sha256"], salt, bits)))
            results["prepared"] += 1
    return results


def configure(conn, tenant, customer, project, *, forget=False, limit=30, before=None):
    if (not all(isinstance(v, str) and 0 < len(v) <= 128 and v == v.strip() and v.isprintable() for v in (customer, project))
            or type(limit) is not int or not 1 <= limit <= 100 or before is not None and (type(before) is not int or before < 1)):
        raise ValueError("Choose a named customer and project, 1–100 cards and a positive approval cursor")
    with kb.write_txn(conn):
        if forget:
            scope = _scope(conn, tenant, customer, project)
            count = conn.execute("SELECT COUNT(*) FROM document_search_filters WHERE scope_id=?", (scope,)).fetchone()[0]
            conn.execute("DELETE FROM document_search_scopes WHERE id=?", (scope,))
            return {"enabled": False, "removed_filters": count}
        conn.execute("INSERT OR IGNORE INTO document_search_scopes(tenant,customer,project) VALUES (?,?,?)",
                     (tenant or "", customer, project))
        scope = _scope(conn, tenant, customer, project)
    cards = []
    for card, _ in project_reviews(conn, tenant, customer, project):
        if (card["card_status"] == "done" and card["handoff_integrity"] == "match"
                and (before is None or card["approval_event_id"] < before)):
            cards.append(card)
            if len(cards) > limit:
                break
    totals = {"prepared": 0, "unchanged": 0, "unavailable": 0, "over_budget": 0}
    for card in cards[:limit]:
        try:
            outcome = refresh_card(conn, card["task_id"], expected_scope=scope)
        except (ValueError, OSError, RuntimeError):
            totals["unavailable"] += 1
            continue
        for key, amount in outcome.items():
            totals[key] += amount
    return {"enabled": _scope(conn, tenant, customer, project) == scope, **totals,
            "next_before": cards[limit-1]["approval_event_id"] if len(cards) > limit else None}
