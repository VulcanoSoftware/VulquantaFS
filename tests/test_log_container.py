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


def script(name: str) -> str:
    text = SOURCE.read_text()
    parts = []
    for part in ("COMMON", name):
        found = re.search(rf"const {part} = String\.raw`(.*?)`", text, re.S)
        assert found is not None
        parts.append(found[1])
    # In the container this ends it; here process 1 is somebody else's.
    whole = "\n".join(parts).replace("kill -TERM 1", 'say "ended"')
    assert "kill" not in whole
    return whole


class Logs:
    def __init__(self, root: Path) -> None:
        self.folder = root / "logs"
        self.folder.mkdir()
        self.state = root / "state"
        self.messages = root / "messages"
        self.path = os.environ["PATH"]

    def start(self, name: str, **settings) -> subprocess.Popen:
        values = {
            "PATH": self.path,
            "LOG_DIR": self.folder,
            "LOG_STATE": self.state,
            "LOG_MESSAGES": self.messages,
            "LOG_NAME": "server",
            "LOG_PERIOD": "always",
            "LOG_SPLIT_MB": 1,
            "LOG_GZIP_LEVEL": 0,
            "LOG_KEEP_DAYS": 0,
            "LOG_MAX_TOTAL_MB": 10,
            **settings,
        }
        return subprocess.Popen(
            ["sh", "-c", script(name)],
            env={key: str(value) for key, value in values.items()},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def __call__(self, **settings) -> str:
        """Returns the file to write to now."""
        out, errors = self.start("TIDY", **settings).communicate(timeout=30)
        assert errors == ""
        return json.loads(out)["current"] if out else ""

    def pack(self) -> None:
        out, errors = self.start("PACK", LOG_GZIP_LEVEL=6).communicate(timeout=30)
        assert (out, errors) == ("", "")


@pytest.fixture
def tidy(tmp_path):
    return Logs(tmp_path)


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
    # Of the 10 MB, 3 are kept free for the current file.
    tidy()
    assert names(tidy) == [path.name for path in files[3:]]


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
    current = tidy()
    (tidy.folder / current).write_text("now")
    tidy.pack()
    packed = tidy.folder / (done.name + ".gz")
    assert names(tidy) == sorted([packed.name, busy.name, current])
    assert gzip.decompress(packed.read_bytes()) == b"x" * 5000
    # Its age still counts from its last line.
    assert abs(packed.stat().st_mtime - then) < 2


@pytest.fixture
def slow_gzip(tidy, tmp_path):
    """A gzip that gets to work once ``go`` exists."""
    real, tools = shutil.which("gzip"), tmp_path / "bin"
    tools.mkdir()
    (tools / "gzip").write_text(
        f"""#!/bin/sh
exec < "$3"
touch {tmp_path}/busy
while [ ! -e {tmp_path}/go ]; do sleep 0.05; done
exec {real} "$1" "$2"
"""
    )
    (tools / "gzip").chmod(0o755)
    tidy.path = f"{tools}:{tidy.path}"
    return tmp_path


def wait_for(path: Path) -> None:
    until = time.monotonic() + 20
    while not path.exists():
        assert time.monotonic() < until
        time.sleep(0.02)


def test_the_limits_hold_while_a_file_is_compressed(tidy, slow_gzip):
    files = [old_file(tidy, day, 2 * MB) for day in range(3, 7)]
    packing = tidy.start("PACK", LOG_GZIP_LEVEL=6)
    wait_for(slow_gzip / "busy")
    for _ in range(3):  # several rounds of the other script meanwhile
        tidy.state.unlink(missing_ok=True)
        assert tidy(LOG_GZIP_LEVEL=6) != ""
    # The one that is being compressed had to go; that is no reason to complain.
    assert not files[0].exists()
    # Of the 10 MB, 3 are kept free for the current file and 3 for a copy.
    (slow_gzip / "go").touch()
    assert packing.communicate(timeout=30) == ("", "")
    assert names(tidy) == [path.name for path in files[2:]]
    assert not tidy.messages.exists()
    tidy.pack()
    packed = tidy.folder / (files[2].name + ".gz")
    assert gzip.decompress(packed.read_bytes()) == b"x" * 2 * MB


def test_what_is_not_ours_stays(tidy):
    others = [
        "server-notes.log",
        "server.log",
        ".write-test",
        "other-2026-01-01_00-00-00.log",
        "a b",
    ]
    others += [f"server-2026-01-01_00-00-00.log{end}" for end in (".backup", ".gz.old")]
    for name in others:
        (tidy.folder / name).write_bytes(b"x" * 3 * MB)
        os.utime(tidy.folder / name, (1, 1))
    tidy(LOG_KEEP_DAYS=1, LOG_MAX_TOTAL_MB=5)
    tidy.pack()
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
