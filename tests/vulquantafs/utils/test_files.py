import os
import stat

import pytest

from vulquantafs.utils.files import write_private


def test_only_the_owner_can_read_it(tmp_path):
    path = tmp_path / "new" / "secret"
    write_private(str(path), b"one")
    os.chmod(path, 0o644)
    write_private(str(path), b"two")

    assert path.read_bytes() == b"two"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_a_failed_write_leaves_the_old_file(tmp_path, monkeypatch):
    path = tmp_path / "secret"
    write_private(str(path), b"old")

    def full(*_):
        raise OSError("disk full")

    monkeypatch.setattr(os, "fsync", full)
    with pytest.raises(OSError):
        write_private(str(path), b"new")

    assert path.read_bytes() == b"old"
    assert [p.name for p in tmp_path.iterdir()] == ["secret"]
