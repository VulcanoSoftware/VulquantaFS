import asyncio
import contextlib

import pytest

from vulquantafs.app.sftp.login_limit import LoginLimiter, address_key
from vulquantafs.config import SFTPConfig, SFTPRateLimitConfig

HOME, EVIL = "192.0.2.1", "203.0.113.9"


class Time:
    def __init__(self):
        self.now = 1000.0
        self.slept = []

    async def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds
        await asyncio.sleep(0)


@pytest.fixture
def time():
    return Time()


@pytest.fixture
def limiter(time):
    def build(**settings):
        defaults = {"max_attempts_per_ip": 6, "max_attempts_per_user": 4}
        return LoginLimiter(
            SFTPRateLimitConfig.from_dict({**defaults, **settings}),
            clock=lambda: time.now,
            sleep=time.sleep,
        )

    return build


async def attempt(limiter, address, username, right=False):
    """``None`` when refused without a look at the password."""
    async with limiter.attempt(address, username) as found:
        if found is None:
            return None
        found.succeeded = right
    if right:
        limiter.logged_in(address, username)
    return right


async def test_every_failure_makes_the_next_attempt_wait_longer(limiter, time):
    limit = limiter(max_attempts_per_ip=20, max_attempts_per_user=20, max_backoff_s=5)
    for _ in range(6):
        await attempt(limit, EVIL, "alice")

    assert time.slept == [1, 2, 4, 5, 5]


async def test_a_right_password_never_waits(limiter, time):
    limit = limiter()
    for _ in range(50):
        assert await attempt(limit, HOME, "alice", right=True)
    assert time.slept == []


async def test_an_address_cannot_get_around_it_with_other_usernames(limiter):
    limit = limiter()
    results = [await attempt(limit, EVIL, f"user{i}") for i in range(8)]
    assert results == [False] * 6 + [None] * 2


async def test_a_username_is_limited_over_all_addresses(limiter):
    limit = limiter()
    results = [await attempt(limit, f"203.0.113.{i}", "alice") for i in range(6)]
    assert results == [False] * 4 + [None] * 2
    assert await attempt(limit, "203.0.113.99", "bob", right=True)


async def test_the_owner_still_gets_in_from_a_known_address(limiter, time):
    limit = limiter()
    await attempt(limit, HOME, "alice", right=True)
    for i in range(6):
        await attempt(limit, f"203.0.113.{i}", "alice")
    time.slept.clear()

    assert await attempt(limit, HOME, "alice", right=True)
    assert time.slept == []
    assert await attempt(limit, "203.0.113.50", "alice", right=True) is None


async def test_the_lockout_ends(limiter, time):
    limit = limiter(lockout_s=60)
    for _ in range(4):
        await attempt(limit, EVIL, "alice")
    assert await attempt(limit, EVIL, "alice", right=True) is None

    time.now += 59
    assert await attempt(limit, EVIL, "alice", right=True) is None
    time.now += 2
    assert await attempt(limit, EVIL, "alice", right=True)


async def test_old_failures_are_forgotten(limiter, time):
    limit = limiter(forget_failures_after_s=100)
    for _ in range(3):
        await attempt(limit, EVIL, "alice")
    time.now += 101
    time.slept.clear()

    assert await attempt(limit, EVIL, "alice") is False
    assert time.slept == []


async def test_failures_that_expire_during_the_check_do_not_count(limiter, time):
    limit = limiter(
        max_attempts_per_ip=2, initial_backoff_s=0, forget_failures_after_s=100
    )
    await attempt(limit, EVIL, "alice")
    time.now += 99
    async with limit.attempt(EVIL, "alice") as slow:
        assert slow is not None
        time.now += 2

    assert await attempt(limit, EVIL, "alice", right=True)


async def test_success_takes_back_the_own_failures(limiter, time):
    limit = limiter()
    for _ in range(3):
        await attempt(limit, HOME, "alice")
    assert await attempt(limit, HOME, "alice", right=True)
    time.slept.clear()

    for _ in range(3):
        assert await attempt(limit, HOME, "alice") is False
    assert time.slept == [1, 2]


async def test_an_own_account_does_not_wipe_out_guesses_at_others(limiter):
    limit = limiter()
    for i in range(5):
        await attempt(limit, EVIL, f"victim{i}")
        await attempt(limit, EVIL, "mallory", right=True)
    await attempt(limit, EVIL, "victim5")

    assert await attempt(limit, EVIL, "victim6") is None


async def test_attempts_at_the_same_time_get_no_extra_guesses():
    limit = LoginLimiter(
        SFTPRateLimitConfig(max_attempts_per_ip=5, initial_backoff_s=0, max_backoff_s=0)
    )
    checking = most = guesses = 0

    async def guess(i):
        nonlocal checking, most, guesses
        async with limit.attempt(EVIL, f"user{i}") as found:
            if found is None:
                return
            guesses += 1
            checking += 1
            most = max(most, checking)
            await asyncio.sleep(0.01)
            checking -= 1

    await asyncio.gather(*(guess(i) for i in range(100)))
    assert guesses == 5
    assert most <= 5


async def test_many_right_logins_at_the_same_time_all_succeed(limiter):
    limit = limiter()
    found = await asyncio.gather(
        *(attempt(limit, HOME, "alice", right=True) for _ in range(40))
    )
    assert all(found)


async def test_hanging_up_during_the_check_counts_as_a_failure(limiter):
    limit = limiter(max_attempts_per_ip=1)

    async def hang():
        async with limit.attempt(EVIL, "alice"):
            await asyncio.sleep(60)

    task = asyncio.create_task(hang())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await attempt(limit, EVIL, "bob") is None


async def test_the_memory_it_uses_is_bounded(limiter):
    limit = limiter(max_tracked=50)
    for i in range(6):
        await attempt(limit, EVIL, f"x{i}")  # locked: outlives the flood below
    for i in range(300):
        await attempt(limit, f"198.51.{i // 250}.{i % 250}", f"{i}" + "n" * 10**4)
        await attempt(limit, f"10.0.{i // 250}.{i % 250}", f"u{i}", right=True)

    assert len(limit._addresses) <= 50
    assert len(limit._users) <= 50
    assert len(limit._known) <= 50
    assert max(map(len, limit._users._records)) <= 128
    assert await attempt(limit, EVIL, "y") is None


async def test_many_at_once_are_all_checked_and_the_bound_returns(limiter):
    limit = limiter(max_tracked=5)
    async with contextlib.AsyncExitStack() as stack:
        for i in range(20):
            tried = limit.attempt(f"198.51.100.{i}", f"u{i}")
            assert await stack.enter_async_context(tried) is not None

    assert len(limit._addresses) <= 5
    assert len(limit._users) <= 5


async def test_successes_leave_nothing_behind(limiter):
    limit = limiter()
    await attempt(limit, HOME, "alice")
    await attempt(limit, HOME, "alice", right=True)
    assert len(limit._addresses) == len(limit._users) == 0


@pytest.mark.parametrize(
    "off", [{"enabled": False}, {"max_attempts_per_ip": 0, "max_attempts_per_user": 0}]
)
async def test_it_can_be_switched_off(limiter, time, off):
    limit = limiter(**off)
    for _ in range(50):
        assert await attempt(limit, EVIL, "alice") is False
    assert time.slept == []


async def test_the_lockout_is_logged_once(limiter, caplog):
    limit = limiter()
    for _ in range(10):
        await attempt(limit, EVIL, "al\nice")
    lines = [r.getMessage() for r in caplog.records]
    assert len(lines) == 1
    assert "the username 'al\\nice'" in lines[0]


def test_address_key():
    assert address_key("2001:db8:1:2::5") == address_key("2001:db8:1:2:ffff::1")
    assert address_key("2001:db8:1:2::5") != address_key("2001:db8:1:3::5")
    assert address_key("::ffff:192.0.2.1") == "192.0.2.1"
    assert address_key("fe80::1%eth0") == "fe80::/64"
    assert address_key("") == ""


class TestConfig:
    def test_is_on_for_a_config_without_it(self):
        assert SFTPConfig.from_dict({}).rate_limit == SFTPRateLimitConfig()
        assert SFTPConfig.from_dict({}).rate_limit.enabled

    def test_false_is_short_for_off(self):
        assert not SFTPConfig.from_dict({"rate_limit": False}).rate_limit.enabled

    @pytest.mark.parametrize(
        "settings",
        [
            [],
            {"max_atempts": 3},
            {"enabled": "yes"},
            {"max_attempts_per_ip": 1.5},
            {"max_attempts_per_ip": True},
            {"lockout_s": -1},
            {"lockout_s": float("nan")},
            {"max_tracked": 0},
            {"initial_backoff_s": 10, "max_backoff_s": 5},
        ],
    )
    def test_refuses_nonsense(self, settings):
        with pytest.raises(ValueError, match="sftp.rate_limit"):
            SFTPRateLimitConfig.from_dict(settings)
