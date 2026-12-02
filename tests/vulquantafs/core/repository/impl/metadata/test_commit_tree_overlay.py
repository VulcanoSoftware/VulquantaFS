"""A tree commit survives a removal the base tree no longer holds.

GitHub refuses a whole ``create_git_tree`` request with 422
``GitRPC::BadObjectState`` when one removal element names a path the
base tree does not have. The ref-update flush rebuilds its overlay from
bookkeeping that can lag behind what earlier commits already landed, so
one stale removal used to refuse the entire batch -- forever, since the
retry rebuilt the identical request on a frozen branch head.
"""

from unittest.mock import Mock

import pytest
from github import GithubException
from github.Repository import Repository

from vulquantafs.core.repository.impl.metadata.github_repo.gh_directory import (
    commit_tree_overlay,
)


def bad_object_state():
    return GithubException(
        422, {"message": "GitRPC::BadObjectState", "documentation_url": "..."}
    )


def repo_with_base():
    repo = Mock(spec=Repository)
    ref = Mock()
    ref.object.sha = "headsha"
    repo.get_git_ref.return_value = ref
    base = Mock()
    base.tree = Mock(sha="basetree")
    repo.get_git_commit.return_value = base
    repo.create_git_commit.return_value = Mock(sha="newsha")
    return repo, base


def removal(path):
    from github import InputGitTreeElement

    return InputGitTreeElement(path=path, mode="100644", type="blob", sha=None)


def create(path):
    from github import InputGitTreeElement

    return InputGitTreeElement(path=path, mode="100644", type="blob", content="")


def listing(*paths):
    tree = Mock()
    tree.truncated = False
    tree.tree = [Mock(path=p) for p in paths]
    return tree


class TestCommitTreeOverlay:
    def test_a_stale_removal_is_pruned_and_the_commit_lands(self):
        repo, base = repo_with_base()
        repo.get_git_tree.return_value = listing("kept.txt")
        repo.create_git_tree.side_effect = [bad_object_state(), Mock()]

        sha = commit_tree_overlay(
            repo,
            "main",
            [create("new.txt"), removal("gone.txt"), removal("kept.txt")],
            "Update 1 file reference(s)",
        )

        assert sha == "newsha"
        first, second = repo.create_git_tree.call_args_list
        assert first.kwargs["base_tree"] is base.tree
        pruned = {e._identity["path"] for e in second.args[0]}
        assert pruned == {"new.txt", "kept.txt"}
        repo.get_git_commit.assert_called_once_with("headsha")

    def test_an_unprunable_refusal_reraises(self):
        repo, _ = repo_with_base()
        repo.get_git_tree.return_value = listing("gone.txt", "other.txt")
        repo.create_git_tree.side_effect = bad_object_state()

        with pytest.raises(GithubException):
            commit_tree_overlay(repo, "main", [removal("gone.txt")], "msg")

        assert repo.create_git_tree.call_count == 1
        repo.create_git_commit.assert_not_called()

    def test_a_refusal_without_removals_reraises(self):
        repo, _ = repo_with_base()
        repo.create_git_tree.side_effect = bad_object_state()

        with pytest.raises(GithubException):
            commit_tree_overlay(repo, "main", [create("new.txt")], "msg")

        repo.get_git_tree.assert_not_called()

    def test_another_422_is_not_touched(self):
        repo, _ = repo_with_base()
        repo.create_git_tree.side_effect = GithubException(
            422, {"message": "Sorry, your request timed out."}
        )

        with pytest.raises(GithubException):
            commit_tree_overlay(repo, "main", [removal("gone.txt")], "msg")

        repo.get_git_tree.assert_not_called()
        assert repo.create_git_tree.call_count == 1

    def test_a_truncated_base_listing_is_walked_directory_by_directory(self):
        repo, _ = repo_with_base()
        root_tree = Mock()
        root_tree.truncated = True
        root_tree.tree = [Mock(path="dir", type="tree", sha="subtree")]
        subtree = Mock()
        subtree.truncated = False
        subtree.tree = [Mock(path="kept.txt", type="blob", sha="s1")]
        repo.get_git_tree.side_effect = lambda sha, recursive=False: (
            root_tree if recursive else subtree
        )
        repo.create_git_tree.side_effect = [bad_object_state(), Mock()]

        sha = commit_tree_overlay(
            repo, "main", [create("new.txt"), removal("gone.txt")], "msg"
        )

        assert sha == "newsha"
        second = repo.create_git_tree.call_args_list[1]
        assert {e._identity["path"] for e in second.args[0]} == {"new.txt"}

    def test_a_walk_that_hits_a_truncated_directory_reraises(self):
        repo, _ = repo_with_base()
        root_tree = Mock()
        root_tree.truncated = True
        root_tree.tree = [Mock(path="dir", type="tree", sha="subtree")]
        subtree = Mock()
        subtree.truncated = True
        repo.get_git_tree.side_effect = lambda sha, recursive=False: (
            root_tree if recursive else subtree
        )
        repo.create_git_tree.side_effect = bad_object_state()

        with pytest.raises(GithubException):
            commit_tree_overlay(repo, "main", [removal("gone.txt")], "msg")

        assert repo.create_git_tree.call_count == 1
        repo.create_git_commit.assert_not_called()

        assert repo.create_git_tree.call_count == 1
