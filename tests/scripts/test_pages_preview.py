"""Which Pages previews exist, which build serves them, what the PR is told."""

import importlib.util
import io
import json
import zipfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[2] / ".github" / "scripts" / "pages_preview.py"
spec = importlib.util.spec_from_file_location("pages_preview", SCRIPT)
assert spec and spec.loader
pages = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pages)

REPO = "o/r"
OLD, NEW = "a" * 40, "b" * 40


def pull(number, ref, state="open", repo=REPO, sha=NEW):
    return {
        "number": number,
        "state": state,
        "head": {"ref": ref, "sha": sha, "repo": {"full_name": repo}},
    }


def branch(name, sha=NEW):
    return {"name": name, "commit": {"sha": sha}}


def artifact(name, created="2026-01-01", ident=1, **run):
    return {
        "id": ident,
        "name": name,
        "created_at": created,
        "expired": False,
        "workflow_run": {
            "head_branch": "master",
            "repository_id": 1,
            "head_repository_id": 1,
            **run,
        },
    }


def test_plan_covers_open_pulls_and_loose_branches():
    previews = pages.plan_previews(
        [
            pull(4, "feature"),
            pull(5, "evil", repo="fork/r"),
            pull(3, "done", state="closed"),
            pull(2, "reused", state="closed", sha=OLD),
            {"number": 1, "state": "open", "head": {"ref": "x", "repo": None}},
        ],
        [
            branch("master"),
            branch("feature"),
            branch("done"),
            branch("reused"),
            branch("loose"),
        ],
        REPO,
        "master",
    )
    assert {p["id"]: p["pr"] for p in previews} == {
        "4": 4,
        "branch-loose": None,
        "branch-reused": None,
    }


def test_branch_ids_are_safe_and_distinct():
    names = ["a/b", "a-b", "A-b", "6", "../..", "ünï"]
    ids = [pages.branch_id(name) for name in names]
    assert len(set(ids)) == len(ids)
    for ident in ids:
        assert ident.startswith("branch-")
        assert "/" not in ident


def test_only_artifacts_of_default_and_preview_branch_runs_are_trusted():
    good = artifact("good")
    preview = artifact("preview", head_branch="preview/x")
    found = pages.trusted_artifacts(
        [
            good,
            preview,
            artifact("fork", head_repository_id=2),
            artifact("fork preview", head_branch="preview/x", head_repository_id=2),
            artifact("branch", head_branch="feature"),
            {**artifact("old"), "expired": True},
            {**artifact("no run"), "workflow_run": None},
        ],
        "master",
    )
    assert found == [good, preview]


def test_the_exact_build_wins_else_the_newest_older_one():
    preview = {"id": "4", "sha": NEW}
    older = artifact(f"pages-preview-4-{OLD}", "2026-02-01")
    exact = artifact(f"pages-preview-4-{NEW}", "2026-01-01")
    other = artifact(f"pages-preview-41-{NEW}", "2026-03-01")
    assert pages.pick_artifact([older, exact, other], preview) == exact
    assert pages.pick_artifact([older, other], preview) == older
    assert pages.pick_artifact([other], preview) is None


def test_comments_tell_success_failure_and_what_stays_online():
    preview = {"id": "4", "sha": NEW, "state": "current", "built_sha": NEW}
    ok = pages.comment_body(preview, "https://s/", "https://run", deployed=True)
    assert "✅" in ok and "https://s/pr-preview/4/docs/" in ok

    stale = {**preview, "state": "stale", "built_sha": OLD}
    failed = pages.comment_body(stale, "https://s/", "https://run", deployed=True)
    assert "❌" in failed and OLD in failed and "stays online" in failed

    undeployed = pages.comment_body(preview, "https://s/", "https://run", False)
    assert "❌" in undeployed and "as it was before" in undeployed

    missing = {"id": "4", "sha": NEW, "state": "missing"}
    nothing = pages.comment_body(missing, "https://s/", "https://run", deployed=True)
    assert "❌" in nothing and "pr-preview/4" not in nothing


def test_assemble_extracts_each_preview_into_its_directory(tmp_path, mocker):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zipped:
        zipped.writestr("index.html", "hello")
        zipped.writestr("docs/index.html", "docs")
    mocker.patch.object(pages, "gh", return_value=buffer.getvalue())
    mocker.patch.object(
        pages, "list_artifacts", return_value=[artifact(f"pages-preview-4-{OLD}")]
    )
    output = tmp_path / "out"
    mocker.patch.dict(
        "os.environ",
        {
            "GITHUB_OUTPUT": str(output),
            "PREVIEWS": json.dumps(
                [{"id": "4", "sha": NEW, "pr": 4}, {"id": "5", "sha": NEW, "pr": 5}]
            ),
        },
    )

    pages.command_assemble(REPO, "master", tmp_path / "site")

    assert (tmp_path / "site/pr-preview/4/docs/index.html").read_text() == "docs"
    report = json.loads(output.read_text().removeprefix("report="))
    assert [p["state"] for p in report] == ["stale", "missing"]


@pytest.mark.parametrize("changed", [False, True])
def test_the_comment_is_sticky_and_only_updated_on_news(mocker, changed):
    preview = {"id": "4", "sha": NEW, "pr": 4, "state": "missing"}
    body = pages.comment_body(preview, "https://s/", "https://run/1", True)
    existing = {"id": 9, "body": body, "user": {"login": "github-actions[bot]"}}
    mocker.patch.object(pages, "gh_list", return_value=[existing])
    gh = mocker.patch.object(pages, "gh")
    if changed:
        preview = {**preview, "sha": OLD}
    mocker.patch.dict(
        "os.environ",
        {
            "REPORT": json.dumps([preview]),
            "DEPLOYED": "true",
            "SITE_URL": "https://s/",
            "RUN_URL": "https://run/2",
        },
    )

    pages.command_comment(REPO)

    assert gh.call_count == (1 if changed else 0)
