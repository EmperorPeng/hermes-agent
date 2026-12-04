"""Review one selected GitHub PR against a local editor checkout without reading its source files."""

import json
import os
import re
import subprocess
from pathlib import Path

from hermes_cli.kanban_db import get_current_board
from hermes_cli.kanban_operator_review import review_digest
from hermes_cli.kanban_pr_acceptance import _api, _GateAuthError, _PR
from hermes_cli.source_check import _git_stdout
from hermes_cli.source_releases import _GITHUB_ORIGIN
from hermes_constants import get_hermes_home


_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")


def _installed_tool(name, workspace):
    # Never let Windows resolve git.exe or gh.exe from the editor checkout.
    filename = name + ".exe" if os.name == "nt" else name
    for directory in os.get_exec_path():
        if not Path(directory).is_absolute():
            continue
        candidate = Path(directory) / filename
        try:
            executable = candidate.resolve(strict=True)
            if not executable.is_relative_to(workspace) and executable.is_file() and os.access(executable, os.X_OK):
                return str(executable)
        except (OSError, RuntimeError):
            continue
    raise ValueError(f"Install {name} on PATH outside the selected workspace.")


def _checkout(workspace, repository):
    try:
        root = Path(workspace).resolve(strict=True)
        git = _installed_tool("git", root)
        top = _git_stdout(["rev-parse", "--show-toplevel"], cwd=root, git=git)
        if not top or Path(top).resolve(strict=True) != root:
            raise ValueError("Select the root folder of the Git checkout open in your editor.")
    except (OSError, RuntimeError):
        raise ValueError("The selected local checkout is unavailable.") from None
    origin = _git_stdout(["config", "--local", "--get", "remote.origin.url"], cwd=root, git=git)
    match = _GITHUB_ORIGIN.fullmatch(origin or "")
    if not match or match[1].casefold() != repository.casefold():
        raise ValueError("The checkout must have a GitHub origin matching the selected PR repository.")
    head = _git_stdout(["rev-parse", "--verify", "HEAD"], cwd=root, git=git)
    if not head or not _OID.fullmatch(head):
        raise ValueError("The selected checkout has no readable commit.")
    return root, head


def inspect(workspace, url, scope, profile):
    match = _PR.fullmatch(url)
    if not match or len(match[2]) > 10 or int(match[2]) > 2147483647:
        raise ValueError("Select an exact https://github.com/OWNER/REPO/pull/NUMBER URL.")
    repo, number = match[1], int(match[2])
    owner, name = repo.split("/")
    if owner in (".", "..") or name in (".", ".."):
        raise ValueError("Invalid repository identifier.")
    root, head = _checkout(workspace, repo)
    # Only the selected repository name and PR number go to GitHub. Local commit,
    # customer, board, project and filesystem information stay in the operator process.
    query = ("query { viewer { id login } repository(owner: " + json.dumps(owner)
             + ", name: " + json.dumps(name) + ") { id nameWithOwner pullRequest(number: "
             + str(number) + ") { id number url state headRefOid updatedAt } } }")
    gh = _installed_tool("gh", root)
    try:
        data = _api("graphql", query=query, profile_home=str(get_hermes_home()), executable=gh)["data"]
        viewer, remote = data["viewer"], data["repository"]
        pr = remote["pullRequest"]
        if (remote["nameWithOwner"].casefold() != repo.casefold() or pr["number"] != number
                or pr["url"].casefold() != url.casefold() or not _OID.fullmatch(pr["headRefOid"])
                or pr["state"] not in {"OPEN", "CLOSED", "MERGED"}
                or not all(isinstance(v, str) and v for v in
                           (viewer["id"], viewer["login"], remote["id"], pr["id"], pr["updatedAt"]))):
            raise ValueError("Different or incomplete PR identity.")
    except _GateAuthError:
        raise ValueError("This profile cannot access the selected GitHub pull request. Check its gh login and repository access.") from None
    except (KeyError, TypeError, ValueError, AttributeError, OSError, subprocess.SubprocessError):
        raise ValueError("Could not verify this pull request with the current profile's GitHub access.") from None
    if _checkout(workspace, repo) != (root, head):
        raise ValueError("The local checkout changed while reading the PR. Review it again.")
    source = {"url": pr["url"], "repository": remote["nameWithOwner"], "number": number, "state": pr["state"],
              "updated_at": pr["updatedAt"], "pr_head": pr["headRefOid"], "checkout_head": head,
              "same_commit": head == pr["headRefOid"]}
    revision = review_digest([get_current_board(), scope, profile, str(root), viewer["id"], remote["id"], pr["id"], source])
    return {"account": viewer["login"], "revision": revision, "source": source}
