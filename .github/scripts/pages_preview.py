"""The GitHub Pages previews of open pull requests and branches.

A Pages deployment always replaces the whole site, so ``gh-pages.yml`` does not
patch the live site: every run works out which previews should exist right now
and assembles production plus exactly those. That makes a run idempotent, a
dropped or repeated run harmless, and a closed pull request's preview
disappear by itself. Built previews are kept as artifacts, one per preview and
commit, so unchanged ones are not rebuilt and a failed build keeps the
preview of the previous commit online.

Commands: ``plan``, ``assemble <site dir>``, ``comment``. They talk to GitHub
through the ``gh`` CLI (``GH_TOKEN``) and need ``GITHUB_REPOSITORY``.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional

ARTIFACT_PREFIX = "pages-preview-"
COMMENT_MARKER = "<!-- vulquantafs-pages-preview -->"

Preview = Dict[str, Any]


def branch_id(branch: str) -> str:
    """A directory name for a branch that cannot collide with a PR number or
    with another branch."""
    slug = re.sub(r"[^a-z0-9._-]+", "-", branch.lower()).strip("-.")[:60]
    if slug != branch or not slug:
        slug = f"{slug}-{hashlib.sha256(branch.encode()).hexdigest()[:8]}"
    return f"branch-{slug}"


def artifact_name(preview_id: str, sha: str) -> str:
    return f"{ARTIFACT_PREFIX}{preview_id}-{sha}"


def plan_previews(
    pulls: List[dict], branches: List[dict], repo: str, default_branch: str
) -> List[Preview]:
    """The previews that should be online.

    One per open pull request of this repository (never of a fork: its code
    would be served from this site), and one per other branch. A branch whose
    head is exactly what a closed pull request ended with has no preview: the
    preview was removed with the pull request.
    """

    def own(pull: dict) -> bool:
        head_repo = pull["head"].get("repo")
        return bool(head_repo) and head_repo["full_name"] == repo

    previews: List[Preview] = []
    covered = set()
    finished = set()
    for pull in pulls:
        if not own(pull):
            continue
        head = pull["head"]
        if pull["state"] == "open":
            covered.add(head["ref"])
            previews.append(
                {"id": str(pull["number"]), "sha": head["sha"], "pr": pull["number"]}
            )
        else:
            finished.add((head["ref"], head["sha"]))
    for branch in branches:
        name, sha = branch["name"], branch["commit"]["sha"]
        if name == default_branch or name in covered or (name, sha) in finished:
            continue
        previews.append({"id": branch_id(name), "sha": sha, "pr": None})
    return sorted(previews, key=lambda preview: preview["id"])


def trusted_artifacts(artifacts: List[dict], default_branch: str) -> List[dict]:
    """Only artifacts made by this repository's runs on the default branch or
    on a preview/ branch.

    A fork's pull request can upload an artifact of any name; it must never
    end up on the site.
    """

    def trusted(artifact: dict) -> bool:
        run = artifact.get("workflow_run") or {}
        branch = run.get("head_branch") or ""
        return (
            not artifact.get("expired")
            and (branch == default_branch or branch.startswith("preview/"))
            and run.get("repository_id") is not None
            and run.get("repository_id") == run.get("head_repository_id")
        )

    return [artifact for artifact in artifacts if trusted(artifact)]


def pick_artifact(artifacts: List[dict], preview: Preview) -> Optional[dict]:
    """The build of the preview's commit, else its newest older build."""
    pattern = re.compile(
        re.escape(ARTIFACT_PREFIX + preview["id"]) + r"-([0-9a-f]{40})"
    )
    own = [a for a in artifacts if pattern.fullmatch(a["name"])]
    exact = artifact_name(preview["id"], preview["sha"])
    own.sort(key=lambda a: (a["name"] == exact, a["created_at"]), reverse=True)
    return own[0] if own else None


def comment_body(preview: Preview, site_url: str, run_url: str, deployed: bool) -> str:
    """The sticky comment of one pull request.

    ``preview["state"]`` is ``current``, ``stale`` (an older commit's build is
    online) or ``missing``; ``deployed`` says whether the site deployment of
    this run succeeded.
    """
    url = f"{site_url}pr-preview/{preview['id']}/"
    links = f"- Web frontend: {url}\n- Documentation: {url}docs/"
    sha = preview["sha"]
    if deployed and preview["state"] == "current":
        text = f"### ✅ Pages preview deployed\n\nCommit `{sha}`\n\n{links}"
    else:
        text = f"### ❌ Pages preview failed\n\nCommit `{sha}` was not deployed."
        if not deployed:
            text += " The site stays as it was before this run."
        elif preview.get("built_sha"):
            text += (
                f" The preview of commit `{preview['built_sha']}` stays online:"
                f"\n\n{links}"
            )
        text += f"\n\n[Workflow run]({run_url})"
    return f"{COMMENT_MARKER}\n{text}\n"


# -- talking to GitHub --------------------------------------------------------


def gh(*args: str, data: Optional[dict] = None) -> bytes:
    command = ["gh", "api", *args]
    if data is not None:
        command += ["--input", "-"]
    # A fixed program with an argument list, no shell.
    return subprocess.run(  # noqa: S603
        command,
        input=json.dumps(data).encode() if data is not None else None,
        check=True,
        stdout=subprocess.PIPE,
    ).stdout


def gh_list(path: str, jq: str = ".[]") -> List[dict]:
    output = gh("--paginate", path, "--jq", f"{jq} | @json")
    return [json.loads(line) for line in output.decode().splitlines() if line]


def list_artifacts(repo: str, default_branch: str) -> List[dict]:
    found = gh_list(f"repos/{repo}/actions/artifacts?per_page=100", ".artifacts[]")
    return trusted_artifacts(found, default_branch)


def set_output(name: str, value: str) -> None:
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write(f"{name}={value}\n")


def command_plan(repo: str, default_branch: str) -> None:
    previews = plan_previews(
        gh_list(f"repos/{repo}/pulls?state=all&per_page=100"),
        gh_list(f"repos/{repo}/branches?per_page=100"),
        repo,
        default_branch,
    )
    built = {a["name"] for a in list_artifacts(repo, default_branch)}
    builds = [p for p in previews if artifact_name(p["id"], p["sha"]) not in built]
    set_output("previews", json.dumps(previews))
    set_output("builds", json.dumps(builds))


def command_assemble(repo: str, default_branch: str, site: Path) -> None:
    previews: List[Preview] = json.loads(os.environ["PREVIEWS"])
    artifacts = list_artifacts(repo, default_branch)
    for preview in previews:
        artifact = pick_artifact(artifacts, preview)
        if artifact is None:
            preview["state"] = "missing"
            continue
        archive = gh(f"repos/{repo}/actions/artifacts/{artifact['id']}/zip")
        with zipfile.ZipFile(io.BytesIO(archive)) as zipped:
            zipped.extractall(site / "pr-preview" / preview["id"])
        built_sha = artifact["name"][-40:]
        preview["built_sha"] = built_sha
        preview["state"] = "current" if built_sha == preview["sha"] else "stale"
    set_output("report", json.dumps(previews))


def command_comment(repo: str) -> None:
    deployed = os.environ["DEPLOYED"] == "true"
    previews: List[Preview] = json.loads(os.environ["REPORT"])
    for preview in previews:
        number = preview["pr"]
        if number is None:
            continue
        body = comment_body(
            preview, os.environ["SITE_URL"], os.environ["RUN_URL"], deployed
        )
        comments = gh_list(f"repos/{repo}/issues/{number}/comments?per_page=100")
        existing = next(
            (
                c
                for c in comments
                if c["body"].startswith(COMMENT_MARKER)
                and c["user"]["login"] == "github-actions[bot]"
            ),
            None,
        )
        if existing is None:
            gh(f"repos/{repo}/issues/{number}/comments", data={"body": body})
            continue
        # Runs rebuild every preview's report; only real news is written. A
        # success comment of the same commit also survives a rerun's link.
        first_lines = body.split("\n\n[Workflow run]")[0].strip()
        if existing["body"].split("\n\n[Workflow run]")[0].strip() != first_lines:
            gh(
                "--method",
                "PATCH",
                f"repos/{repo}/issues/comments/{existing['id']}",
                data={"body": body},
            )


def main(argv: List[str]) -> None:
    repo = os.environ["GITHUB_REPOSITORY"]
    default_branch = os.environ.get("DEFAULT_BRANCH") or "master"
    if argv[:1] == ["plan"]:
        command_plan(repo, default_branch)
    elif argv[:1] == ["assemble"] and len(argv) == 2:
        command_assemble(repo, default_branch, Path(argv[1]))
    elif argv == ["comment"]:
        command_comment(repo)
    else:
        sys.exit("usage: pages_preview.py plan | assemble <site> | comment")


if __name__ == "__main__":
    main(sys.argv[1:])
