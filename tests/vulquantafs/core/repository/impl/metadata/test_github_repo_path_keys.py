"""Path names across the truncated-tree rebuild and under a foreign key."""

from unittest.mock import Mock

from vulquantafs.core.repository.impl.metadata.github_repo import (
    GithubRepoMetadataRepository,
)
from vulquantafs.crypto.path_names import (
    derive_path_name_key,
    encrypt_path_name,
    stored_path_name,
)

KEY = derive_path_name_key(b"\x42" * 32)
OTHER_KEY = derive_path_name_key(b"\x17" * 32)


def _entry(path, type_, sha):
    entry = Mock(type=type_, sha=sha, mode="100644")
    entry.path = path
    return entry


def _repository(directory: str, file: str, truncated: bool):
    """A store holding ``directory/file.39``, served recursively or, when
    ``truncated``, one directory at a time."""
    trees = {
        "main": Mock(truncated=False, tree=[_entry(directory, "tree", "sub")]),
        "sub": Mock(truncated=False, tree=[_entry(f"{file}.39", "blob", "b")]),
    }
    recursive = Mock(
        truncated=truncated,
        tree=[
            _entry(directory, "tree", "sub"),
            _entry(f"{directory}/{file}.39", "blob", "b"),
        ],
    )
    repo = Mock()
    repo.get_git_tree.side_effect = lambda sha, recursive_=False, **kw: (
        recursive if kw.get("recursive") else trees[sha]
    )

    repository = GithubRepoMetadataRepository.__new__(GithubRepoMetadataRepository)
    repository._ghc = Mock(
        repo=repo,
        repo_name="owner/repo",
        commit="main",
        name_key=KEY,
        timestamps=None,
        tree_fetch_concurrency=4,
    )
    return repository


def test_truncated_rebuild_decrypts_like_the_recursive_listing():
    directory = encrypt_path_name(KEY, "Filme")
    file = encrypt_path_name(KEY, "movie.mp4")

    for truncated in (False, True):
        root = _repository(directory, file, truncated)._build_directory_structure()
        child = root.children[0]
        assert child.name == "Filme"
        assert [f.name for f in child.files] == ["movie.mp4"]


def test_foreign_key_names_keep_their_stored_path(caplog):
    directory = encrypt_path_name(OTHER_KEY, "Filme")
    file = encrypt_path_name(OTHER_KEY, "movie.mp4")
    repository = _repository(directory, file, truncated=True)

    root = repository._build_directory_structure()
    child = root.children[0]

    assert child._github_path == directory
    assert child._file_ref_storage_name(file, 39) == f"{file}.39"
    assert repository._ref_blob_path(child, directory, child.files[0]) == (
        f"{directory}/{file}.39"
    )
    assert "2 encrypted path name(s) in owner/repo@main" in caplog.text


def test_stored_path_name_encrypts_plaintext():
    assert stored_path_name(KEY, "Filme") == encrypt_path_name(KEY, "Filme")
    own = encrypt_path_name(KEY, "Filme")
    assert stored_path_name(KEY, own) == encrypt_path_name(KEY, own)
