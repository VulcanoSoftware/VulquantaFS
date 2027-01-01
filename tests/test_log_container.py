"""The script that keeps the log files of the config generator's Vector
container within their limits. It removes files, so it is run for real here."""

import gzip
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest

SOURCE = (
    Path(__file__).resolve().parents[1]
    / "vulquantafs-gh-pages/app/config-generator/log-container.ts"
)
MB = 1024 * 1024

pytestmark = pytest.mark.skipif(
    shutil.which("sh") is None or os.name == "nt", reason="needs a POSIX shell"
)


@pytest.fixture
def tidy(tmp_path):
    found = re.search(r"const TIDY = String\.raw`(.*?)`", SOURCE.read_text(), re.S)
    assert found is not None
    # In the container this ends it; here process 1 is somebody else's.
    script = found[1].replace("kill -TERM 1", 'say "ended"')
    assert "kill" not in script
    folder = tmp_path / "logs"
    folder.mkdir()

    def run(**settings) -> str:
        """Returns the file to write to now."""
        defaults = {
            "LOG_DIR": folder,
            "LOG_STATE": tmp_path / "state",
            "LOG_MESSAGES": tmp_path / "messages",
            "LOG_NAME": "server",
            "LOG_PERIOD": "always",
            "LOG_SPLIT_MB": 1,
            "LOG_GZIP_LEVEL": 0,
            "LOG_KEEP_DAYS": 0,
            "LOG_MAX_TOTAL_MB": 10,
        }
        values = {key: str(value) for key, value in {**defaults, **settings}.items()}
        done = subprocess.run(
            ["sh", "-c", script],
            env={"PATH": os.environ["PATH"], **values},
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert done.stderr == ""
        return json.loads(done.stdout)["current"] if done.stdout else ""

    run.folder = folder  # type: ignore[attr-defined]
    run.state = tmp_path / "state"  # type: ignore[attr-defined]
    run.messages = tmp_path / "messages"  # type: ignore[attr-defined]
    return run


def old_file(tidy, day: int, size: int = 10, age_days: float = 1.0, end=".log"):
    path = tidy.folder / f"server-2026-01-{day:02}_00-00-00{end}"
    path.write_bytes(b"x" * size)
    then = time.time() - age_days * 86400
    os.utime(path, (then, then))
    return path


def names(tidy):
    return sorted(path.name for path in tidy.folder.iterdir())


def test_one_file_until_it_is_full(tidy):
    first = tidy()
    assert re.fullmatch(r"server-\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d\.log", first)
    (tidy.folder / first).write_bytes(b"x" * (MB - 1))
    assert tidy() == first
    (tidy.folder / first).write_bytes(b"x" * MB)
    time.sleep(1.1)  # the names are of a second
    assert tidy() not in ("", first)


def test_a_new_file_for_a_new_period(tidy):
    first = tidy(LOG_PERIOD="%Y")
    assert tidy(LOG_PERIOD="%Y") == first
    time.sleep(1.1)
    tidy.state.write_text(f"1999 {first}\n")
    assert tidy(LOG_PERIOD="%Y") != first


def test_the_oldest_go_when_it_is_too_much(tidy):
    files = [old_file(tidy, day, 2 * MB, end=".log.gz") for day in range(1, 7)]
    # Of the 10 MB, 2 are kept free for the current file.
    tidy()
    assert names(tidy) == [path.name for path in files[2:]]


def test_no_limit_in_time_unless_asked(tidy):
    ancient = old_file(tidy, 1, age_days=4000)
    recent = old_file(tidy, 2, age_days=6.9)
    tidy()
    assert ancient.exists()
    tidy.state.unlink()
    tidy(LOG_KEEP_DAYS=7)
    assert names(tidy) == [recent.name]


def test_finished_files_are_compressed(tidy):
    done = old_file(tidy, 1, 5000)
    busy = old_file(tidy, 2, age_days=0)
    then = done.stat().st_mtime
    current = tidy(LOG_GZIP_LEVEL=6)
    (tidy.folder / current).write_text("now")
    tidy(LOG_GZIP_LEVEL=6)
    packed = tidy.folder / (done.name + ".gz")
    assert names(tidy) == sorted([packed.name, busy.name, current])
    assert gzip.decompress(packed.read_bytes()) == b"x" * 5000
    # Its age still counts from its last line.
    assert abs(packed.stat().st_mtime - then) < 2


def test_what_is_not_ours_stays(tidy):
    others = ["server-notes.log", "server.log", "other-2026-01-01_00-00-00.log", "a b"]
    for name in others:
        (tidy.folder / name).write_bytes(b"x" * 3 * MB)
        os.utime(tidy.folder / name, (1, 1))
    tidy(LOG_KEEP_DAYS=1, LOG_GZIP_LEVEL=6, LOG_MAX_TOTAL_MB=5)
    assert names(tidy) == sorted(others)


@pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root may write anywhere"
)
def test_a_directory_that_cannot_be_written(tidy):
    tidy.folder.chmod(0o555)
    try:
        assert tidy() == ""
    finally:
        tidy.folder.chmod(0o755)
    assert "ended" in tidy.messages.read_text()
