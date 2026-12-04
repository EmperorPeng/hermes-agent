"""Evidence and operator refusals for exact profile entries proposed by unattended reviews."""

from contextlib import closing
from contextvars import ContextVar
from datetime import UTC, date, datetime
import math
import time

from approval.staged_intent import StagedIntentError, digest
from session_rules.activity import DEFAULT_SESSION_RETENTION_DAYS


review_conversation = ContextVar("adele_preference_review_conversation", default=None)


def schema(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS preference_observations (
        profile TEXT NOT NULL, base TEXT NOT NULL, entry TEXT NOT NULL, conversation TEXT NOT NULL,
        observed INTEGER NOT NULL, PRIMARY KEY(profile,base,entry,conversation))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS preference_refusals (
        profile TEXT NOT NULL, entry TEXT NOT NULL, PRIMARY KEY(profile,entry))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS preference_claims (
        profile TEXT NOT NULL, entry TEXT NOT NULL, proposal TEXT NOT NULL, PRIMARY KEY(profile,entry))""")
    conn.execute("CREATE INDEX IF NOT EXISTS preference_observation_age ON preference_observations(observed)")


def _cutoff():
    return int(time.time()) - DEFAULT_SESSION_RETENTION_DAYS * 86400


def prune_observations():
    from approval.intent_journal import open_intent_journal, read_intent_journal
    from hermes_cli.sqlite_util import transaction
    from hermes_constants import get_default_hermes_root

    root = get_default_hermes_root().resolve()
    conn = read_intent_journal(root)
    if conn is None:
        return
    with closing(conn):
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='preference_observations'").fetchone():
            return
        if not conn.execute("SELECT 1 FROM preference_observations WHERE observed<=? LIMIT 1", (_cutoff(),)).fetchone():
            return
    with transaction(open_intent_journal(schema, root=root), immediate=True) as conn:
        conn.execute("DELETE FROM preference_observations WHERE observed<=?", (_cutoff(),))


def record_observation(profile, base, formation):
    from approval.intent_journal import open_intent_journal
    from hermes_cli.sqlite_util import transaction

    conversation = review_conversation.get()
    if not conversation:
        raise StagedIntentError("The originating conversation could not be identified. No preference was promoted.")
    with transaction(open_intent_journal(schema), immediate=True) as conn:
        require_allowed(conn, profile, formation)
        conn.execute("DELETE FROM preference_observations WHERE observed<=?", (_cutoff(),))
        observed = int(time.time())
        for key in formation["keys"]:
            conn.execute("INSERT OR IGNORE INTO preference_observations VALUES (?,?,?,?,?)",
                         (profile, base, key, digest([profile, conversation]), observed))


def require_allowed(conn, profile, formation):
    for key in formation["keys"]:
        if conn.execute("SELECT 1 FROM preference_refusals WHERE profile=? AND entry=?", (profile, key)).fetchone():
            raise StagedIntentError("A user previously rejected this profile suggestion. The profile was left unchanged.")
        _require_idle(conn, profile, key)


def _require_idle(conn, profile, key):
    if conn.execute("SELECT 1 FROM preference_claims WHERE profile=? AND entry=?", (profile, key)).fetchone():
        raise StagedIntentError("Another decision for this preference is being applied or its outcome is unknown.")


def reject(conn, profile, formation):
    for key in formation["keys"]:
        _require_idle(conn, profile, key)
        conn.execute("INSERT OR IGNORE INTO preference_refusals VALUES (?,?)", (profile, key))
        conn.execute("DELETE FROM preference_observations WHERE profile=? AND entry=?", (profile, key))


def entry_limits(settings, policy_key):
    policies = settings.get("per_entry", {})
    if not isinstance(policies, dict) or not isinstance(policies.get(policy_key, {}), dict):
        raise StagedIntentError("Check the per-entry preference formation policy.")
    limits = {**settings, **policies.get(policy_key, {})}
    sessions, days, fraction = (limits.get("min_conversations", 2), limits.get("min_days", 0),
                                limits.get("prior_age_fraction", 0))
    if (type(sessions) is not int or sessions < 2 or type(days) is not int or days < 0
            or type(fraction) not in (float, int) or not 0 <= fraction <= 1):
        raise StagedIntentError("Invalid preference formation policy. Check min_conversations, min_days and prior_age_fraction.")
    return sessions, days, fraction


def formation_settings():
    from hermes_cli.config import load_config_readonly

    settings = load_config_readonly().get("memory", {}).get("preference_formation", {})
    if not isinstance(settings, dict):
        raise StagedIntentError("Check memory.preference_formation before promoting a suggestion.")
    return settings


def assess(conn, profile, base, formation):
    if formation["base"] != base:
        raise StagedIntentError("The profile changed since this suggestion was observed. Review fresh observations.")
    require_allowed(conn, profile, formation)
    settings = formation_settings()
    lines, observations = [], {}
    ready = True
    for index, key in enumerate(formation["keys"], 1):
        policy_key = formation["previous_keys"].get(key, key)
        sessions, days, fraction = entry_limits(settings, policy_key)
        count, first, last = conn.execute("""SELECT COUNT(*), MIN(observed), MAX(observed)
            FROM preference_observations WHERE profile=? AND base=? AND entry=? AND observed>?""",
                                         (profile, base, key, _cutoff())).fetchone()
        if not count:
            raise StagedIntentError("Observation history is unavailable. No preference was promoted.")
        first_day = datetime.fromtimestamp(first, UTC).date()
        last_day = datetime.fromtimestamp(last, UTC).date()
        observations[key] = {"conversations": count, "first_day": first_day.isoformat(), "last_day": last_day.isoformat()}
        required_days = days
        prior_dates = formation["previous_dates"]
        previous = prior_dates.get(key)
        if previous:
            prior_days = max(0, (first_day - date.fromisoformat(previous)).days)
            required_days = max(days, math.ceil(prior_days * fraction))
        unknown = key in prior_dates and previous is None
        qualifies = (count >= sessions and last > first and (last_day - first_day).days >= required_days
                     and not (fraction and unknown))
        ready = ready and qualifies
        lines.append(f"Candidate {index} (policy key {policy_key}): {count}/{sessions} distinct conversations; "
                     f"{first_day} to {last_day} UTC, {(last_day - first_day).days}/{required_days} days."
                     + (f" Previous entry first recorded {previous}." if previous else "")
                     + (" Prior formation date unknown." if unknown else ""))
    return ready, "\n".join(lines), observations


def review_summary(profile, base, formation):
    from approval.intent_journal import open_intent_journal
    with closing(open_intent_journal(schema)) as conn:
        return assess(conn, profile, base, formation)[:2]
