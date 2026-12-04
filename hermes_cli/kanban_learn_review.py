"""Check pinned Learn sources without transmitting local claims, summaries or draft text."""

from functools import lru_cache

from hermes_cli.kanban_learn import article_url
from hermes_cli.kanban_learn_article import LearnHttpError, inspect_article
from hermes_cli.kanban_operator_review import review_digest


def _read(url):
    try:
        return {"article": inspect_article(url)}
    except LearnHttpError as exc:
        if exc.location:
            return {"redirect": exc.location, "http_status": exc.status}
        state = {401: "access_denied", 403: "access_denied", 404: "not_found_or_inaccessible",
                 410: "address_gone"}.get(exc.status, "unavailable")
        return {"state": state, "http_status": exc.status}
    except (ValueError, RecursionError):
        return {"state": "unavailable"}


def _observation(pin, read):
    url = article_url(pin["selected_url"])
    chain = []
    for _ in range(6):
        if any(hop["url"] == url for hop in chain):
            return {"state": "unavailable", "redirects": chain}
        result = read(url)
        if "redirect" in result:
            chain.append({"url": url, "location": result["redirect"], "http_status": result["http_status"]})
            url = result["redirect"]
            continue
        if "article" not in result:
            return {**result, "redirects": chain}
        article = result["article"]
        if article["document_id"] != pin["document_id"]:
            state = "different_document"
        elif article["canonical_url"] != pin["canonical_url"] or any(h["http_status"] in (301, 308) for h in chain):
            state = "moved"
        elif chain:
            state = "redirected"
        elif article["revision"] != pin["revision"]:
            state = "updated"
        else:
            state = "unchanged"
        return {"state": state, "observed": article, "redirects": chain,
                "content_changed": article["content_sha256"] != pin["content_sha256"]}
    return {"state": "unavailable", "redirects": chain}


def checks(case, entries, key=None):
    # Include URLs reached by redirects in the per-command cache, including unsuccessful reads.
    read = lru_cache(maxsize=None)(_read)
    drafts = [row for row in entries if row["kind"] == "reply-draft"]
    result = []
    for row in entries:
        if row["kind"] != "evidence" or not row.get("learn_article") or (key is not None and row["key"] != key):
            continue
        pin = row["learn_article"]
        observation = _observation(pin, read)
        cited = [draft["key"] for draft in drafts if row["key"] in draft.get("evidence_keys", [])]
        impact = {"evidence_key": row["key"], "claim": row.get("claim"), "pinned_revision": pin["revision"],
                  "original_url": pin["selected_url"], "citing_drafts": cited, **observation}
        impact["observation_id"] = review_digest([case["owner"], case["tenant"], case["task_id"], row["id"], impact])
        result.append(impact)
    return {"sources": result, "drafts_without_citation_information": [
        draft["key"] for draft in drafts if "evidence_keys" not in draft]}


def review(case, entries, evidence_key, observation_id, decision):
    observations = checks(case, entries, evidence_key)["sources"]
    if len(observations) != 1 or observations[0]["observation_id"] != observation_id:
        raise ValueError("The selected Learn evidence or observation changed. Check its current impact again.")
    if decision not in ("retain", "revise", "defer"):
        raise ValueError("Choose retain, revise or defer for the cited evidence")
    return {**observations[0], "decision": decision}
