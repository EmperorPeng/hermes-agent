"""Content-free evidence identifying CLI session generations removed by retention."""

import hashlib
import json
import math
import re
from uuid import uuid4

_PREFIX = "adele.restore.pruned-cli.v1."
_DIGEST = re.compile(r"[0-9a-f]{64}")


def valid_proof(value):
    return isinstance(value, str) and _DIGEST.fullmatch(value) is not None


def _store_id(conn):
    row = conn.execute("SELECT value FROM state_meta WHERE key='store_instance_id'").fetchone()
    if not row or not isinstance(row[0], str) or not row[0]:
        raise OSError("Cannot identify the session store for CLI retention recovery")
    return row[0]


def _proof(store_id, sid, started_at):
    if not isinstance(sid, str) or type(started_at) not in (float, int) or not math.isfinite(started_at):
        raise OSError("Cannot identify a session generation for CLI retention recovery")
    identity = json.dumps([store_id, sid, float(started_at).hex()], ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(identity.encode("ascii")).hexdigest()


def remember(conn, proofs):
    conn.executemany("INSERT OR IGNORE INTO state_meta(key,value) VALUES(?,'1')", ((_PREFIX + p,) for p in proofs))


def record_pruned(conn, chunk):
    rows = conn.execute("SELECT id,started_at FROM sessions WHERE source='cli' AND id IN "
                        "(SELECT value FROM json_each(?))", (json.dumps(chunk),)).fetchall()
    if rows:
        # Older profiles can predate the store UUID. Establish it in the same
        # write as the removal, without changing an existing store's identity.
        conn.execute("INSERT OR IGNORE INTO state_meta(key,value) VALUES('store_instance_id',?)", (str(uuid4()),))
        store_id = _store_id(conn)
        remember(conn, (_proof(store_id, sid, started) for sid, started in rows))


def read_proofs(conn):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='state_meta'").fetchone():
        return frozenset()
    proofs = set()
    for key, value in conn.execute("SELECT key,value FROM state_meta WHERE key GLOB ?", (_PREFIX + "*",)):
        digest = key[len(_PREFIX):]
        if value != "1" or not valid_proof(digest):
            raise OSError("Invalid CLI retention recovery record")
        proofs.add(digest)
    return frozenset(proofs)


def matching_sessions(conn, proofs):
    if not proofs:
        return set()
    store_id = _store_id(conn)
    # An older snapshot can predate a source-label repair. The store, ID and
    # creation time identify the generation that the prune actually removed.
    rows = conn.execute("SELECT id,started_at FROM sessions")
    return {sid for sid, started in rows if _proof(store_id, sid, started) in proofs}
