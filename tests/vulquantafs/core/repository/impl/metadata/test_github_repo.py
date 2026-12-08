import asyncio
import threading
import base64
import datetime
import json
import time
from typing import List
from unittest.mock import Mock, patch

import pytest
from github import Github, GithubException
from github.ContentFile import ContentFile
from github.GitTreeElement import GitTreeElement
from github.Repository import Repository

from vulquantafs.config import GithubRepoConfig
from vulquantafs.core.model import FileStat, TGFSDirectory, TGFSFileRef, TGFSMetadata
from vulquantafs.core.repository.impl.metadata.breaker import FailFastRepository
from vulquantafs.core.repository.impl.metadata.gitlab_throttle import (
    GitlabRateLimited,
)
from vulquantafs.core.repository.impl.metadata.github_repo import (
    GithubRepoMetadataRepository,
)
from vulquantafs.core.repository.impl.metadata.github_repo.dir_timestamps import (
    CACHE_VERSION,
    DirTimestampStore,
)
from vulquantafs.core.repository.impl.metadata.github_repo.gh_directory import (
    GithubConfig,
    GithubDirectory,
)
from vulquantafs.crypto.path_names import encrypt_path_name
from vulquantafs.errors import (
    FileOrDirectoryDoesNotExist,
    MetadataNotInitialized,
    TechnicalError,
)


def mock_tree(repo, paths, truncated=False):
    """Make ``get_git_tree`` answer with ``paths``; a trailing ``/`` is a subtree.

    The load reads the whole repo in one recursive tree call, so this is what
    the structure tests below have to stand in for.
    """
    entries = []
    for path in paths:
        entry = Mock(spec=GitTreeElement)
        entry.path = path.rstrip("/")
        entry.type = "tree" if path.endswith("/") else "blob"
        entries.append(entry)

    tree = Mock()
    tree.tree = entries
    tree.truncated = truncated
    repo.get_git_tree.return_value = tree
    return tree


@pytest.fixture(autouse=True)
def stub_timestamp_store():
    """Keep the date cache out of the structure tests.

    A real store would start background workers against the mocked repo and
    write a cache file into the caller's home directory. Its own behaviour is
    covered in ``test_dir_timestamps.py``.
    """
    with patch(
        "vulquantafs.core.repository.impl.metadata.github_repo.DirTimestampStore"
    ) as store_cls:
        store = Mock(spec=DirTimestampStore)
        store.get.return_value = None  # every lookup misses
        store_cls.return_value = store
        yield store


# Global fixtures for all test classes
@pytest.fixture
def mock_github_config():
    """Create a mock GitHub configuration"""
    return GithubRepoConfig(
        access_token="test_token", repo="owner/test-repo", commit="main"
    )


@pytest.fixture
def mock_github():
    """Mock Github client"""
    github = Mock(spec=Github)
    return github


@pytest.fixture
def mock_repo():
    """Mock GitHub repository"""
    repo = Mock(spec=Repository)
    repo.name = "test-repo"
    repo.full_name = "owner/test-repo"
    return repo


@pytest.fixture
def mock_ghc(mock_github, mock_repo):
    """Mock GithubConfig"""
    return GithubConfig(
        gh=mock_github, repo_name="owner/test-repo", repo=mock_repo, commit="main"
    )


@pytest.fixture
def sample_content_file():
    """Create a sample ContentFile mock"""
    content = Mock(spec=ContentFile)
    content.name = "test_file.12345"
    content.path = "test_file.12345"
    content.type = "file"
    content.sha = "abc123"
    return content


@pytest.fixture
def sample_directory_content():
    """Create a sample directory ContentFile mock"""
    content = Mock(spec=ContentFile)
    content.name = "test_dir"
    content.path = "test_dir"
    content.type = "dir"
    return content


class TestGithubRepoMetadataRepository:
    """Test the main GithubRepoMetadataRepository class"""

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    def test_init_with_config(self, mock_github_class, mock_github_config):
        """Test repository initialization with GitHub config"""
        mock_github_instance = Mock(spec=Github)
        mock_repo = Mock(spec=Repository)
        mock_github_instance.get_repo.return_value = mock_repo
        mock_github_class.return_value = mock_github_instance

        repository = GithubRepoMetadataRepository(mock_github_config)

        mock_github_class.assert_called_once()
        call = mock_github_class.call_args
        assert call.args == ("test_token",)
        assert call.kwargs["retry"].total == 1
        mock_github_instance.get_repo.assert_called_once_with(
            "owner/test-repo", lazy=True
        )
        assert repository._ghc.repo_name == "owner/test-repo"
        assert repository._ghc.commit == "main"
        assert isinstance(repository._ghc.repo, FailFastRepository)
        assert repository._ghc.repo._inner == mock_repo
        assert repository._ghc.gh == mock_github_instance

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    @pytest.mark.asyncio
    async def test_get_metadata(self, mock_github_class, mock_github_config):
        """Test getting metadata structure"""
        mock_github_instance = Mock(spec=Github)
        mock_repo = Mock(spec=Repository)
        mock_github_instance.get_repo.return_value = mock_repo
        mock_github_class.return_value = mock_github_instance

        # Mock the repo contents
        mock_tree(mock_repo, [])

        repository = GithubRepoMetadataRepository(mock_github_config)

        # Test get method
        result = await repository.get()

        # Should return TGFSMetadata with GithubDirectory
        assert isinstance(result, TGFSMetadata)
        assert isinstance(result.dir, GithubDirectory)
        assert result.dir.name == "root"
        assert result.dir.parent is None

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    @pytest.mark.asyncio
    async def test_get_metadata_dates_the_tree_by_the_branch_head(
        self, mock_github_class, mock_github_config
    ):
        """The replicated layer compares stores by this date."""
        mock_github_instance = Mock(spec=Github)
        mock_repo = Mock(spec=Repository)
        mock_github_instance.get_repo.return_value = mock_repo
        mock_github_class.return_value = mock_github_instance
        mock_tree(mock_repo, [])

        committed = datetime.datetime(2026, 6, 1, 12, 0, tzinfo=datetime.timezone.utc)
        ref = Mock()
        ref.object.sha = "commitsha"
        mock_repo.get_git_ref.return_value = ref
        commit = Mock()
        commit.committer.date = committed
        mock_repo.get_git_commit.return_value = commit

        repository = GithubRepoMetadataRepository(mock_github_config)
        result = await repository.get()

        assert result.revision == committed.timestamp()

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    @pytest.mark.asyncio
    async def test_get_metadata_survives_an_undatable_branch(
        self, mock_github_class, mock_github_config
    ):
        """A branch without a head (a fresh repository) dates as unknown."""
        mock_github_instance = Mock(spec=Github)
        mock_repo = Mock(spec=Repository)
        mock_github_instance.get_repo.return_value = mock_repo
        mock_github_class.return_value = mock_github_instance
        mock_tree(mock_repo, [])
        mock_repo.get_git_ref.side_effect = GithubException(
            404, {"message": "Not Found"}, None
        )

        repository = GithubRepoMetadataRepository(mock_github_config)
        result = await repository.get()

        assert result.revision is None

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    def test_build_directory_structure_restores_root_timestamps(
        self, mock_github_class, mock_github_config
    ):
        """Root directory dates come from the backing repo's own metadata."""
        mock_github_instance = Mock(spec=Github)
        mock_repo = Mock(spec=Repository)
        mock_github_instance.get_repo.return_value = mock_repo
        mock_github_class.return_value = mock_github_instance

        created = datetime.datetime(2025, 1, 2, 9, 0, tzinfo=datetime.timezone.utc)
        pushed = datetime.datetime(2026, 6, 1, 18, 0, tzinfo=datetime.timezone.utc)
        mock_repo.created_at = created
        mock_repo.pushed_at = pushed
        mock_tree(mock_repo, [])

        repository = GithubRepoMetadataRepository(mock_github_config)
        root_dir = repository._build_directory_structure()

        assert root_dir.created_at == created
        assert root_dir.modified_at == pushed

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    def test_build_directory_structure_with_files_and_dirs(
        self, mock_github_class, mock_github_config
    ):
        """Test building directory structure with files and directories"""
        mock_github_instance = Mock(spec=Github)
        mock_repo = Mock(spec=Repository)
        mock_github_instance.get_repo.return_value = mock_repo
        mock_github_class.return_value = mock_github_instance

        # root -> [document.123, subdir] -> [image.456]
        mock_tree(mock_repo, ["document.123", "subdir/", "subdir/image.456"])

        repository = GithubRepoMetadataRepository(mock_github_config)
        root_dir = repository._build_directory_structure()

        # Verify structure
        assert root_dir.name == "root"
        assert len(root_dir.files) == 1
        assert len(root_dir.children) == 1

        # Check root file
        assert root_dir.files[0].name == "document"
        assert root_dir.files[0].message_id == 123

        # Check subdirectory
        sub_dir = root_dir.children[0]
        assert sub_dir.name == "subdir"
        assert len(sub_dir.files) == 1
        assert sub_dir.files[0].name == "image"
        assert sub_dir.files[0].message_id == 456

        # The whole repo came from one recursive tree call, not one call per
        # directory -- that is the point of the change.
        mock_repo.get_git_tree.assert_called_once_with("main", recursive=True)
        mock_repo.get_contents.assert_not_called()

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    def test_tree_walk_creates_missing_parent_directories(
        self, mock_github_class, mock_github_config
    ):
        """A blob can arrive before the subtrees above it exist."""
        mock_github_instance = Mock(spec=Github)
        mock_repo = Mock(spec=Repository)
        mock_github_instance.get_repo.return_value = mock_repo
        mock_github_class.return_value = mock_github_instance

        # Only the blob is listed: both directories have to be inferred from
        # its path, and in this order.
        mock_tree(mock_repo, ["Serien/Heat/episode.9"])

        repository = GithubRepoMetadataRepository(mock_github_config)
        root_dir = repository._build_directory_structure()

        assert [c.name for c in root_dir.children] == ["Serien"]
        serien = root_dir.children[0]
        assert [c.name for c in serien.children] == ["Heat"]
        heat = serien.children[0]
        assert [(f.name, f.message_id) for f in heat.files] == [("episode", 9)]

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    def test_tree_entries_are_not_duplicated(
        self, mock_github_class, mock_github_config
    ):
        """A subtree listed after its children is still created only once."""
        mock_github_instance = Mock(spec=Github)
        mock_repo = Mock(spec=Repository)
        mock_github_instance.get_repo.return_value = mock_repo
        mock_github_class.return_value = mock_github_instance

        mock_tree(mock_repo, ["Serien/Heat/episode.9", "Serien/", "Serien/Heat/"])

        repository = GithubRepoMetadataRepository(mock_github_config)
        root_dir = repository._build_directory_structure()

        assert len(root_dir.children) == 1
        assert len(root_dir.children[0].children) == 1

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    def test_directory_timestamps_come_from_the_cache(
        self, mock_github_class, mock_github_config, tmp_path
    ):
        """A warm cache dates every directory without touching git history."""
        mock_github_instance = Mock(spec=Github)
        mock_repo = Mock(spec=Repository)
        mock_repo.full_name = "owner/test-repo"
        mock_github_instance.get_repo.return_value = mock_repo
        mock_github_class.return_value = mock_github_instance

        # A file inside the folder: adding it used to stamp the folder with
        # the boot time and so hide the cached date.
        mock_tree(mock_repo, ["Serien/", "Serien/.gitkeep", "Serien/show.123"])

        created = datetime.datetime(2024, 3, 1, 12, 0, tzinfo=datetime.timezone.utc)
        modified = datetime.datetime(2025, 7, 4, 8, 30, tzinfo=datetime.timezone.utc)
        cache = tmp_path / "dir-timestamps.json"
        cache.write_text(
            json.dumps(
                {
                    "version": CACHE_VERSION,
                    "repo": "owner/test-repo",
                    "branch": "main",
                    "head": "cafe1234",
                    "paths": {
                        "Serien": {
                            "created": created.isoformat(),
                            "modified": modified.isoformat(),
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        # The head has not moved, so the cache is taken as-is.
        mock_repo.get_branch.return_value.commit.sha = "cafe1234"

        repository = GithubRepoMetadataRepository(mock_github_config)
        store = DirTimestampStore(repo=mock_repo, branch="main", path=str(cache))
        repository._timestamps = store
        repository._ghc.timestamps = store
        store.load()

        root_dir = repository._build_directory_structure()

        sub_dir = root_dir.children[0]
        assert [f.name for f in sub_dir.files] == ["show"]
        assert sub_dir.created_at == created
        assert sub_dir.modified_at == modified
        # No git history was read and no diff was needed to get there.
        mock_repo.get_commits.assert_not_called()
        mock_repo.compare.assert_not_called()

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    def test_the_directory_walk_keeps_the_cached_dates_too(
        self, mock_github_class, mock_github_config, tmp_path
    ):
        """The fallback walk adds files the same way and must not date folders."""
        mock_github_instance = Mock(spec=Github)
        mock_repo = Mock(spec=Repository)
        mock_repo.full_name = "owner/test-repo"
        mock_github_instance.get_repo.return_value = mock_repo
        mock_github_class.return_value = mock_github_instance

        mock_tree(mock_repo, ["Serien/"], truncated=True)
        folder = Mock(spec=ContentFile)
        folder.name, folder.type, folder.path = "Serien", "dir", "Serien"
        show = Mock(spec=ContentFile)
        show.name, show.type, show.path = "show.123", "file", "Serien/show.123"
        mock_repo.get_contents.side_effect = [[folder], [show]]

        modified = datetime.datetime(2025, 7, 4, 8, 30, tzinfo=datetime.timezone.utc)
        cache = tmp_path / "dir-timestamps.json"
        cache.write_text(
            json.dumps(
                {
                    "version": CACHE_VERSION,
                    "repo": "owner/test-repo",
                    "branch": "main",
                    "head": "cafe1234",
                    "paths": {
                        "Serien": {
                            "created": modified.isoformat(),
                            "modified": modified.isoformat(),
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        mock_repo.get_branch.return_value.commit.sha = "cafe1234"

        repository = GithubRepoMetadataRepository(mock_github_config)
        store = DirTimestampStore(repo=mock_repo, branch="main", path=str(cache))
        repository._timestamps = store
        repository._ghc.timestamps = store
        store.load()

        root_dir = repository._build_directory_structure()

        sub_dir = root_dir.children[0]
        assert [f.name for f in sub_dir.files] == ["show"]
        assert sub_dir.modified_at == modified

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    def test_reads_encrypted_and_legacy_names(
        self, mock_github_class, mock_github_config
    ):
        """Encrypted dir/file names are decrypted; plaintext ones pass through."""
        from vulquantafs.crypto.path_names import (
            derive_path_name_key,
            encrypt_path_name,
        )

        key = derive_path_name_key(b"\x42" * 32)

        mock_github_instance = Mock(spec=Github)
        mock_repo = Mock(spec=Repository)
        mock_github_instance.get_repo.return_value = mock_repo
        mock_github_class.return_value = mock_github_instance

        enc_dir = encrypt_path_name(key, "Filme")
        enc_file = encrypt_path_name(key, "movie.mp4")

        mock_tree(
            mock_repo,
            [
                f"{enc_dir}/",
                "legacy.7",
                f"{enc_dir}/{enc_file}.39",
            ],
        )

        repository = GithubRepoMetadataRepository(mock_github_config, name_key=key)
        root = repository._build_directory_structure()

        # Legacy plaintext file at root passes through unchanged.
        assert {f.name for f in root.files} == {"legacy"}
        # Encrypted directory name is decrypted in the model.
        assert len(root.children) == 1
        filme = root.children[0]
        assert filme.name == "Filme"
        # Encrypted file name inside it is decrypted too.
        assert {f.name for f in filme.files} == {"movie.mp4"}

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    def test_build_directory_structure_with_gitkeep_ignored(
        self, mock_github_class, mock_github_config
    ):
        """Test that .gitkeep files are ignored during structure building"""
        mock_github_instance = Mock(spec=Github)
        mock_repo = Mock(spec=Repository)
        mock_github_instance.get_repo.return_value = mock_repo
        mock_github_class.return_value = mock_github_instance

        mock_tree(
            mock_repo,
            [".gitkeep", "test.789", "subdir/", "subdir/.gitkeep"],
        )

        repository = GithubRepoMetadataRepository(mock_github_config)
        root_dir = repository._build_directory_structure()

        # Should only have the regular file, .gitkeep should be ignored
        assert len(root_dir.files) == 1
        assert root_dir.files[0].name == "test"
        assert root_dir.files[0].message_id == 789
        # The placeholder inside the subdirectory is dropped as well.
        assert len(root_dir.children) == 1
        assert root_dir.children[0].files == []

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    @patch("vulquantafs.core.repository.impl.metadata.github_repo.logger")
    def test_build_directory_structure_handles_invalid_filename(
        self, mock_logger, mock_github_class, mock_github_config
    ):
        """Test handling of invalid filename formats"""
        mock_github_instance = Mock(spec=Github)
        mock_repo = Mock(spec=Repository)
        mock_github_instance.get_repo.return_value = mock_repo
        mock_github_class.return_value = mock_github_instance

        mock_tree(mock_repo, ["invalid_filename_no_message_id"])

        repository = GithubRepoMetadataRepository(mock_github_config)
        root_dir = repository._build_directory_structure()

        # Should have no files due to invalid format
        assert len(root_dir.files) == 0

        # Should log a warning
        mock_logger.warning.assert_called_once()
        warning_call = mock_logger.warning.call_args[0][0]
        assert "Invalid name format" in warning_call
        assert "invalid_filename_no_message_id" in warning_call

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    @patch("vulquantafs.core.repository.impl.metadata.github_repo.logger")
    def test_build_directory_structure_handles_repo_errors(
        self, mock_logger, mock_github_class, mock_github_config
    ):
        """A repo that cannot be read is a failure, not an empty tree:
        the caller (the replicated metadata layer) fails over to another
        store instead of silently serving nothing."""
        mock_github_instance = Mock(spec=Github)
        mock_repo = Mock(spec=Repository)
        mock_github_instance.get_repo.return_value = mock_repo
        mock_github_class.return_value = mock_github_instance

        # Both the tree call and the walk it falls back to are refused
        mock_repo.get_git_tree.side_effect = Exception("API rate limit exceeded")
        mock_repo.get_contents.side_effect = Exception("API rate limit exceeded")

        repository = GithubRepoMetadataRepository(mock_github_config)
        with pytest.raises(TechnicalError, match="API rate limit exceeded"):
            repository._build_directory_structure()

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    @patch("vulquantafs.core.repository.impl.metadata.github_repo.logger")
    def test_build_directory_structure_tolerates_an_empty_repo(
        self, mock_logger, mock_github_class, mock_github_config
    ):
        """A fresh repository (no commits, no branch) starts empty."""
        from github.GithubException import GithubException

        mock_github_instance = Mock(spec=Github)
        mock_repo = Mock(spec=Repository)
        mock_github_instance.get_repo.return_value = mock_repo
        mock_github_class.return_value = mock_github_instance

        mock_repo.get_git_tree.side_effect = GithubException(404, "no tree", None)
        mock_repo.get_contents.side_effect = GithubException(
            404, "repository is empty", None
        )

        repository = GithubRepoMetadataRepository(mock_github_config)
        root_dir = repository._build_directory_structure()

        assert root_dir.name == "root"
        assert len(root_dir.files) == 0
        assert len(root_dir.children) == 0

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    def test_unreadable_tree_falls_back_to_the_directory_walk(
        self, mock_github_class, mock_github_config
    ):
        """A failing tree call must not cost the filesystem its contents."""
        mock_github_instance = Mock(spec=Github)
        mock_repo = Mock(spec=Repository)
        mock_github_instance.get_repo.return_value = mock_repo
        mock_github_class.return_value = mock_github_instance

        mock_repo.get_git_tree.side_effect = Exception("server error")

        subdir = Mock(spec=ContentFile)
        subdir.name, subdir.type, subdir.path = "Serien", "dir", "Serien"
        inner = Mock(spec=ContentFile)
        inner.name, inner.type, inner.path = "ep.5", "file", "Serien/ep.5"
        mock_repo.get_contents.side_effect = [[subdir], [inner]]

        repository = GithubRepoMetadataRepository(mock_github_config)
        root_dir = repository._build_directory_structure()

        assert [c.name for c in root_dir.children] == ["Serien"]
        assert [f.name for f in root_dir.children[0].files] == ["ep"]

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    def test_truncated_tree_falls_back_to_the_directory_walk(
        self, mock_github_class, mock_github_config
    ):
        """A truncated tree would hide whole folders, so it is refused."""
        mock_github_instance = Mock(spec=Github)
        mock_repo = Mock(spec=Repository)
        mock_github_instance.get_repo.return_value = mock_repo
        mock_github_class.return_value = mock_github_instance

        # The tree lists one directory but is incomplete; the walk sees two.
        mock_tree(mock_repo, ["Serien/"], truncated=True)

        first = Mock(spec=ContentFile)
        first.name, first.type, first.path = "Serien", "dir", "Serien"
        second = Mock(spec=ContentFile)
        second.name, second.type, second.path = "Filme", "dir", "Filme"
        mock_repo.get_contents.side_effect = [[first, second], [], []]

        repository = GithubRepoMetadataRepository(mock_github_config)
        root_dir = repository._build_directory_structure()

        assert [c.name for c in root_dir.children] == ["Serien", "Filme"]

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    @patch("vulquantafs.core.repository.impl.metadata.github_repo.logger")
    def test_build_directory_structure_handles_subdirectory_errors(
        self, mock_logger, mock_github_class, mock_github_config
    ):
        """Test handling of subdirectory access errors"""
        mock_github_instance = Mock(spec=Github)
        mock_repo = Mock(spec=Repository)
        mock_github_instance.get_repo.return_value = mock_repo
        mock_github_class.return_value = mock_github_instance

        subdir = Mock(spec=ContentFile)
        subdir.name = "protected_dir"
        subdir.type = "dir"
        subdir.path = "protected_dir"

        # No usable tree, so the walk runs: root succeeds, the subdir fails
        mock_repo.get_git_tree.side_effect = Exception("server error")
        mock_repo.get_contents.side_effect = [
            [subdir],  # root contents
            Exception("Access denied"),  # subdirectory contents
        ]

        repository = GithubRepoMetadataRepository(mock_github_config)
        root_dir = repository._build_directory_structure()

        # Should have the directory but it will be empty
        assert len(root_dir.children) == 1
        assert root_dir.children[0].name == "protected_dir"
        assert len(root_dir.children[0].files) == 0

        # Should log warning
        warnings = [call[0][0] for call in mock_logger.warning.call_args_list]
        assert any("Failed to construct directory protected_dir" in w for w in warnings)

    @pytest.mark.asyncio
    async def test_push_method(self, mock_github_config):
        """Test push method (currently no-op)"""
        with patch("vulquantafs.core.repository.impl.metadata.github_repo.Github"):
            repository = GithubRepoMetadataRepository(mock_github_config)
            # Should not raise any exception
            await repository.push()


class TestGithubDirectory:
    """Test the GithubDirectory class functionality"""

    async def test_failed_rmdir_leaves_the_directory_attached(self, mock_ghc):
        root = GithubDirectory(mock_ghc, "root", None)
        child = root.create_dir_skip_github_ops("child")
        mock_ghc.pending_drops.add("child/file.1")
        mock_ghc.repo.get_git_ref.side_effect = GithubException(
            429, {"message": "limited"}
        )

        with pytest.raises(GithubException):
            await child.delete_empty_async()

        assert child.is_attached()
        assert mock_ghc.pending_drops == {"child/file.1"}
        assert mock_ghc.removing_directory is None

    async def test_successful_rmdir_tears_down_only_its_queued_drops(self, mock_ghc):
        root = GithubDirectory(mock_ghc, "root", None)
        child = root.create_dir_skip_github_ops("child")
        mock_ghc.delete_subtree = Mock()
        mock_ghc.pending_drops.update({"child/file.1", "child-2/other.2"})

        await child.delete_empty_async()

        assert not child.is_attached()
        mock_ghc.delete_subtree.assert_called_once_with("child", False)
        assert mock_ghc.pending_drops == {"child-2/other.2"}
        with pytest.raises(FileOrDirectoryDoesNotExist):
            child.attach_file_ref("late", 2)

    def test_join_path_method(self):
        """Test path joining utility method"""
        # Test normal case
        result = GithubDirectory.join_path("folder1", "folder2", "file.txt")
        assert result == "folder1/folder2/file.txt"

        # Test with leading/trailing slashes
        result = GithubDirectory.join_path("/folder1/", "/folder2/", "/file.txt/")
        assert result == "folder1/folder2/file.txt"

        # Test with empty parts
        result = GithubDirectory.join_path("folder1", "", "folder2", "file.txt")
        assert result == "folder1/folder2/file.txt"

        # Test single path
        result = GithubDirectory.join_path("single")
        assert result == "single"

        # Test empty
        result = GithubDirectory.join_path()
        assert result == ""

    def test_github_path_property(self, mock_ghc):
        """Test GitHub path property calculation"""
        # Root directory
        root_dir = GithubDirectory(mock_ghc, "root", None)
        assert root_dir._github_path == ""

        # First level subdirectory
        sub_dir = GithubDirectory(mock_ghc, "subfolder", root_dir)
        assert sub_dir._github_path == "subfolder"

        # Nested subdirectory
        nested_dir = GithubDirectory(mock_ghc, "nested", sub_dir)
        assert nested_dir._github_path == "subfolder/nested"

    def test_init_with_defaults(self, mock_ghc):
        """Test GithubDirectory initialization with default values"""
        directory = GithubDirectory(mock_ghc, "test", None)

        assert directory.name == "test"
        assert directory.parent is None
        assert directory.children == []
        assert directory.files == []
        assert directory._ghc == mock_ghc

    def test_init_with_explicit_values(self, mock_ghc):
        """Test GithubDirectory initialization with explicit values"""
        children: List[TGFSDirectory] = [Mock()]
        files: List[TGFSFileRef] = [Mock()]
        parent = Mock()

        directory = GithubDirectory(mock_ghc, "test", parent, children, files)

        assert directory.name == "test"
        assert directory.parent == parent
        assert directory.children == children
        assert directory.files == files

    def test_create_dir_skip_github_ops(self, mock_ghc):
        """Test creating directory without GitHub operations"""
        parent_dir = GithubDirectory(mock_ghc, "parent", None)

        child_dir = parent_dir.create_dir_skip_github_ops("child")

        assert isinstance(child_dir, GithubDirectory)
        assert child_dir.name == "child"
        assert child_dir.parent == parent_dir
        assert child_dir in parent_dir.children
        assert child_dir._ghc == mock_ghc

    def test_create_dir_with_github_ops_success(self, mock_ghc):
        """Test creating directory with successful GitHub operations"""
        mock_ghc.repo.create_file.return_value = Mock()

        parent_dir = GithubDirectory(mock_ghc, "parent", None)
        child_dir = parent_dir.create_dir("child")

        # Verify GitHub API call - parent dir has None parent so path is just "child/.gitkeep"
        mock_ghc.repo.create_file.assert_called_once_with(
            path="child/.gitkeep",
            message="Create directory child",
            content="",
            branch="main",
        )

        # Verify directory structure
        assert isinstance(child_dir, GithubDirectory)
        assert child_dir.name == "child"
        assert child_dir.parent == parent_dir
        assert child_dir in parent_dir.children

    def test_create_dir_encrypts_path_when_keyed(self, mock_ghc):
        """With a name key, the on-repo directory segment is encrypted."""
        from vulquantafs.crypto.path_names import (
            decrypt_path_name,
            derive_path_name_key,
            is_encrypted_path_name,
        )

        key = derive_path_name_key(b"\x42" * 32)
        mock_ghc.name_key = key
        mock_ghc.repo.create_file.return_value = Mock()

        parent_dir = GithubDirectory(mock_ghc, "root", None)
        parent_dir.create_dir("Filme")

        path = mock_ghc.repo.create_file.call_args.kwargs["path"]
        assert path.endswith("/.gitkeep")
        segment = path[: -len("/.gitkeep")]
        assert is_encrypted_path_name(segment)
        assert decrypt_path_name(key, segment) == "Filme"

    def test_create_file_ref_encrypts_name_when_keyed(self, mock_ghc):
        """With a name key, the on-repo file segment is <enc(name)>.<id>."""
        from vulquantafs.crypto.path_names import (
            decrypt_path_name,
            derive_path_name_key,
            is_encrypted_path_name,
        )

        key = derive_path_name_key(b"\x42" * 32)
        mock_ghc.name_key = key
        mock_ghc.repo.create_file.return_value = Mock()

        directory = GithubDirectory(mock_ghc, "root", None, stored_encrypted=True)
        directory.create_file_ref("movie.mp4", 39)

        path = mock_ghc.repo.create_file.call_args.kwargs["path"]
        enc_name, message_id = path.rsplit(".", 1)
        assert message_id == "39"
        assert is_encrypted_path_name(enc_name)
        assert decrypt_path_name(key, enc_name) == "movie.mp4"

    def test_commit_messages_carry_no_plaintext_names_when_keyed(self, mock_ghc):
        """Commit messages are as public as the paths: with a name key they
        name the encrypted segment, never the plaintext."""
        from vulquantafs.crypto.path_names import (
            derive_path_name_key,
            encrypt_path_name,
        )

        key = derive_path_name_key(b"\x42" * 32)
        mock_ghc.name_key = key
        mock_ghc.repo.create_file.return_value = Mock()
        mock_content = Mock()
        mock_content.sha = "abc123"
        mock_ghc.repo.get_contents.return_value = mock_content

        root = GithubDirectory(mock_ghc, "root", None, stored_encrypted=True)
        root.create_dir("Filme")
        file_ref = root.create_file_ref("movie.mp4", 39)
        root.delete_file_ref(file_ref)

        messages = [
            c.kwargs["message"] for c in mock_ghc.repo.create_file.call_args_list
        ] + [mock_ghc.repo.delete_file.call_args.kwargs["message"]]
        assert messages == [
            f"Create directory {encrypt_path_name(key, 'Filme')}",
            f"Create file reference for {encrypt_path_name(key, 'movie.mp4')}",
            f"Delete file reference for {encrypt_path_name(key, 'movie.mp4')}",
        ]
        assert not any("Filme" in m or "movie" in m for m in messages)

    def test_create_dir_with_github_ops_failure(self, mock_ghc):
        """Test creating directory with GitHub operation failure"""
        mock_ghc.repo.create_file.side_effect = Exception("GitHub API error")

        parent_dir = GithubDirectory(mock_ghc, "parent", None)

        with pytest.raises(Exception, match="GitHub API error"):
            parent_dir.create_dir("child")

        # Verify no directory was added to parent
        assert len(parent_dir.children) == 0

    def test_create_file_ref_success(self, mock_ghc):
        """Test creating file reference with successful GitHub operations"""
        mock_ghc.repo.create_file.return_value = Mock()

        directory = GithubDirectory(mock_ghc, "testdir", None)
        file_ref = directory.create_file_ref("testfile", 12345)

        # Verify GitHub API call - directory has None parent so path is just the filename
        mock_ghc.repo.create_file.assert_called_once_with(
            path="testfile.12345",
            message="Create file reference for testfile",
            content="",
            branch="main",
        )

        # Verify file reference
        assert isinstance(file_ref, TGFSFileRef)
        assert file_ref.name == "testfile"
        assert file_ref.message_id == 12345
        assert file_ref in directory.files

    def test_create_file_ref_failure(self, mock_ghc):
        """Test creating file reference with GitHub operation failure"""
        mock_ghc.repo.create_file.side_effect = Exception("GitHub API error")

        directory = GithubDirectory(mock_ghc, "testdir", None)

        with pytest.raises(Exception, match="GitHub API error"):
            directory.create_file_ref("testfile", 12345)

        # Verify no file was added
        assert len(directory.files) == 0

    def test_delete_file_ref_success(self, mock_ghc):
        """Test deleting file reference with successful GitHub operations"""
        mock_content = Mock()
        mock_content.sha = "abc123"
        mock_ghc.repo.get_contents.return_value = mock_content
        mock_ghc.repo.delete_file.return_value = Mock()

        directory = GithubDirectory(mock_ghc, "testdir", None)

        # Create file ref using parent class method (which creates it properly)
        from vulquantafs.core.model import TGFSFileRef

        file_ref = TGFSFileRef(message_id=12345, name="testfile", location=directory)
        directory.files.append(file_ref)

        directory.delete_file_ref(file_ref)

        # Verify GitHub API calls - directory has None parent so paths are just the filenames
        mock_ghc.repo.get_contents.assert_called_once_with("testfile.12345", ref="main")
        mock_ghc.repo.delete_file.assert_called_once_with(
            path="testfile.12345",
            message="Delete file reference for testfile",
            sha="abc123",
            branch="main",
        )

        # Verify file was removed
        assert file_ref not in directory.files

    def test_delete_file_ref_with_list_content(self, mock_ghc):
        """Test deleting file reference when get_contents returns a list"""
        mock_content = Mock()
        mock_content.sha = "abc123"
        mock_ghc.repo.get_contents.return_value = [
            mock_content
        ]  # List instead of single item
        mock_ghc.repo.delete_file.return_value = Mock()

        directory = GithubDirectory(mock_ghc, "testdir", None)
        file_ref = TGFSFileRef(message_id=12345, name="testfile", location=directory)
        directory.files.append(file_ref)

        directory.delete_file_ref(file_ref)

        # Should use first item from the list - directory has None parent
        mock_ghc.repo.delete_file.assert_called_once_with(
            path="testfile.12345",
            message="Delete file reference for testfile",
            sha="abc123",
            branch="main",
        )

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.gh_directory.logger")
    def test_delete_file_ref_failure(self, mock_logger, mock_ghc):
        """Test deleting file reference with GitHub operation failure"""
        mock_ghc.repo.get_contents.side_effect = Exception("File not found")

        directory = GithubDirectory(mock_ghc, "testdir", None)
        file_ref = TGFSFileRef(message_id=12345, name="testfile", location=directory)
        directory.files.append(file_ref)

        directory.delete_file_ref(file_ref)

        # Should log error but continue
        mock_logger.error.assert_called_once()
        error_call = mock_logger.error.call_args[0][0]
        assert "Failed to delete file reference testfile" in error_call

        # File should still be removed from local structure
        assert file_ref not in directory.files

    def test_delete_directory(self, mock_ghc):
        """Deleting a directory overlays a delta that drops its subtree:
        only the removed paths are named, unrelated blobs survive via the
        base tree."""

        def blob(path):
            e = Mock()
            e.path, e.type, e.sha, e.mode = path, "blob", path + "-sha", "100644"
            return e

        subtree = Mock()
        subtree.path, subtree.type = "testdir/sub", "tree"

        entries = [
            blob("testdir/.gitkeep"),
            blob("testdir/sub/.gitkeep"),  # nested -> must also be removed
            subtree,  # a tree entry -> ignored
            blob("other/.gitkeep"),  # unrelated -> must be kept
        ]

        ref = Mock()
        ref.object.sha = "commitsha"
        base_commit = Mock()
        base_commit.tree.sha = "basetreesha"
        tree = Mock()
        tree.tree = entries
        new_commit = Mock()
        new_commit.sha = "newcommitsha"

        mock_ghc.repo.get_git_ref.return_value = ref
        mock_ghc.repo.get_git_commit.return_value = base_commit
        mock_ghc.repo.get_git_tree.return_value = tree
        mock_ghc.repo.create_git_tree.return_value = Mock()
        mock_ghc.repo.create_git_commit.return_value = new_commit

        parent = Mock()
        parent.children = []
        directory = GithubDirectory(mock_ghc, "testdir", parent)
        parent.children.append(directory)

        directory.delete()

        # The delta names the two removed blobs (the nested one included);
        # the unrelated blob is not named and survives via the base tree.
        elements = mock_ghc.repo.create_git_tree.call_args[0][0]
        assert [e._identity["path"] for e in elements] == [
            "testdir/.gitkeep",
            "testdir/sub/.gitkeep",
        ]
        assert all(
            "sha" in e._identity
            and e._identity["sha"] is None
            and "content" not in e._identity
            for e in elements
        )
        mock_ghc.repo.get_git_tree.assert_called_once_with(
            "basetreesha", recursive=True
        )
        ref.edit.assert_called_once_with("newcommitsha")
        assert directory not in parent.children

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.gh_directory.logger")
    def test_delete_directory_handles_errors(self, mock_logger, mock_ghc):
        """Test deleting directory with error handling"""
        mock_ghc.repo.get_git_ref.side_effect = Exception("Access denied")

        parent = Mock()
        parent.children = []

        directory = GithubDirectory(mock_ghc, "testdir", parent)
        parent.children.append(directory)

        directory.delete()

        # Should log error
        mock_logger.error.assert_called_once()
        error_call = mock_logger.error.call_args[0][0]
        assert "Failed to delete directory testdir" in error_call

        # Directory should still be removed from parent
        assert directory not in parent.children

    def test_move_directory(self, mock_ghc):
        """Moving a directory overlays its subtree: each old path is removed
        and re-added under the new prefix with the same blob sha, and
        entries the move does not touch are not named."""

        def blob(path):
            e = Mock()
            e.path, e.type, e.sha, e.mode = path, "blob", path + "-sha", "100644"
            return e

        subtree = Mock()
        subtree.path, subtree.type = "src/moving/sub", "tree"

        entries = [
            blob("src/moving/.gitkeep"),
            blob("src/moving/sub/.gitkeep"),  # nested -> must move along
            blob("src/moving/sub/note.txt.7"),
            subtree,  # a tree entry -> ignored
            blob("other/.gitkeep"),  # unrelated -> must keep its path
        ]

        ref = Mock()
        ref.object.sha = "commitsha"
        base_commit = Mock()
        base_commit.tree.sha = "basetreesha"
        tree = Mock()
        tree.tree = entries
        new_commit = Mock()
        new_commit.sha = "newcommitsha"

        mock_ghc.repo.get_git_ref.return_value = ref
        mock_ghc.repo.get_git_commit.return_value = base_commit
        mock_ghc.repo.get_git_tree.return_value = tree
        mock_ghc.repo.create_git_tree.return_value = Mock()
        mock_ghc.repo.create_git_commit.return_value = new_commit

        root = GithubDirectory(mock_ghc, "root", None)
        src = GithubDirectory(mock_ghc, "src", root)
        dest = GithubDirectory(mock_ghc, "dest", root)
        root.children.extend([src, dest])
        moving = GithubDirectory(mock_ghc, "moving", src)
        src.children.append(moving)

        moving.move_to(dest)

        elements = mock_ghc.repo.create_git_tree.call_args[0][0]
        idents = [e._identity for e in elements]
        deleted = {i["path"] for i in idents if "sha" in i and i["sha"] is None}
        assert deleted == {
            "src/moving/.gitkeep",
            "src/moving/sub/.gitkeep",
            "src/moving/sub/note.txt.7",
        }
        moved = {
            i["path"]: i["sha"] for i in idents if "sha" in i and i["sha"] is not None
        }
        assert moved == {
            "dest/moving/.gitkeep": "src/moving/.gitkeep-sha",
            "dest/moving/sub/.gitkeep": "src/moving/sub/.gitkeep-sha",
            "dest/moving/sub/note.txt.7": "src/moving/sub/note.txt.7-sha",
        }
        assert {"other/.gitkeep"}.isdisjoint(i["path"] for i in idents)
        ref.edit.assert_called_once_with("newcommitsha")
        assert dest.children == [moving]
        assert src.children == []

    def test_move_directory_rolls_back_when_the_repo_write_fails(self, mock_ghc):
        mock_ghc.repo.get_git_ref.side_effect = Exception("Access denied")

        root = GithubDirectory(mock_ghc, "root", None)
        src = GithubDirectory(mock_ghc, "src", root)
        dest = GithubDirectory(mock_ghc, "dest", root)
        root.children.extend([src, dest])
        moving = GithubDirectory(mock_ghc, "moving", src)
        src.children.append(moving)

        with pytest.raises(Exception, match="Access denied"):
            moving.move_to(dest)

        # The repo is the metadata, so a move it did not record must not stick.
        assert moving.parent is src
        assert src.children == [moving]
        assert dest.children == []


class TestGithubConfig:
    """Test the GithubConfig dataclass"""

    def test_github_config_creation(self):
        """Test creating GithubConfig"""
        gh = Mock(spec=Github)
        repo = Mock(spec=Repository)

        config = GithubConfig(gh=gh, repo_name="owner/repo", repo=repo, commit="main")

        assert config.gh == gh
        assert config.repo_name == "owner/repo"
        assert config.repo == repo
        assert config.commit == "main"


class TestIntegrationScenarios:
    """Integration tests for complete workflows"""

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    @pytest.mark.asyncio
    async def test_complete_workflow_file_operations(
        self, mock_github_class, mock_github_config
    ):
        """Test complete workflow of creating and managing files"""
        mock_github_instance = Mock(spec=Github)
        mock_repo = Mock(spec=Repository)
        mock_github_instance.get_repo.return_value = mock_repo
        mock_github_class.return_value = mock_github_instance

        # Mock initial empty repository
        mock_tree(mock_repo, [])

        repository = GithubRepoMetadataRepository(mock_github_config)
        metadata = await repository.get()
        root_dir = metadata.dir

        # Create a subdirectory
        mock_repo.create_file.return_value = Mock()
        sub_dir = root_dir.create_dir("documents")

        # Create file references
        file_ref1 = sub_dir.create_file_ref("report", 11111)
        file_ref2 = sub_dir.create_file_ref("presentation", 22222)

        # Verify structure
        assert len(root_dir.children) == 1
        assert len(sub_dir.files) == 2
        assert file_ref1.name == "report"
        assert file_ref2.name == "presentation"

        # Delete a file
        mock_content = Mock()
        mock_content.sha = "abc123"
        mock_repo.get_contents.return_value = mock_content
        sub_dir.delete_file_ref(file_ref1)

        assert len(sub_dir.files) == 1
        assert file_ref1 not in sub_dir.files

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    def test_complex_directory_structure_building(
        self, mock_github_class, mock_github_config
    ):
        """Test building complex nested directory structures"""
        mock_github_instance = Mock(spec=Github)
        mock_repo = Mock(spec=Repository)
        mock_github_instance.get_repo.return_value = mock_repo
        mock_github_class.return_value = mock_github_instance

        # Complex structure: root/docs/2023/reports/ with files
        mock_tree(
            mock_repo,
            [
                "docs/",
                "docs/2023/",
                "docs/2023/reports/",
                "docs/2023/reports/q1_report.111",
                "docs/2023/reports/q2_report.222",
            ],
        )

        repository = GithubRepoMetadataRepository(mock_github_config)
        root_dir = repository._build_directory_structure()

        # Navigate and verify structure
        assert len(root_dir.children) == 1
        docs = root_dir.children[0]
        assert docs.name == "docs"

        assert len(docs.children) == 1
        year_2023 = docs.children[0]
        assert year_2023.name == "2023"

        assert len(year_2023.children) == 1
        reports = year_2023.children[0]
        assert reports.name == "reports"

        assert len(reports.files) == 2
        file_names = {f.name for f in reports.files}
        assert file_names == {"q1_report", "q2_report"}

        message_ids = {f.message_id for f in reports.files}
        assert message_ids == {111, 222}


class TestErrorHandling:
    """Test error handling scenarios"""

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    def test_invalid_github_token(self, mock_github_class, mock_github_config):
        """Test handling of invalid GitHub token"""
        mock_github_class.side_effect = Exception("Bad credentials")

        with pytest.raises(Exception, match="Bad credentials"):
            GithubRepoMetadataRepository(mock_github_config)

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    def test_invalid_repository(self, mock_github_class, mock_github_config):
        """Test handling of invalid repository"""
        mock_github_instance = Mock(spec=Github)
        mock_github_instance.get_repo.side_effect = Exception("Repository not found")
        mock_github_class.return_value = mock_github_instance

        with pytest.raises(Exception, match="Repository not found"):
            GithubRepoMetadataRepository(mock_github_config)

    def test_file_ref_with_non_numeric_message_id(self, mock_ghc):
        """Test error handling for non-numeric message IDs in filenames"""
        mock_tree(mock_ghc.repo, ["test.abc"])  # Non-numeric message ID

        with patch("vulquantafs.core.repository.impl.metadata.github_repo.Github"):
            repository = GithubRepoMetadataRepository(
                GithubRepoConfig(access_token="test", repo="test/repo", commit="main")
            )
            repository._ghc = mock_ghc

            with patch(
                "vulquantafs.core.repository.impl.metadata.github_repo.logger"
            ) as mock_logger:
                root_dir = repository._build_directory_structure()

                # Should have no files due to invalid format
                assert len(root_dir.files) == 0

                # Should log warning about invalid format
                mock_logger.warning.assert_called_once()


class TestEdgeCases:
    """Test edge cases and boundary conditions"""

    def test_empty_repository(self, mock_ghc):
        """Test handling of completely empty repository"""
        mock_tree(mock_ghc.repo, [])

        with patch("vulquantafs.core.repository.impl.metadata.github_repo.Github"):
            repository = GithubRepoMetadataRepository(
                GithubRepoConfig(access_token="test", repo="test/repo", commit="main")
            )
            repository._ghc = mock_ghc

            root_dir = repository._build_directory_structure()

            assert root_dir.name == "root"
            assert len(root_dir.files) == 0
            assert len(root_dir.children) == 0

    def test_directory_with_only_gitkeep(self, mock_ghc):
        """Test directory containing only .gitkeep files"""
        mock_tree(
            mock_ghc.repo,
            [".gitkeep", "subdir/", "subdir/.gitkeep"],
        )

        with patch("vulquantafs.core.repository.impl.metadata.github_repo.Github"):
            repository = GithubRepoMetadataRepository(
                GithubRepoConfig(access_token="test", repo="test/repo", commit="main")
            )
            repository._ghc = mock_ghc

            root_dir = repository._build_directory_structure()

            # Should have subdirectory but no files
            assert len(root_dir.files) == 0
            assert len(root_dir.children) == 1
            assert root_dir.children[0].name == "subdir"
            assert len(root_dir.children[0].files) == 0

    def test_single_content_item_not_in_list(self, mock_ghc):
        """Test handling when get_contents returns single item instead of list"""
        single_file = Mock(spec=ContentFile)
        single_file.name = "single.123"
        single_file.type = "file"
        single_file.path = "single.123"

        # No usable tree, so the walk runs and gets a bare item back
        mock_ghc.repo.get_git_tree.side_effect = Exception("server error")
        mock_ghc.repo.get_contents.return_value = single_file  # Single item, not list

        with patch("vulquantafs.core.repository.impl.metadata.github_repo.Github"):
            repository = GithubRepoMetadataRepository(
                GithubRepoConfig(access_token="test", repo="test/repo", commit="main")
            )
            repository._ghc = mock_ghc

            root_dir = repository._build_directory_structure()

            # Should handle single item correctly
            assert len(root_dir.files) == 1
            assert root_dir.files[0].name == "single"
            assert root_dir.files[0].message_id == 123


class TestStatsFiles:
    """``listing.stat_in_metadata`` with ``github_repo``: one
    ``.vulquantafsstats.json`` per folder, next to the file refs."""

    @pytest.fixture
    def repo(self):
        repo = Mock(spec=Repository)
        repo.created_at = None
        repo.pushed_at = None
        repo.updated_at = None
        return repo

    @pytest.fixture
    def repository(self, repo, mock_github_config):
        with patch(
            "vulquantafs.core.repository.impl.metadata.github_repo.Github"
        ) as github_class:
            github_class.return_value.get_repo.return_value = repo
            repository = GithubRepoMetadataRepository(mock_github_config)
        return repository

    def load(self, repository, repo, entries):
        tree = Mock()
        tree.truncated = False
        tree.tree = []
        for path, sha in entries:
            entry = Mock(spec=GitTreeElement)
            entry.path = path
            entry.type = "blob"
            entry.sha = sha
            tree.tree.append(entry)
        repo.get_git_tree.return_value = tree
        root = repository._build_directory_structure()
        repository.metadata = TGFSMetadata(dir=root)
        return root

    @staticmethod
    def blob(entries):
        blob = Mock()
        blob.content = base64.b64encode(json.dumps(entries).encode()).decode()
        return blob

    @staticmethod
    def stat(size):
        return FileStat(size=size, created_at=1, modified_at=2)

    def test_the_tree_load_notes_the_stats_file_and_does_not_list_it(
        self, repository, repo
    ):
        root = self.load(
            repository,
            repo,
            [
                ("a.txt.10", "s1"),
                ("sub/b.txt.11", "s2"),
                ("sub/.vulquantafsstats.json", "x"),
            ],
        )

        sub = root.children[0]
        assert [f.name for f in sub.files] == ["b.txt"]
        assert sub.stats_sha == "x"
        assert root.stats_sha is None

    def test_a_stats_file_from_before_the_rename_is_skipped_quietly(
        self, repository, repo, caplog
    ):
        with caplog.at_level("WARNING"):
            root = self.load(
                repository,
                repo,
                [("a.txt.10", "s1"), (".tgdcfsstats.json", "old")],
            )

        assert [f.name for f in root.files] == ["a.txt"]
        assert root.stats_sha is None
        assert "Invalid name format" not in caplog.text

    def test_the_replication_queue_backup_is_not_read_as_a_file_ref(
        self, repository, repo, caplog
    ):
        with caplog.at_level("WARNING"):
            root = self.load(
                repository,
                repo,
                [("a.txt.10", "s1"), ("replication-queue-backup.b64", "q")],
            )

        assert [f.name for f in root.files] == ["a.txt"]
        assert "Invalid name format" not in caplog.text

    @pytest.mark.asyncio
    async def test_stats_are_read_on_first_use_only(self, repository, repo):
        root = self.load(
            repository, repo, [("a.txt.10", "s1"), (".vulquantafsstats.json", "x")]
        )
        repo.get_git_blob.return_value = self.blob(
            {"10": {"size": 5, "createdAt": 1, "modifiedAt": 2}}
        )

        assert await repository.load_stats(root) is True
        assert await repository.load_stats(root) is True

        assert root.files[0].stat == FileStat(size=5, created_at=1, modified_at=2)
        repo.get_git_blob.assert_called_once_with("x")

    @pytest.mark.asyncio
    async def test_a_file_changed_before_the_read_keeps_no_old_stat(
        self, repository, repo
    ):
        root = self.load(
            repository, repo, [("a.txt.10", "s1"), (".vulquantafsstats.json", "x")]
        )
        repo.get_git_blob.return_value = self.blob(
            {"10": {"size": 5, "createdAt": 1, "modifiedAt": 2}}
        )
        root.files[0].stat_epoch = 1  # overwritten since the start

        await repository.load_stats(root)

        assert root.files[0].stat is None

    @pytest.mark.asyncio
    async def test_an_unreadable_stats_file_is_reported(self, repository, repo):
        root = self.load(
            repository, repo, [("a.txt.10", "s1"), (".vulquantafsstats.json", "x")]
        )
        repo.get_git_blob.side_effect = RuntimeError("rate limited")

        assert await repository.load_stats(root) is False
        assert root.stats_loaded is False

    def commit_mocks(self, repo):
        ref = Mock()
        ref.object.sha = "head"
        repo.get_git_ref.return_value = ref
        base = Mock()
        repo.get_git_commit.return_value = base
        repo.create_git_commit.return_value = Mock(sha="new")
        return ref, base

    @pytest.mark.asyncio
    async def test_folders_are_written_in_one_commit(self, repository, repo):
        root = self.load(repository, repo, [("a.txt.10", "s1"), ("sub/b.txt.11", "s2")])
        sub = root.children[0]
        root.files[0].stat = self.stat(5)
        sub.files[0].stat = self.stat(6)
        ref, base = self.commit_mocks(repo)

        await repository.save_stats([root, sub], keep=True)

        repo.create_git_tree.assert_called_once()
        (elements,) = repo.create_git_tree.call_args.args
        assert repo.create_git_tree.call_args.kwargs["base_tree"] is base.tree
        written = {e._identity["path"]: e._identity for e in elements}
        assert set(written) == {".vulquantafsstats.json", "sub/.vulquantafsstats.json"}
        assert json.loads(written["sub/.vulquantafsstats.json"]["content"]) == {
            "11": {"size": 6, "createdAt": 1, "modifiedAt": 2}
        }
        ref.edit.assert_called_once_with("new")
        assert sub.stats_sha is not None

    @pytest.mark.asyncio
    async def test_unchanged_stats_are_not_written_again(self, repository, repo):
        root = self.load(repository, repo, [("a.txt.10", "s1")])
        root.files[0].stat = self.stat(5)
        self.commit_mocks(repo)
        await repository.save_stats([root], keep=True)
        repo.create_git_commit.reset_mock()

        await repository.save_stats([root], keep=True)

        repo.create_git_commit.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_folder_without_stats_loses_its_file(self, repository, repo):
        root = self.load(
            repository, repo, [("a.txt.10", "s1"), (".vulquantafsstats.json", "x")]
        )
        repo.get_git_blob.return_value = self.blob({})
        self.commit_mocks(repo)

        await repository.save_stats([root], keep=True)

        (elements,) = repo.create_git_tree.call_args.args
        assert elements[0]._identity == {
            "path": ".vulquantafsstats.json",
            "mode": "100644",
            "type": "blob",
            "sha": None,
        }
        assert root.stats_sha is None

    @pytest.mark.asyncio
    async def test_turned_off_removes_the_file(self, repository, repo):
        root = self.load(
            repository, repo, [("a.txt.10", "s1"), (".vulquantafsstats.json", "x")]
        )
        self.commit_mocks(repo)

        await repository.save_stats([root], keep=False)

        repo.get_git_blob.assert_not_called()
        (elements,) = repo.create_git_tree.call_args.args
        assert elements[0]._identity["sha"] is None

    @pytest.mark.asyncio
    async def test_a_deleted_folder_is_skipped(self, repository, repo):
        root = self.load(repository, repo, [("sub/b.txt.11", "s2")])
        sub = root.children[0]
        sub.files[0].stat = self.stat(6)
        root.children.remove(sub)

        await repository.save_stats([sub], keep=True)

        repo.create_git_commit.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_stats_write_waiting_for_the_writer_skips_a_detached_folder(
        self, repository, repo
    ):
        root = self.load(repository, repo, [("sub/b.txt.11", "s2")])
        sub = root.children[0]
        sub.files[0].stat = self.stat(6)
        async with repository._ghc.lock:
            save = asyncio.create_task(repository.save_stats([sub], keep=True))
            await asyncio.sleep(0)
            root.children.remove(sub)
        await save

        repo.create_git_commit.assert_not_called()

    @pytest.mark.asyncio
    async def test_an_unreadable_folder_is_not_overwritten(self, repository, repo):
        root = self.load(
            repository, repo, [("a.txt.10", "s1"), (".vulquantafsstats.json", "x")]
        )
        repo.get_git_blob.side_effect = RuntimeError("rate limited")

        with pytest.raises(TechnicalError):
            await repository.save_stats([root], keep=True)

        repo.create_git_commit.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_moved_branch_is_retried(self, repository, repo):
        root = self.load(repository, repo, [("a.txt.10", "s1")])
        root.files[0].stat = self.stat(5)
        ref, _ = self.commit_mocks(repo)
        ref.edit.side_effect = [GithubException(422, "not a fast forward"), None]

        await repository.save_stats([root], keep=True)

        assert ref.edit.call_count == 2
        assert repo.get_git_ref.call_count == 2


class TestPushFullSync:
    """The full-tree sync that turns the repo into a redundant metadata
    store and heals it after it missed incremental writes."""

    def build_repository(self, mock_github_class, mock_github_config, mock_ghc):
        mock_github_instance = Mock(spec=Github)
        mock_github_instance.get_repo.return_value = Mock(spec=Repository)
        mock_github_class.return_value = mock_github_instance
        repository = GithubRepoMetadataRepository(mock_github_config)
        repository._ghc = mock_ghc
        return repository

    def plain_tree(self) -> TGFSMetadata:
        root = TGFSDirectory.root_dir()
        docs = root.create_dir("docs")
        docs.files.append(TGFSFileRef(message_id=42, name="readme", location=docs))
        return TGFSMetadata(root)

    def sync_tree(self, repo, paths, truncated=False):
        tree = mock_tree(repo, paths, truncated=truncated)
        for e in tree.tree:
            e.sha = e.path + "-sha"
            e.mode = "100644"
        return tree

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    @pytest.mark.asyncio
    async def test_push_full_commits_the_missing_blobs(
        self, mock_github_class, mock_github_config, mock_ghc
    ):
        repository = self.build_repository(
            mock_github_class, mock_github_config, mock_ghc
        )
        repository.metadata = self.plain_tree()
        self.sync_tree(mock_ghc.repo, [])

        ref = Mock()
        ref.object.sha = "commitsha"
        base_commit = Mock()
        base_commit.tree.sha = "basetreesha"
        new_commit = Mock()
        new_commit.sha = "newcommitsha"
        mock_ghc.repo.get_git_ref.return_value = ref
        mock_ghc.repo.get_git_commit.return_value = base_commit
        mock_ghc.repo.create_git_tree.return_value = Mock()
        mock_ghc.repo.create_git_commit.return_value = new_commit

        await repository.push_full()

        elements = mock_ghc.repo.create_git_tree.call_args[0][0]
        created = {
            e._InputGitTreeElement__path
            for e in elements
            if e._InputGitTreeElement__content == ""
        }
        assert created == {"docs/readme.42"}
        # A create must carry content only: an element with a sha (even a
        # null one) alongside content is rejected by GitHub with a 422.
        assert all(
            "sha" not in e._identity for e in elements if "content" in e._identity
        )
        # The kept blobs are re-listed with their original sha and mode.
        kept = {
            e._InputGitTreeElement__path: e._InputGitTreeElement__sha
            for e in elements
            if e._InputGitTreeElement__content != ""
        }
        assert kept == {}
        mock_ghc.repo.create_git_commit.assert_called_once()
        ref.edit.assert_called_once_with("newcommitsha")

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    @pytest.mark.asyncio
    async def test_push_full_lands_a_big_delta_in_capped_commits(
        self, mock_github_class, mock_github_config, mock_ghc
    ):
        """A delta bigger than one tree request arrives as several overlay
        commits of at most TREE_OVERLAY_ACTION_LIMIT elements, chained by
        base tree, with the branch moved once at the end: no request ever
        names the whole repository (the full-tree rewrite that used to die
        with GitHub's "your input was too large" 422 -- or took 26 minutes
        -- on an 80k-file metadata store)."""
        repository = self.build_repository(
            mock_github_class, mock_github_config, mock_ghc
        )
        repository.metadata = self.plain_tree()
        self.sync_tree(
            mock_ghc.repo,
            [f"stale/file.{n}" for n in range(2500)],
        )

        ref = Mock()
        ref.object.sha = "commitsha"
        base_commit = Mock()
        base_commit.tree.sha = "basetreesha"
        commits: list = []
        mock_ghc.repo.get_git_ref.return_value = ref
        mock_ghc.repo.get_git_commit.return_value = base_commit
        mock_ghc.repo.create_git_tree.return_value = Mock()

        def fake_commit(message, tree, parents):
            commit = Mock()
            commit.sha = f"commit{len(commits)}"
            commits.append(commit)
            return commit

        mock_ghc.repo.create_git_commit.side_effect = fake_commit

        await repository.push_full()

        tree_calls = mock_ghc.repo.create_git_tree.call_args_list
        chunks = [call[0][0] for call in tree_calls]
        assert [len(chunk) for chunk in chunks] == [1000, 1000, 501]
        # The created file ref (content only) leads the first chunk; the
        # rest are deletes of the stale refs.
        assert chunks[0][0]._identity["content"] == ""
        assert chunks[0][0]._identity["path"] == "docs/readme.42"
        assert all(
            "sha" in e._identity and e._identity["sha"] is None
            for e in chunks[0][1:] + chunks[1] + chunks[2]
        )
        bases = [call[1]["base_tree"] for call in tree_calls]
        assert bases[0] is base_commit.tree
        assert bases[1] is commits[0].tree
        assert bases[2] is commits[1].tree
        commit_calls = mock_ghc.repo.create_git_commit.call_args_list
        assert commit_calls[0][0][2] == [base_commit]
        assert commit_calls[1][0][2] == [commits[0]]
        assert commit_calls[2][0][2] == [commits[1]]
        ref.edit.assert_called_once_with(commits[-1].sha)

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    @pytest.mark.asyncio
    async def test_push_full_deletes_stale_file_refs_but_keeps_foreign_files(
        self, mock_github_class, mock_github_config, mock_ghc
    ):
        repository = self.build_repository(
            mock_github_class, mock_github_config, mock_ghc
        )
        repository.metadata = self.plain_tree()
        self.sync_tree(
            mock_ghc.repo,
            [
                "docs/oldfile.7",
                "docs/.gitkeep",
                "docs/.vulquantafsstats.json",
                "docs/gone/.vulquantafsstats.json",
                ".vulquantafsstats.json",
                "README.md",
            ],
        )

        ref = Mock()
        ref.object.sha = "commitsha"
        base_commit = Mock()
        base_commit.tree.sha = "basetreesha"
        new_commit = Mock()
        new_commit.sha = "newcommitsha"
        mock_ghc.repo.get_git_ref.return_value = ref
        mock_ghc.repo.get_git_commit.return_value = base_commit
        mock_ghc.repo.create_git_tree.return_value = Mock()
        mock_ghc.repo.create_git_commit.return_value = new_commit

        await repository.push_full()

        elements = mock_ghc.repo.create_git_tree.call_args[0][0]
        idents = [e._identity for e in elements]
        # Created: the file ref of the tree; deleted: the stale ref and
        # the now-unneeded gitkeep (a directory with a blob beneath it no
        # longer carries one). The stats file and the README are not named
        # at all: the delta overlays the branch's current tree, so
        # untouched paths survive without being re-sent.
        created = {i["path"] for i in idents if "content" in i}
        deleted = {i["path"] for i in idents if "sha" in i and i["sha"] is None}
        assert created == {"docs/readme.42"}
        assert deleted == {
            "docs/oldfile.7",
            "docs/.gitkeep",
            "docs/gone/.vulquantafsstats.json",
        }
        assert {
            "docs/.vulquantafsstats.json",
            ".vulquantafsstats.json",
            "README.md",
        }.isdisjoint(i["path"] for i in idents)
        # A create must carry content only: an element with a sha (even a
        # null one) alongside content is rejected by GitHub with a 422.
        assert all("sha" not in i for i in idents if "content" in i)

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    @pytest.mark.asyncio
    async def test_push_full_is_a_noop_when_the_repo_is_in_sync(
        self, mock_github_class, mock_github_config, mock_ghc
    ):
        repository = self.build_repository(
            mock_github_class, mock_github_config, mock_ghc
        )
        repository.metadata = self.plain_tree()
        self.sync_tree(mock_ghc.repo, ["docs/readme.42"])

        ref = Mock()
        ref.object.sha = "commitsha"
        base_commit = Mock()
        base_commit.tree.sha = "basetreesha"
        mock_ghc.repo.get_git_ref.return_value = ref
        mock_ghc.repo.get_git_commit.return_value = base_commit

        await repository.push_full()

        mock_ghc.repo.create_git_tree.assert_not_called()
        mock_ghc.repo.create_git_commit.assert_not_called()
        ref.edit.assert_not_called()

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    @pytest.mark.asyncio
    async def test_push_full_does_not_retry_a_rate_limit_as_a_branch_move(
        self, mock_github_class, mock_github_config, mock_ghc
    ):
        """A 429 inside the sync is refused once, not mistaken for a branch
        move: re-listing the whole tree for each retry burns paced requests
        against the limit that just refused the write, and the heal cycle
        resumes from the listing checkpoint once the cooldown is over."""
        repository = self.build_repository(
            mock_github_class, mock_github_config, mock_ghc
        )
        repository.metadata = self.plain_tree()
        self.sync_tree(mock_ghc.repo, [])

        ref = Mock()
        ref.object.sha = "commitsha"
        mock_ghc.repo.get_git_ref.return_value = ref
        mock_ghc.repo.get_git_commit.return_value = Mock()
        mock_ghc.repo.create_git_tree.side_effect = GitlabRateLimited(
            time.monotonic() + 5
        )

        with pytest.raises(GitlabRateLimited):
            await repository.push_full()

        assert mock_ghc.repo.create_git_tree.call_count == 1

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    @pytest.mark.asyncio
    async def test_push_full_falls_back_to_a_directory_walk_on_a_truncated_tree(
        self, mock_github_class, mock_github_config, mock_ghc
    ):
        """A repo past GitHub's truncation limit never grows out of it, so
        the sync rebuilds its listing directory by directory instead of
        refusing: the mirror heals instead of failing forever."""
        repository = self.build_repository(
            mock_github_class, mock_github_config, mock_ghc
        )
        repository.metadata = self.plain_tree()

        def walk_entry(path, sha, kind="blob"):
            entry = Mock(spec=GitTreeElement)
            entry.path, entry.type, entry.sha, entry.mode = path, kind, sha, "100644"
            return entry

        def walk_tree(entries, truncated=False):
            tree = Mock()
            tree.tree = entries
            tree.truncated = truncated
            return tree

        def get_tree(ref, recursive=False):
            if recursive:
                return walk_tree([], truncated=True)
            if ref == "main":
                return walk_tree([walk_entry("docs", "docs-sha", kind="tree")])
            if ref == "docs-sha":
                return walk_tree(
                    [
                        walk_entry("docs/readme.42", "readme-sha"),
                        walk_entry("docs/oldfile.7", "old-sha"),
                    ]
                )
            raise AssertionError(f"unexpected ref {ref}")

        mock_ghc.repo.get_git_tree.side_effect = get_tree

        ref = Mock()
        ref.object.sha = "commitsha"
        base_commit = Mock()
        base_commit.tree.sha = "basetreesha"
        new_commit = Mock()
        new_commit.sha = "newcommitsha"
        mock_ghc.repo.get_git_ref.return_value = ref
        mock_ghc.repo.get_git_commit.return_value = base_commit
        mock_ghc.repo.create_git_tree.return_value = Mock()
        mock_ghc.repo.create_git_commit.return_value = new_commit

        await repository.push_full()

        elements = mock_ghc.repo.create_git_tree.call_args[0][0]
        paths = [e._InputGitTreeElement__path for e in elements]
        # The walk saw the stale blob the truncated listing hid, so the
        # sync deleted it and kept the live one.
        assert "docs/readme.42" in paths
        assert "docs/oldfile.7" not in paths
        mock_ghc.repo.create_git_commit.assert_called_once()
        ref.edit.assert_called_once_with("newcommitsha")

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    @pytest.mark.asyncio
    async def test_push_full_still_refuses_when_even_the_walk_is_truncated(
        self, mock_github_class, mock_github_config, mock_ghc
    ):
        repository = self.build_repository(
            mock_github_class, mock_github_config, mock_ghc
        )
        repository.metadata = self.plain_tree()

        tree = Mock()
        tree.tree = []
        tree.truncated = True
        mock_ghc.repo.get_git_tree.side_effect = lambda ref, recursive=False: tree

        ref = Mock()
        ref.object.sha = "commitsha"
        base_commit = Mock()
        base_commit.tree.sha = "basetreesha"
        mock_ghc.repo.get_git_ref.return_value = ref
        mock_ghc.repo.get_git_commit.return_value = base_commit

        with pytest.raises(TechnicalError, match="truncated"):
            await repository.push_full()

        mock_ghc.repo.create_git_commit.assert_not_called()

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    @pytest.mark.asyncio
    async def test_push_full_creates_the_branch_on_a_fresh_repo(
        self, mock_github_class, mock_github_config, mock_ghc
    ):
        repository = self.build_repository(
            mock_github_class, mock_github_config, mock_ghc
        )
        repository.metadata = self.plain_tree()
        self.sync_tree(mock_ghc.repo, [])
        mock_ghc.repo.get_git_ref.side_effect = GithubException(
            404, {"message": "Not Found"}, None
        )
        new_commit = Mock()
        new_commit.sha = "firstsha"
        mock_ghc.repo.create_git_tree.return_value = Mock()
        mock_ghc.repo.create_git_commit.return_value = new_commit

        await repository.push_full()

        elements = mock_ghc.repo.create_git_tree.call_args[0][0]
        assert {e._InputGitTreeElement__path for e in elements} == {"docs/readme.42"}
        assert all(
            "sha" not in e._identity for e in elements if "content" in e._identity
        )
        # An initial commit has no parent.
        assert mock_ghc.repo.create_git_commit.call_args[0][2] == []
        mock_ghc.repo.create_git_ref.assert_called_once_with(
            "refs/heads/main", "firstsha"
        )

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    @pytest.mark.asyncio
    async def test_push_full_encodes_the_names_of_a_plain_tree(
        self, mock_github_class, mock_github_config, mock_ghc
    ):
        name_key = b"k" * 32
        repository = GithubRepoMetadataRepository(mock_github_config, name_key=name_key)
        repository._ghc = mock_ghc
        repository._ghc.name_key = name_key
        repository.metadata = self.plain_tree()
        self.sync_tree(mock_ghc.repo, [])

        ref = Mock()
        ref.object.sha = "commitsha"
        base_commit = Mock()
        base_commit.tree.sha = "basetreesha"
        new_commit = Mock()
        new_commit.sha = "newcommitsha"
        mock_ghc.repo.get_git_ref.return_value = ref
        mock_ghc.repo.get_git_commit.return_value = base_commit
        mock_ghc.repo.create_git_tree.return_value = Mock()
        mock_ghc.repo.create_git_commit.return_value = new_commit

        await repository.push_full()

        elements = mock_ghc.repo.create_git_tree.call_args[0][0]
        created = {
            e._InputGitTreeElement__path
            for e in elements
            if e._InputGitTreeElement__content == ""
        }
        docs_name = encrypt_path_name(name_key, "docs")
        readme_name = encrypt_path_name(name_key, "readme")
        assert created == {f"{docs_name}/{readme_name}.42"}

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    @pytest.mark.asyncio
    async def test_push_full_without_a_tree_raises(
        self, mock_github_class, mock_github_config, mock_ghc
    ):
        repository = self.build_repository(
            mock_github_class, mock_github_config, mock_ghc
        )

        with pytest.raises(MetadataNotInitialized):
            await repository.push_full()


class TestBatchedDeletions:
    """File-reference deletions leave the repo in one commit instead of
    two API calls per deleted file."""

    def build_repository(self, mock_github_class, mock_github_config, mock_ghc):
        mock_github_instance = Mock(spec=Github)
        mock_github_instance.get_repo.return_value = Mock(spec=Repository)
        mock_github_class.return_value = mock_github_instance
        repository = GithubRepoMetadataRepository(mock_github_config)
        repository._ghc = mock_ghc
        return repository

    def _wire_commit(self, mock_ghc):
        ref = Mock()
        ref.object.sha = "commitsha"
        base_commit = Mock()
        base_commit.tree.sha = "basetreesha"
        new_commit = Mock()
        new_commit.sha = "newcommitsha"
        mock_ghc.repo.get_git_ref.return_value = ref
        mock_ghc.repo.get_git_commit.return_value = base_commit
        mock_ghc.repo.create_git_tree.return_value = Mock()
        mock_ghc.repo.create_git_commit.return_value = new_commit
        return ref

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    @pytest.mark.asyncio
    async def test_push_commits_the_queued_deletions_in_one_commit(
        self, mock_github_class, mock_github_config, mock_ghc
    ):
        repository = self.build_repository(
            mock_github_class, mock_github_config, mock_ghc
        )
        ref = self._wire_commit(mock_ghc)
        mock_ghc.pending_drops.update({"dir/b.8", "dir/a.7", "missing.9"})
        mock_ghc.pending_drops_since = time.monotonic() - 10

        await repository.push()

        mock_ghc.repo.delete_file.assert_not_called()
        mock_ghc.repo.get_contents.assert_not_called()
        elements = mock_ghc.repo.create_git_tree.call_args[0][0]
        deleted = {e._identity["path"] for e in elements}
        assert deleted == {"dir/a.7", "dir/b.8", "missing.9"}
        # A delete is an element with a null sha over the base tree.
        assert all(e._identity["sha"] is None for e in elements)
        kwargs = mock_ghc.repo.create_git_tree.call_args.kwargs
        assert kwargs["base_tree"] is mock_ghc.repo.get_git_commit.return_value.tree
        mock_ghc.repo.create_git_commit.assert_called_once_with(
            "Delete 3 file reference(s)",
            mock_ghc.repo.create_git_tree.return_value,
            [mock_ghc.repo.get_git_commit.return_value],
        )
        ref.edit.assert_called_once_with("newcommitsha")
        assert not mock_ghc.pending_drops

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    @pytest.mark.asyncio
    async def test_a_small_fresh_batch_waits_for_the_next_push(
        self, mock_github_class, mock_github_config, mock_ghc
    ):
        repository = self.build_repository(
            mock_github_class, mock_github_config, mock_ghc
        )
        mock_ghc.pending_drops.update({"f.7", "g.8"})
        mock_ghc.pending_drops_since = time.monotonic()

        await repository.push()

        mock_ghc.repo.get_git_ref.assert_not_called()
        assert mock_ghc.pending_drops == {"f.7", "g.8"}

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    @pytest.mark.asyncio
    async def test_a_failed_flush_requeues_the_drops(
        self, mock_github_class, mock_github_config, mock_ghc
    ):
        repository = self.build_repository(
            mock_github_class, mock_github_config, mock_ghc
        )
        self._wire_commit(mock_ghc)
        mock_ghc.repo.create_git_commit.side_effect = Exception("GitHub down")
        mock_ghc.pending_drops.update({"f.7"})
        mock_ghc.pending_drops_since = time.monotonic() - 10

        await repository.push()

        assert mock_ghc.pending_drops == {"f.7"}
        assert mock_ghc.pending_drops_since > 0

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    @pytest.mark.asyncio
    async def test_a_missing_branch_ends_the_queue(
        self, mock_github_class, mock_github_config, mock_ghc
    ):
        repository = self.build_repository(
            mock_github_class, mock_github_config, mock_ghc
        )
        self._wire_commit(mock_ghc)
        mock_ghc.repo.get_git_ref.side_effect = GithubException(404, {}, {})
        mock_ghc.pending_drops.update({"f.7"})
        mock_ghc.pending_drops_since = time.monotonic() - 10

        await repository.push()

        assert not mock_ghc.pending_drops

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    @pytest.mark.asyncio
    async def test_push_full_writes_the_pending_deletions_out(
        self, mock_github_class, mock_github_config, mock_ghc
    ):
        """A full sync covers the queued deletions through its own diff."""
        repository = self.build_repository(
            mock_github_class, mock_github_config, mock_ghc
        )
        root = TGFSDirectory.root_dir()
        docs = root.create_dir("docs")
        docs.files.append(TGFSFileRef(message_id=42, name="readme", location=docs))
        repository.metadata = TGFSMetadata(root)
        # The repo still holds the file ref the tree dropped while
        # replication was healing.
        repository.metadata.dir.find_dirs()[0].files.clear()
        mock_ghc.pending_drops.update({"docs/readme.42"})
        mock_ghc.pending_drops_since = time.monotonic() - 10

        tree = Mock()
        tree.tree = [Mock(path="docs/readme.42", type="blob", sha="old", mode="100644")]
        tree.truncated = False
        mock_ghc.repo.get_git_tree.return_value = tree
        ref = Mock()
        ref.object.sha = "commitsha"
        base_commit = Mock()
        base_commit.tree.sha = "basetreesha"
        new_commit = Mock()
        new_commit.sha = "newcommitsha"
        mock_ghc.repo.get_git_ref.return_value = ref
        mock_ghc.repo.get_git_commit.return_value = base_commit
        mock_ghc.repo.create_git_tree.return_value = Mock()
        mock_ghc.repo.create_git_commit.return_value = new_commit

        await repository.push_full()

        # The sync's own diff is what deleted the blob; the queue is empty.
        assert not mock_ghc.pending_drops
        ref.edit.assert_called_once_with("newcommitsha")


class TestHistoryMaintenance:
    """``maintain`` squashes the branch's history when it grew past the
    configured number of commits; ``0`` turns the maintenance off."""

    def build_repository(self, mock_github_class, mock_github_config, mock_ghc):
        mock_github_instance = Mock(spec=Github)
        mock_github_instance.get_repo.return_value = Mock(spec=Repository)
        mock_github_class.return_value = mock_github_instance
        repository = GithubRepoMetadataRepository(mock_github_config)
        repository._ghc = mock_ghc
        return repository

    def _wire_commit(self, mock_ghc, commit_sha="newcommitsha"):
        ref = Mock()
        ref.object.sha = "commitsha"
        base_commit = Mock()
        base_commit.tree.sha = "basetreesha"
        new_commit = Mock()
        new_commit.sha = commit_sha
        mock_ghc.repo.get_git_ref.return_value = ref
        mock_ghc.repo.get_git_commit.return_value = base_commit
        mock_ghc.repo.create_git_tree.return_value = Mock()
        mock_ghc.repo.create_git_commit.return_value = new_commit
        return ref

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    @pytest.mark.asyncio
    async def test_an_unconfigured_store_maintains_nothing(
        self, mock_github_class, mock_github_config, mock_ghc
    ):
        repository = self.build_repository(
            mock_github_class, mock_github_config, mock_ghc
        )

        await repository.maintain()

        mock_ghc.repo.get_commits.assert_not_called()

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    @pytest.mark.asyncio
    async def test_a_short_history_is_left_alone(
        self, mock_github_class, mock_github_config, mock_ghc
    ):
        mock_ghc.squash_history_max_commits = 3
        repository = self.build_repository(
            mock_github_class, mock_github_config, mock_ghc
        )
        self._wire_commit(mock_ghc)
        mock_ghc.repo.get_commits.return_value.get_page.return_value = [Mock(), Mock()]

        await repository.maintain()

        mock_ghc.repo.get_commits.assert_called_once_with(sha="commitsha")
        mock_ghc.repo.get_git_commit.assert_not_called()

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    @pytest.mark.asyncio
    async def test_a_grown_history_is_squashed_into_an_orphan_commit(
        self, mock_github_class, mock_github_config, mock_ghc
    ):
        mock_ghc.squash_history_max_commits = 100_000
        repository = self.build_repository(
            mock_github_class, mock_github_config, mock_ghc
        )
        pages = mock_ghc.repo.get_commits.return_value
        pages.get_page.return_value = [Mock()]
        ref = self._wire_commit(mock_ghc)

        await repository.maintain()

        pages.get_page.assert_called_once_with(1000)
        mock_ghc.repo.get_git_tree.assert_not_called()
        mock_ghc.repo.create_git_tree.assert_not_called()
        # The parentless commit leaves the old history with no ref, so
        # the backend's garbage collection can reclaim the deleted blobs.
        mock_ghc.repo.create_git_commit.assert_called_once_with(
            "Compact metadata history",
            mock_ghc.repo.get_git_commit.return_value.tree,
            [],
        )
        ref.edit.assert_called_once_with("newcommitsha", force=True)

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    @pytest.mark.asyncio
    async def test_compaction_does_not_force_over_a_new_head(
        self, mock_github_class, mock_github_config, mock_ghc
    ):
        mock_ghc.squash_history_max_commits = 3
        repository = self.build_repository(
            mock_github_class, mock_github_config, mock_ghc
        )
        mock_ghc.repo.get_commits.return_value.get_page.return_value = [Mock()] * 4
        ref = self._wire_commit(mock_ghc)
        new_ref = Mock()
        new_ref.object.sha = "changed"
        mock_ghc.repo.get_git_ref.side_effect = [ref, ref, new_ref]

        await repository.maintain()

        ref.edit.assert_not_called()


class TestFullSyncWalkYields:
    """The full-tree walk hands the event loop back while it diffes.

    It used to run in one go on the loop (freezing every SFTP session for
    the length of the walk) and then on a worker thread (where it touched
    the live tree from outside the loop). Neither is needed: the walk only
    reads, so a ``sleep(0)`` every few entries is enough to keep the
    server answering.
    """

    def build_repository(self, mock_github_class, mock_github_config, mock_ghc):
        mock_github_instance = Mock(spec=Github)
        mock_github_instance.get_repo.return_value = Mock(spec=Repository)
        mock_github_class.return_value = mock_github_instance
        repository = GithubRepoMetadataRepository(mock_github_config)
        repository._ghc = mock_ghc
        return repository

    def wide_tree(self, files: int) -> TGFSMetadata:
        root = TGFSDirectory.root_dir()
        docs = root.create_dir("docs")
        for n in range(files):
            docs.files.append(TGFSFileRef(message_id=n + 1, name=f"f{n}", location=docs))
        return TGFSMetadata(root)

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    async def test_the_walk_gives_the_loop_its_turns(
        self, mock_github_class, mock_github_config, mock_ghc
    ):
        repository = self.build_repository(
            mock_github_class, mock_github_config, mock_ghc
        )
        repository.metadata = self.wide_tree(400)

        turns = 0
        running = True

        async def companion() -> None:
            nonlocal turns
            while running:
                turns += 1
                await asyncio.sleep(0)

        task = asyncio.create_task(companion())
        try:
            blobs = await repository._desired_blobs()
        finally:
            running = False
            await task

        assert len(blobs) == 400
        # 400 files plus the two directories, one yield per 128 entries.
        assert turns >= 3

    @patch("vulquantafs.core.repository.impl.metadata.github_repo.Github")
    async def test_the_walk_runs_on_the_event_loop_thread(
        self, mock_github_class, mock_github_config, mock_ghc
    ):
        """No thread hop: every ``await`` in the walk is the yield itself."""
        repository = self.build_repository(
            mock_github_class, mock_github_config, mock_ghc
        )
        repository.metadata = self.wide_tree(300)
        seen = []

        original = repository._ref_blob_path

        def record(*args, **kwargs):
            seen.append(threading.current_thread().name)
            return original(*args, **kwargs)

        repository._ref_blob_path = record
        await repository._desired_blobs()

        assert seen
        assert set(seen) == {threading.current_thread().name}
