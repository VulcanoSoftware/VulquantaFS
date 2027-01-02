"""Renewing GitLab tokens against a fake GitLab that, like the real one,
revokes the whole token family when a revoked token is rotated."""

import asyncio
import json
import logging
import os
import shutil
import stat
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from weakref import WeakValueDictionary

import pytest
import requests
from github import GithubException

from tests.system.fake_gitlab import FakeGitlab
from tests.system.world import World
from vulquantafs import faults
from vulquantafs.config import GitlabRepoConfig, MetadataConfig
from vulquantafs.core import gitlab_token_rotation as rotation
from vulquantafs.core.gitlab_token_rotation import (
    CHECK_INTERVAL_SECONDS,
    RETRY_INTERVAL_SECONDS,
    GitlabTokenRotator,
    GitlabTokenWorker,
)
from vulquantafs.core.model import TGFSDirectory, TGFSMetadata
from vulquantafs.core.repository.impl.metadata import gitlab_throttle, gitlab_token
from vulquantafs.core.repository.impl.metadata.gitlab_repo import (
    GitlabRepoMetadataRepository,
)
from vulquantafs.core.repository.impl.metadata.gitlab_token import (
    GitlabTokens,
    StateUnreadable,
)
from vulquantafs.core.repository.impl.metadata.gitlab_tree import GitlabRepository
from vulquantafs.errors import TechnicalError

OLD = "glpat-from-the-config"
USER_TOKEN = "glpat-set-by-the-user"


class Clock:
    def __init__(self):
        self.now = datetime(2027, 3, 1, 12, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.now

    def forward(self, **time):
        self.now += timedelta(**time)


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def world(clock, monkeypatch):
    for name in list(os.environ):
        if name.lower().endswith("_proxy"):
            monkeypatch.delenv(name)
    monkeypatch.setattr(gitlab_token, "filesystem_type", lambda folder: "ext4")
    # The cooldown of one test is not for the next one on the same host.
    monkeypatch.setattr(gitlab_throttle, "_GATES", WeakValueDictionary())
    with World() as world:
        world.tokens.today = lambda: clock().date()
        for project in world.projects.values():
            fill(project)
        yield world


def fill(project: FakeGitlab) -> None:
    body = {"branch": "main", "content": "hello", "commit_message": "first"}
    status, _, _ = project.handle(
        "POST", "/repository/files/hello", json.dumps(body).encode()
    )
    assert status == 201


@pytest.fixture
def path(tmp_path):
    return tmp_path / "data" / "gitlab-tokens.json"


class Server:
    """What one server process knows: its tokens and its renewal."""

    def __init__(self, path, clock, *configs):
        self.configs = configs
        self.tokens = GitlabTokens(str(path))
        self.rotator = GitlabTokenRotator(configs, self.tokens, clock)

    def check(self, **options):
        return self.rotator.check(**options)

    def token(self, index=0):
        return self.tokens.current(self.configs[index].access_token)


@pytest.fixture
def start(world, path, clock, monkeypatch):
    """Start (or restart) a server; its clients are this process's clients."""

    def start(*configs, path=path):
        server = Server(path, clock, *(configs or (config(world),)))
        monkeypatch.setattr(gitlab_token, "_tokens", server.tokens)
        return server

    return start


def config(world, token=OLD, repo="me/tree", **settings):
    return GitlabRepoConfig.from_dict(
        {
            "repo": repo,
            "branch": "main",
            "access_token": token,
            "base_url": world.url,
            "requests_per_second": 1e6,
            **settings,
        }
    )


def claims(world):
    return [
        name
        for project in world.projects.values()
        for name in project.refs
        if name.startswith(rotation.CLAIM_PREFIX)
    ]


def unharmed(world):
    """Nobody ever tried to rotate a revoked token."""
    return world.tokens.families_revoked == 0


def works(server, index=0):
    """A store that exists, and one made now, reach GitLab."""
    return GitlabRepository(server.configs[index]).get_branch("main").commit.sha


class TestWhen:
    def test_a_token_about_to_expire_is_renewed(
        self, world, start, path, clock, caplog
    ):
        caplog.set_level(logging.DEBUG)
        world.tokens.add(OLD, days=30)
        server = start()
        assert server.check() == CHECK_INTERVAL_SECONDS
        # Always with a date: without one GitLab picks a week.
        assert world.tokens.rotations == [{"expires_at": "2028-02-29"}]
        new = server.token()
        assert new != OLD
        assert world.tokens.active == ["x", new]
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert works(server)
        assert claims(world) == []
        # The token is in no log line, and not readable in the file either.
        for text in (caplog.text, path.read_text()):
            assert OLD not in text
            assert new not in text
        assert "valid until 2028-02-29" in caplog.text

    def test_not_earlier_than_asked(self, world, start, clock):
        world.tokens.add(OLD, days=31)
        server = start()
        assert server.check() == CHECK_INTERVAL_SECONDS
        assert world.tokens.rotations == []
        clock.forward(days=1)
        server.check()
        assert len(world.tokens.rotations) == 1

    def test_the_settings_are_used(self, world, start):
        world.tokens.add(OLD, days=10)
        rules = {"renew_days_before": 9, "lifetime_days": 90}
        server = start(config(world, token_rotation=rules))
        server.check()
        assert world.tokens.rotations == []
        rules = {"renew_days_before": 10, "lifetime_days": 90}
        start(config(world, token_rotation=rules)).check()
        assert world.tokens.rotations == [{"expires_at": "2027-05-30"}]

    def test_a_token_without_an_expiry_date_is_left_alone(self, world, start, caplog):
        world.tokens.add(OLD)
        server = start()
        assert server.check() == CHECK_INTERVAL_SECONDS
        assert world.tokens.rotations == []
        assert server.token() == OLD
        assert caplog.text == ""

    def test_switched_off_asks_gitlab_nothing(self, world, start):
        world.tokens.add(OLD, days=1)
        server = start(config(world, token_rotation={"enabled": False}))
        server.check()
        assert not world.gitlab.requests

    def test_switched_off_later_keeps_using_the_renewed_token(self, world, start):
        world.tokens.add(OLD, days=5)
        start().check()
        server = start(config(world, token_rotation=False))
        assert server.token() != OLD
        assert works(server)

    def test_every_day_until_the_next_one_is_due(self, world, start, clock):
        world.tokens.add(OLD, days=30)
        server = start()
        for _ in range(400):
            server.check()
            clock.forward(days=1)
        assert len(world.tokens.rotations) == 2
        assert unharmed(world)
        assert works(server)


class TestHowLong:
    @pytest.mark.parametrize(
        "refusal, days",
        [
            ("400 Bad request - Expiration date must be before {limit}", 90),
            # GitLab 16.0; a day less, for a server in an earlier time zone.
            ("400 Bad request - Expires at must expire in 90 days", 89),
            ("400 Bad request - Expires at is invalid", 90),
        ],
    )
    def test_a_lower_limit_of_the_server_is_respected(
        self, world, start, clock, refusal, days
    ):
        world.tokens.add(OLD, days=5)
        world.tokens.max_days, world.tokens.refusal = 90, refusal
        server = start()
        server.check()
        token = world.tokens.tokens[server.token()]
        assert server.token() != OLD
        assert token.expires == clock().date() + timedelta(days=days)
        assert unharmed(world)

    def test_a_short_limit_does_not_renew_every_day(self, world, start, clock):
        world.tokens.add(OLD, days=5)
        world.tokens.max_days = 20  # shorter than the 30 days of margin
        server = start()
        for _ in range(40):
            server.check()
            clock.forward(days=1)
        renewed = [r for r in world.tokens.tokens.values() if r.previous]
        assert len(renewed) == 4  # halfway through each time
        assert works(server)

    def test_never_exchanged_for_a_token_that_expires_sooner(
        self, world, start, caplog
    ):
        world.tokens.add(OLD, days=25)
        world.tokens.max_days = 20
        server = start()
        server.check()
        assert server.token() == OLD
        assert works(server)
        assert "does not allow a new one" in caplog.text


class TestShared:
    def test_two_stores_with_one_token_are_one_renewal(self, world, start):
        world.tokens.add(OLD, days=5)
        tree = config(world)
        document = config(world, repo="me/document", layout="document")
        server = start(tree, document)
        server.check()
        assert len(world.tokens.rotations) == 1
        assert server.token(0) == server.token(1) != OLD
        assert works(server, 0) and works(server, 1)
        assert claims(world) == []

    def test_stores_that_name_different_ages_of_one_token(self, world, start, clock):
        world.tokens.add(OLD, days=5)
        server = start()
        server.check()
        second = server.token()
        clock.forward(days=340)
        server = start(config(world), config(world, token=second, repo="me/document"))
        server.check()
        assert len(world.tokens.rotations) == 2
        assert server.token(0) == server.token(1) != second
        assert unharmed(world)

    def test_off_for_one_store_is_off_for_its_token(self, world, start, caplog):
        world.tokens.add(OLD, days=5)
        server = start(
            config(world), config(world, repo="me/document", token_rotation=False)
        )
        server.check()
        assert world.tokens.rotations == []
        assert "off for one of the stores" in caplog.text

    def test_every_token_gets_its_turn(self, world, start, caplog):
        world.tokens.add(OLD, days=5, scopes=("read_api",))
        world.tokens.add("glpat-other", days=5)
        server = start(config(world), config(world, "glpat-other", "me/document"))
        server.check()
        assert server.token(0) == OLD
        assert server.token(1) != "glpat-other"


def at_once(*servers):
    """Let the servers check at the same moment."""
    barrier = threading.Barrier(len(servers))
    errors: list[BaseException] = []

    def check(server):
        try:
            barrier.wait(30)
            server.check()
        except BaseException as ex:
            errors.append(ex)

    threads = [
        threading.Thread(target=check, args=(server,), daemon=True)
        for server in servers
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert not any(thread.is_alive() for thread in threads)
    assert errors == []


class TestTwoServers:
    @pytest.mark.parametrize("attempt", range(5))
    def test_sharing_only_the_token(self, world, start, tmp_path, attempt, clock):
        world.tokens.add(OLD, days=5)
        servers = [start(path=tmp_path / name / "t.json") for name in "abc"]
        # The widest gap there can be between the last check and the request.
        world.gitlab.delay = (0.0, 0.05)
        at_once(*servers)
        assert unharmed(world)
        renewed = [s for s in servers if s.token() != OLD]
        assert len(renewed) == 1
        assert renewed[0].token() in world.tokens.active
        # The next checks do no harm either; the others need a token of their own.
        clock.forward(days=1)
        for server in servers:
            server.check()
        assert unharmed(world)
        assert renewed[0].token() in world.tokens.active

    @pytest.mark.parametrize("attempt", range(5))
    def test_sharing_the_data_directory(self, world, start, attempt):
        world.tokens.add(OLD, days=5)
        servers = [start() for _ in range(3)]
        world.gitlab.delay = (0.0, 0.02)
        at_once(*servers)
        assert len(world.tokens.rotations) == 1
        assert unharmed(world)
        for server in servers:
            server.check()
        assert {s.token() for s in servers} == {world.tokens.active[-1]}

    def test_the_other_one_is_told_what_happened(self, world, start, tmp_path, caplog):
        world.tokens.add(OLD, days=5)
        start(path=tmp_path / "a" / "t.json").check()
        start(path=tmp_path / "b" / "t.json").check()
        assert unharmed(world)
        assert "was revoked. Another server with the same token" in caplog.text
        assert "Create a new token with the api scope" in caplog.text

    def test_a_claim_of_another_server_is_respected(self, world, start, clock):
        token = world.tokens.add(OLD, days=5)
        project = world.projects["me/tree"]
        name = f"{rotation.CLAIM_PREFIX}{token.id}-{clock():%Y%m%d}"
        project.refs[name] = project.refs["main"]
        server = start()
        assert server.check() == RETRY_INTERVAL_SECONDS
        assert world.tokens.rotations == []
        assert name in project.refs
        clock.forward(days=1)  # it crashed before it got to the renewal
        server.check()
        assert len(world.tokens.rotations) == 1

    def test_an_empty_repository_is_not_filled_by_a_claim(self, world, start):
        world.tokens.add(OLD, days=5)
        world.projects["me/tree"] = FakeGitlab()
        server = start()
        server.check()
        assert server.token() != OLD
        assert not world.projects["me/tree"].refs

    def test_a_repository_that_refuses_the_branch(
        self, world, start, monkeypatch, caplog
    ):
        world.tokens.add(OLD, days=5)
        project = world.projects["me/tree"]
        handle = project.handle

        def no_branches(method, target, body):
            if method == "POST" and target == "/repository/branches":
                return 403, {"message": "403 Forbidden"}, {}
            return handle(method, target, body)

        monkeypatch.setattr(project, "handle", no_branches)
        server = start()
        server.check()
        assert server.token() != OLD
        assert "without a marker for other servers" in caplog.text

    def test_not_sent_once_the_claim_is_too_old(self, world, start, monkeypatch):
        """Waiting for a turn can take long; another server may be first then."""
        world.tokens.add(OLD, days=5)
        server = start()
        begin, late = server.tokens.begin, [0.0]
        real = time.monotonic

        def begin_and_wait(*args):
            begin(*args)
            late[0] = rotation.CLAIM_VALID_SECONDS + 1

        monkeypatch.setattr(server.tokens, "begin", begin_and_wait)
        monkeypatch.setattr(rotation.time, "monotonic", lambda: real() + late[0])
        server.check()
        assert world.tokens.rotations == []
        assert server.token() == OLD
        assert server.tokens.attempt(OLD) is None  # so the next check may try

    def test_renews_at_a_very_low_request_rate(self, world, start, monkeypatch):
        """Waiting for its own turns does not make a claim too old."""
        world.tokens.add(OLD, days=5)
        waited = [0.0]

        def sleep(seconds):
            waited[0] += seconds

        fake = SimpleNamespace(
            monotonic=lambda: time.monotonic() + waited[0], sleep=sleep
        )
        monkeypatch.setattr(gitlab_throttle, "time", fake)
        monkeypatch.setattr(rotation, "time", fake)
        monkeypatch.setattr(gitlab_throttle, "_GATES", {})
        server = start(config(world, requests_per_second=0.0125))
        server.check()
        assert waited[0] > rotation.CLAIM_VALID_SECONDS
        assert server.token() != OLD
        assert unharmed(world)

    def test_no_claim_around_midnight(self, world, start, clock):
        world.tokens.add(OLD, days=5)
        clock.now = clock.now.replace(hour=23, minute=55)
        server = start()
        assert server.check() == RETRY_INTERVAL_SECONDS
        assert world.tokens.rotations == []
        clock.forward(hours=1)
        server.check()
        assert len(world.tokens.rotations) == 1


def renewed(world, server):
    return server.token() != OLD and world.tokens.active == ["x", server.token()]


class TestTheLastDay:
    def test_renewed_just_before_it_expires(self, world, start, clock):
        world.tokens.add(OLD, days=1)
        clock.now = clock.now.replace(hour=23, minute=55)
        server = start()
        server.check()
        assert renewed(world, server)
        assert unharmed(world)

    def test_a_server_whose_clock_is_ahead_makes_the_same_claim(
        self, world, start, clock, tmp_path
    ):
        world.tokens.add(OLD, days=1)
        world.tokens.on_rotate = no_answer("before")
        clock.now = clock.now.replace(hour=23, minute=59)
        start().check()
        (claim,) = claims(world)
        assert claim.endswith("-20270301")
        # For this one it is the next day already, for GitLab it is not.
        world.tokens.today = lambda: datetime(2027, 3, 1).date()
        clock.forward(minutes=2)
        start(path=tmp_path / "other" / "gitlab-tokens.json").check()
        assert len(world.tokens.rotations) == 1

    @pytest.mark.parametrize("minutes, wait", [(180, 60), (40, 20), (1, 1)])
    def test_the_next_try_is_in_time(self, world, start, clock, minutes, wait):
        world.tokens.add(OLD, days=1)
        clock.now = clock.now.replace(hour=0) + timedelta(days=1, minutes=-minutes)
        world.tokens.on_rotate = no_answer("before")
        server = start()
        assert server.check() == wait * 60
        world.tokens.on_rotate = lambda moment: None
        clock.forward(seconds=wait * 60 - 1)
        server.check()
        assert len(world.tokens.rotations) == 1  # still waiting for the first
        if minutes > wait:
            clock.forward(seconds=1)
            server.check()
            assert renewed(world, server)
            assert unharmed(world)

    def test_gitlab_is_away_until_shortly_before(self, world, start, clock):
        world.tokens.add(OLD, days=1)
        clock.now = clock.now.replace(hour=23, minute=20)
        server = start()
        server.check(renew=False)
        world.gitlab.down = "refuses"
        assert server.check() == 20 * 60
        world.gitlab.down = None
        clock.forward(minutes=20)
        server.check()
        assert renewed(world, server)

    def test_the_daily_check_does_not_come_too_late(self, world, start, clock):
        world.tokens.add(OLD, days=2)
        clock.now = clock.now.replace(hour=23, minute=59)
        rules = {"renew_days_before": 1, "lifetime_days": 90}
        server = start(config(world, token_rotation=rules))
        clock.forward(seconds=server.check())
        assert world.tokens.rotations == []
        server.check()
        assert renewed(world, server)


def no_answer(when):
    def hook(moment):
        if moment == when:
            raise ConnectionResetError

    return hook


class TestInterrupted:
    def test_no_answer_and_nothing_happened(self, world, start, clock):
        world.tokens.add(OLD, days=5)
        world.tokens.on_rotate = no_answer("before")
        server = start()
        assert server.check() == RETRY_INTERVAL_SECONDS
        world.tokens.on_rotate = lambda moment: None
        # It may still be at work there: no second request yet, not even
        # after a restart.
        for again in (server, start()):
            assert again.check() == RETRY_INTERVAL_SECONDS
        assert len(world.tokens.rotations) == 1
        clock.forward(hours=1)
        server.check()
        assert len(world.tokens.rotations) == 2
        assert server.token() in world.tokens.active
        assert claims(world) == []
        assert unharmed(world)

    def test_a_claim_of_yesterday_is_cleaned_up(self, world, start, clock):
        world.tokens.add(OLD, days=5)
        world.tokens.on_rotate = no_answer("before")
        server = start()
        server.check()
        assert len(claims(world)) == 1
        world.tokens.on_rotate = lambda moment: None
        clock.forward(days=1)
        server.check()
        assert server.token() != OLD
        assert claims(world) == []

    def test_the_answer_with_the_new_token_was_lost(self, world, start, clock, caplog):
        world.tokens.add(OLD, days=5)
        world.tokens.on_rotate = no_answer("after")
        start().check()
        for _ in range(3):  # also after the crash that caused it, and later
            start().check()
            clock.forward(days=1)
        assert len(world.tokens.rotations) == 1
        assert unharmed(world)
        assert "A renewal was interrupted" in caplog.text
        assert "Create a new token" in caplog.text
        # What the message asks for solves it.
        world.tokens.add(USER_TOKEN, days=300)
        server = start(config(world, USER_TOKEN))
        server.check()
        assert works(server)

    @pytest.mark.parametrize("answer", [(502, None), (200, {"id": 1}), (302, None)])
    def test_an_answer_that_says_nothing(self, world, start, answer):
        world.tokens.add(OLD, days=5)
        world.tokens.answer_instead = answer
        server = start()
        assert server.check() == RETRY_INTERVAL_SECONDS
        server.check()
        assert len(world.tokens.rotations) == 1

    def test_a_rate_limit_is_no_attempt(self, world, start, path):
        world.tokens.add(OLD, days=5)
        world.tokens.answer_instead = (429, {"message": "429 Too Many Requests"})
        assert start().check() == RETRY_INTERVAL_SECONDS
        assert json.loads(path.read_text())["attempts"] == {}

    def test_gitlab_is_away(self, world, start):
        world.tokens.add(OLD, days=5)
        world.gitlab.down = "refuses"
        server = start()
        assert server.check() == RETRY_INTERVAL_SECONDS
        world.gitlab.down = None
        server.check()
        assert server.token() != OLD

    def test_a_simulated_outage_holds_for_the_renewal_too(
        self, world, start, monkeypatch
    ):
        world.tokens.add(OLD, days=5)

        def outage(service, what, error):
            assert service == "gitlab"
            raise error("simulated")

        monkeypatch.setattr(faults, "gate_sync", outage)
        assert start().check() == RETRY_INTERVAL_SECONDS
        assert not world.gitlab.requests


class TestStorage:
    def test_a_restart_goes_on_with_the_new_token(self, world, start):
        world.tokens.add(OLD, days=5)
        first = start()
        first.check()
        second = start()  # the config still says OLD
        assert second.token() == first.token() != OLD
        assert works(second)
        second.check()
        assert len(world.tokens.rotations) == 1

    def test_not_writable_means_no_renewal(self, world, start, tmp_path, caplog):
        world.tokens.add(OLD, days=5)
        (tmp_path / "file").write_text("")
        server = start(path=tmp_path / "file" / "tokens.json")
        server.check()
        assert world.tokens.rotations == []
        assert works(server)
        assert "is not writable" in caplog.text

    def test_a_full_disk_is_found_before_the_renewal(
        self, world, start, monkeypatch, caplog
    ):
        world.tokens.add(OLD, days=5)
        server = start()

        def full():
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(server.tokens, "_save", full)
        server.check()
        assert world.tokens.rotations == []
        assert claims(world) == []
        assert "No space left on device" in caplog.text

    def test_storage_that_goes_with_the_container(
        self, world, start, monkeypatch, caplog
    ):
        world.tokens.add(OLD, days=5)
        monkeypatch.setattr(gitlab_token, "filesystem_type", lambda folder: "overlay")
        start().check()
        assert world.tokens.rotations == []
        assert "mount a volume" in caplog.text

    def test_an_older_backup_is_put_back(self, world, start, path, clock, caplog):
        world.tokens.add(OLD, days=5)
        start().check()
        backup = path.with_name("backup")
        shutil.copy(path, backup)
        clock.forward(days=340)
        latest = start()
        latest.check()
        assert len(world.tokens.rotations) == 2
        shutil.copy(backup, path)
        restored = start()
        assert restored.token() != latest.token()
        restored.check()
        assert len(world.tokens.rotations) == 2
        assert unharmed(world)
        assert latest.token() in world.tokens.active
        assert "may be an older copy" in caplog.text

    def test_a_lost_data_directory(self, world, start, path):
        world.tokens.add(OLD, days=5)
        start().check()
        path.unlink()
        start().check()
        assert len(world.tokens.rotations) == 1
        assert unharmed(world)

    def test_the_disk_fails_at_the_worst_moment(
        self, world, start, path, monkeypatch, caplog
    ):
        world.tokens.add(OLD, days=5)
        server = start()
        save = server.tokens._save

        def fail():
            raise OSError(5, "Input/output error")

        def after(moment):
            if moment == "after":
                monkeypatch.setattr(server.tokens, "_save", fail)

        world.tokens.on_rotate = after
        server.check()
        new = server.token()
        assert new in world.tokens.active
        assert works(server)
        assert "could NOT be saved" in caplog.text
        assert new not in caplog.text
        assert not server.rotator.save_pending()
        monkeypatch.setattr(server.tokens, "_save", save)
        assert server.rotator.save_pending()
        assert start().token() == new
        assert json.loads(path.read_text())["attempts"] == {}

    @pytest.mark.parametrize("content", ["", "{}", "[1]", '{"version": 2}'])
    def test_a_damaged_file_is_not_overwritten(
        self, world, start, path, content, caplog
    ):
        world.tokens.add(OLD, days=5)
        path.parent.mkdir()
        path.write_text(content)
        server = start()
        assert server.token() == OLD
        server.check()
        assert world.tokens.rotations == []
        assert path.read_text() == content
        assert works(server)
        assert "cannot be read" in caplog.text

    def test_a_link_that_does_not_open(self, world, start, path):
        world.tokens.add(OLD, days=5)
        start().check()
        state = json.loads(path.read_text())
        state["links"] = {k: "AAAA" + v[4:] for k, v in state["links"].items()}
        path.write_text(json.dumps(state))
        server = start()
        assert server.token() == OLD
        with pytest.raises(StateUnreadable):
            server.tokens.check_readable(OLD)
        server.check()
        assert unharmed(world)

    def test_the_type_of_a_filesystem(self):
        assert gitlab_token.filesystem_type("/proc/self") == "proc"
        assert gitlab_token.filesystem_type("/") != ""

    @pytest.mark.parametrize(
        "folder, written",
        [
            ("/srv/tökens", "/srv/tökens"),
            ("/srv/my tokens", r"/srv/my\040tokens"),
            (r"/srv/a\b", r"/srv/a\134b"),
            ("/srv/\udcff", "/srv/\udcff"),  # not UTF-8
        ],
    )
    def test_a_mount_with_a_special_name(self, monkeypatch, folder, written, tmp_path):
        info = tmp_path / "mountinfo"
        info.write_text(
            "1 0 0:1 / / rw - overlay overlay rw\n"
            f"2 1 8:1 / {written} rw - ext4 /dev/sda1 rw\n",
            encoding="utf-8",
            errors="surrogateescape",
        )
        real = open
        monkeypatch.setattr(
            gitlab_token, "open", lambda _, **how: real(info, **how), raising=False
        )
        monkeypatch.setattr(os.path, "realpath", lambda path: path)
        assert gitlab_token.filesystem_type(folder + "/data") == "ext4"
        assert gitlab_token.filesystem_type("/srv") == "overlay"


class TestTheUsersToken:
    def test_a_new_one_in_the_config_goes_first(self, world, start):
        world.tokens.add(OLD, days=5)
        start().check()
        world.tokens.add(USER_TOKEN, days=300)
        server = start(config(world, USER_TOKEN))
        assert server.token() == USER_TOKEN
        server.check()
        assert len(world.tokens.rotations) == 1
        assert works(server)

    def test_and_is_renewed_in_its_turn(self, world, start):
        world.tokens.add(OLD, days=5)
        start().check()
        world.tokens.add(USER_TOKEN, days=5)
        start(config(world, USER_TOKEN)).check()
        server = start(config(world, USER_TOKEN))
        assert server.token() not in (USER_TOKEN, OLD)
        assert works(server)


class TestRights:
    def test_self_rotate_is_enough(self, world, start):
        world.tokens.add(OLD, days=5, scopes=("write_repository", "self_rotate"))
        server = start()
        server.check()
        assert server.token() != OLD

    def test_without_the_right_it_says_so_in_time(self, world, start, caplog):
        world.tokens.add(OLD, days=200, scopes=("write_repository",))
        server = start()
        assert server.check() == CHECK_INTERVAL_SECONDS
        assert world.tokens.rotations == []
        assert "neither the api nor the self_rotate scope" in caplog.text
        assert "me/tree@main" in caplog.text
        caplog.clear()
        server.check()
        assert caplog.text == ""  # once a day is enough

    def test_gitlab_decides_otherwise(self, world, start, caplog, path):
        world.tokens.add(OLD, days=5)
        world.tokens.answer_instead = (403, {"error": "insufficient_scope"})
        server = start()
        server.check()
        assert "does not allow it to renew itself" in caplog.text
        assert server.token() == OLD
        assert claims(world) == []
        assert json.loads(path.read_text())["attempts"] == {}

    def test_another_refusal_is_shown_without_the_token(self, world, start, caplog):
        world.tokens.add(OLD, days=5)
        world.tokens.answer_instead = (400, {"message": f"no rotation of {OLD}"})
        start().check()
        assert "no rotation of ***" in caplog.text
        assert OLD not in caplog.text

    def test_expired(self, world, start, caplog):
        world.tokens.add(OLD, days=0)
        assert start().check() == CHECK_INTERVAL_SECONDS
        assert world.tokens.rotations == []
        assert "it has expired. Create a new token" in caplog.text

    def test_a_token_that_cannot_be_sent_is_not_logged(self, world, start, caplog):
        # requests quotes the header in its error.
        start(config(world, "glpat-with\nnewline")).check()
        assert "InvalidHeader" in caplog.text
        assert "glpat" not in caplog.text

    def test_a_gitlab_without_this_api(self, world, start, caplog, monkeypatch):
        answer: Any = (404, {"error": "404 Not Found"}, {})
        monkeypatch.setattr(world.tokens, "handle", lambda *_: answer)
        start().check()
        assert "GitLab 16.10 or newer" in caplog.text

    def test_a_surprise_does_not_stop_the_server(
        self, world, start, caplog, monkeypatch
    ):
        def surprise(*_, **__):
            raise RuntimeError(OLD)

        server = start()
        monkeypatch.setattr(server.rotator, "_look", surprise)
        assert server.check() == RETRY_INTERVAL_SECONDS
        assert "RuntimeError" in caplog.text
        assert OLD not in caplog.text


class TestClients:
    """The stores that exist already follow, whoever renewed the token."""

    def test_the_tree_store(self, world, start):
        world.tokens.add(OLD, days=5)
        server = start()
        client = GitlabRepository(server.configs[0])
        client.get_branch("main")
        server.check()
        before = world.gitlab.requests["GET"]
        client.get_branch("main")
        assert world.gitlab.requests["GET"] == before + 1  # right at once

    async def test_the_document_store(self, world, start):
        world.tokens.add(OLD, days=5)
        server = start(config(world, repo="me/document", layout="document"))
        client = GitlabRepoMetadataRepository(server.configs[0])
        client.metadata = TGFSMetadata(TGFSDirectory.root_dir())
        try:
            await client.push()
            await asyncio.to_thread(server.check)
            client.metadata.dir.create_dir("new")
            await client.push()
            await client.get()
        finally:
            await client.close()

    async def test_renewed_by_another_server(self, world, start, path, clock):
        world.tokens.add(OLD, days=5)
        here = start(config(world), config(world, repo="me/document"))
        tree = GitlabRepository(here.configs[0])
        document = GitlabRepoMetadataRepository(here.configs[1])
        document.metadata = TGFSMetadata(TGFSDirectory.root_dir())
        await document.push()
        await asyncio.to_thread(tree.get_branch, "main")
        there = Server(path, clock, here.configs[0])
        await asyncio.to_thread(there.check)
        document.metadata.dir.create_dir("new")
        try:
            await document.push()
        finally:
            await document.close()
        await asyncio.to_thread(tree.get_branch, "main")
        assert here.token() == there.token()

    def test_a_request_during_the_renewal_waits_for_it(self, world, start):
        world.tokens.add(OLD, days=5)
        server = start()
        client = GitlabRepository(server.configs[0])
        revoked, go_on = threading.Event(), threading.Event()
        handle = world.tokens.handle

        def slow(method, *rest):
            answer = handle(method, *rest)
            if method == "POST":
                revoked.set()
                go_on.wait(10)
            return answer

        world.tokens.handle = slow
        renewal = threading.Thread(target=server.check)
        renewal.start()
        assert revoked.wait(10)
        threading.Timer(0.3, go_on.set).start()
        assert client.get_branch("main")
        renewal.join(10)

    async def test_a_dead_token_is_still_an_error(self, world, start):
        server = start(config(world, "glpat-unknown"))
        with pytest.raises(GithubException) as error:
            await asyncio.to_thread(
                GitlabRepository(server.configs[0]).get_branch, "main"
            )
        assert error.value.status == 401
        document = GitlabRepoMetadataRepository(server.configs[0])
        with pytest.raises(TechnicalError, match="401"):
            await document.get()
        await document.close()


class TestWorker:
    async def test_it_checks_right_away_and_again(self, world, start, monkeypatch):
        world.tokens.add(OLD, days=5)
        server = start()
        monkeypatch.setattr(rotation, "CHECK_INTERVAL_SECONDS", 0.05)
        worker = GitlabTokenWorker(server.rotator)
        worker.start()
        worker.start()  # no second one
        async with asyncio.timeout(10):
            while world.gitlab.requests["token"] < 6:
                await asyncio.sleep(0.01)
        await worker.stop()
        assert server.token() != OLD
        assert len(world.tokens.rotations) == 1

    async def test_the_first_look_warns_but_renews_nothing(self, world, start, caplog):
        world.tokens.add(OLD, days=5)
        world.tokens.add("glpat-other", days=0)
        server = start(config(world), config(world, "glpat-other", "me/document"))
        await GitlabTokenWorker(server.rotator).first_look()
        assert "it has expired" in caplog.text
        assert world.tokens.rotations == []

    async def test_the_first_look_does_not_hold_up_the_start(
        self, world, start, monkeypatch
    ):
        monkeypatch.setattr(rotation, "FIRST_LOOK_SECONDS", 0.05)
        server = start()
        go_on = threading.Event()
        monkeypatch.setattr(server.rotator, "check", lambda **_: go_on.wait(10))
        began = time.monotonic()
        await GitlabTokenWorker(server.rotator).first_look()
        assert time.monotonic() - began < 5
        go_on.set()

    async def test_a_slow_first_look_holds_no_renewal_up(
        self, world, start, monkeypatch
    ):
        """Nor does it disturb the daily checks when it ends after all."""
        world.tokens.add(OLD, days=5)
        world.tokens.add("glpat-other", days=300)
        monkeypatch.setattr(rotation, "FIRST_LOOK_SECONDS", 0.05)
        server = start(config(world), config(world, "glpat-other", "me/document"))
        look, go_on, ended = server.rotator._look, threading.Event(), threading.Event()
        slow = iter([True])

        def sometimes_slow(*args):
            if "glpat-other" in args and next(slow, False):
                go_on.wait(20)
                ended.set()
            return look(*args)

        monkeypatch.setattr(server.rotator, "_look", sometimes_slow)
        worker = GitlabTokenWorker(server.rotator)
        await worker.first_look()
        assert server.token() == OLD
        worker.start()
        async with asyncio.timeout(10):
            while server.token() == OLD:
                await asyncio.sleep(0.01)
        assert not ended.is_set()
        go_on.set()
        assert await asyncio.to_thread(ended.wait, 10)
        assert worker._task is not None and not worker._task.done()
        await worker.stop()

    async def test_stopping_waits_for_a_renewal(self, world, start):
        world.tokens.add(OLD, days=5)
        revoked, go_on = threading.Event(), threading.Event()

        def slow(moment):
            if moment == "after":
                revoked.set()
                go_on.wait(10)

        world.tokens.on_rotate = slow
        server = start()
        worker = GitlabTokenWorker(server.rotator)
        worker.start()
        assert await asyncio.to_thread(revoked.wait, 10)
        stop = asyncio.create_task(worker.stop())
        await asyncio.sleep(0.1)
        assert not stop.done()
        go_on.set()
        await stop
        assert start().token() in world.tokens.active

    async def test_the_end_of_the_process_waits_for_a_renewal(
        self, world, start, caplog
    ):
        world.tokens.add(OLD, days=5)
        world.tokens.add("glpat-other", days=5)
        revoked, go_on = threading.Event(), threading.Event()

        def slow(moment):
            if moment == "after":
                revoked.set()
                go_on.wait(10)

        world.tokens.on_rotate = slow
        configs = config(world), config(world, "glpat-other", "me/document")
        worker = GitlabTokenWorker(start(*configs).rotator)
        worker.start()
        assert await asyncio.to_thread(revoked.wait, 10)
        worker.admit_no_more()
        # The shutdown gives up on its stop, which goes on.
        late = asyncio.create_task(worker.stop())
        finish = asyncio.create_task(worker.finish())
        await asyncio.sleep(0.1)
        assert not finish.done()
        assert "waiting for the new one" in caplog.text
        go_on.set()
        await asyncio.gather(finish, late)
        server = start(*configs)
        assert server.token(0) in world.tokens.active
        assert server.token(0) != OLD
        # The next token was not begun with any more.
        assert server.token(1) == "glpat-other"

    async def test_stopped_while_the_request_waits_for_its_turn(
        self, world, start, path, monkeypatch
    ):
        world.tokens.add(OLD, days=5)
        waiting, go_on = threading.Event(), threading.Event()
        acquire = gitlab_throttle.GitlabRequestGate.acquire

        def slow(gate, **options):
            if server.rotator.renewing:
                waiting.set()
                go_on.wait(10)
            return acquire(gate, **options)

        monkeypatch.setattr(gitlab_throttle.GitlabRequestGate, "acquire", slow)
        server = start()
        worker = GitlabTokenWorker(server.rotator)
        worker.start()
        assert await asyncio.to_thread(waiting.wait, 10)
        worker.admit_no_more()
        go_on.set()
        await worker.finish()
        assert world.tokens.rotations == []
        # Nothing was sent, so the next start need not wait for an outcome.
        assert json.loads(path.read_text())["attempts"] == {}
        again = start()
        again.check()
        assert again.token() in world.tokens.active
        assert unharmed(world)

    async def test_nothing_to_wait_for_at_the_end(self, world, start, caplog):
        worker = GitlabTokenWorker(start().rotator)
        await worker.finish()
        assert caplog.text == ""

    async def test_no_renewal_once_stopped(self, world, start):
        world.tokens.add(OLD, days=5)
        server = start()
        await GitlabTokenWorker(server.rotator).stop()
        server.check()
        assert world.tokens.rotations == []

    async def test_a_token_that_was_not_saved_is_saved_later(
        self, world, start, monkeypatch
    ):
        monkeypatch.setattr(rotation, "SAVE_RETRY_SECONDS", 0.01)
        rotator = start().rotator
        answers = iter([False, False, True])
        saved = asyncio.Event()
        loop = asyncio.get_running_loop()

        def save():
            done = next(answers, True)
            if done:
                loop.call_soon_threadsafe(saved.set)
            return done

        monkeypatch.setattr(rotator, "check", lambda **_: 60.0)
        monkeypatch.setattr(rotator, "save_pending", save)
        worker = GitlabTokenWorker(rotator)
        worker.start()
        await asyncio.wait_for(saved.wait(), 10)
        await worker.stop()


def test_every_gitlab_store_counts_mirrors_too():
    def meta(kind, **settings):
        data: Any = {"type": kind, kind: settings}
        return MetadataConfig.from_dict(data)

    def gitlab(repo):
        return meta("gitlab_repo", repo=repo, branch="main", access_token="t")

    config = SimpleNamespace(
        filesystems={
            "a": SimpleNamespace(
                metadata_stores=[
                    meta("github_repo", repo="r", commit="c", access_token="t"),
                    gitlab("a/mirror"),
                ]
            ),
            "b": SimpleNamespace(metadata_stores=[gitlab("b/primary")]),
        }
    )
    rotator = GitlabTokenRotator.from_config(config)  # type: ignore[arg-type]
    assert [c.repo for c in rotator._configs] == ["a/mirror", "b/primary"]


def test_a_rotate_request_is_sent_once(world, start, monkeypatch):
    """Nothing below us repeats it: no retries and no redirects."""
    sent = []
    request = requests.Session.request

    def spy(self, method, url, **settings):
        assert self.get_adapter(url).max_retries.total == 0
        sent.append((method, settings["allow_redirects"]))
        return request(self, method, url, **settings)

    monkeypatch.setattr(requests.Session, "request", spy)
    world.tokens.add(OLD, days=5)
    start().check()
    assert ("POST", False) in sent
    assert not any(redirects for _, redirects in sent)
