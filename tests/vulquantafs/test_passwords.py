import io
import logging
import threading
from types import SimpleNamespace

import pytest
from argon2 import PasswordHasher, Type

from vulquantafs import passwords
from vulquantafs.auth import basic
from vulquantafs.config import UserConfig
from vulquantafs.errors.vulquantafs import LoginFailed

QUICK = PasswordHasher(time_cost=1, memory_cost=64, parallelism=1)
SECRET = "correct horse"


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(passwords, "_hasher", QUICK)
    monkeypatch.setattr(passwords, "_decoy", None)
    monkeypatch.setattr(passwords, "_known_good", {})


def users(**stored):
    return {name: UserConfig(value, False) for name, value in stored.items()}


def count_hashing(mocker, monkeypatch):
    spy = mocker.Mock(wraps=QUICK)
    monkeypatch.setattr(passwords, "_hasher", spy)
    return spy.verify


class TestHash:
    def test_uses_the_recommended_argon2id_parameters_and_a_random_salt(self):
        from argon2 import extract_parameters

        one = passwords.hash_password(SECRET)
        parameters = extract_parameters(one)

        assert parameters.type is Type.ID
        assert (
            parameters.time_cost,
            parameters.memory_cost,
            parameters.parallelism,
        ) == (
            passwords.TIME_COST,
            passwords.MEMORY_COST_MIB * 1024,
            passwords.PARALLELISM,
        )
        assert one != passwords.hash_password(SECRET)
        assert SECRET not in one

    def test_verifies_only_the_right_password(self):
        stored = passwords.hash_password(SECRET, QUICK)

        assert passwords.verify(stored, SECRET)
        assert not passwords.verify(stored, "wrong")
        assert not passwords.verify(stored, stored)  # the hash is no password

    def test_the_parameters_come_from_the_stored_hash(self):
        other = PasswordHasher(time_cost=2, memory_cost=128, parallelism=2)
        assert passwords.verify(passwords.hash_password(SECRET, other), SECRET)

    def test_a_right_password_is_calculated_once(self, mocker, monkeypatch):
        stored = passwords.hash_password(SECRET, QUICK)
        verify = count_hashing(mocker, monkeypatch)

        assert passwords.verify(stored, SECRET)
        assert passwords.verify(stored, SECRET)
        assert verify.call_count == 1
        assert not passwords.verify(stored, "wrong")
        assert verify.call_count == 2
        assert SECRET not in repr(passwords._known_good)

    @pytest.mark.parametrize("password", ["", "pässwörd", "\udc80"])
    def test_unusual_input_is_simply_wrong(self, password):
        assert not passwords.verify(passwords.hash_password(SECRET, QUICK), password)
        assert not passwords.verify(SECRET, password)


class TestPlaintext:
    def test_keeps_working(self):
        assert passwords.verify("pässwörd", "pässwörd")
        assert not passwords.verify("secret", "Secret")

    def test_a_number_in_the_yaml_never_matches(self):
        assert not passwords.verify(1234, "1234")

    def test_the_warning_names_users_and_never_a_password(self, caplog):
        mixed = users(alice=SECRET, bob=passwords.hash_password("x", QUICK))

        passwords.warn_about_plaintext(mixed)

        assert "'alice'" in caplog.text and "bob" not in caplog.text
        assert SECRET not in caplog.text

    def test_a_number_as_the_password_is_explained(self, caplog):
        passwords.warn_about_plaintext(users(alice=987654))

        assert "'alice' cannot log in" in caplog.text
        assert "987654" not in caplog.text

    def test_no_warning_when_everything_is_hashed(self, caplog):
        passwords.warn_about_plaintext(users(a=passwords.hash_password("x", QUICK)))
        assert not caplog.records


class TestUnknownUser:
    def test_takes_a_calculation_too(self, mocker, monkeypatch):
        known = users(alice=passwords.hash_password(SECRET, QUICK))
        verify = count_hashing(mocker, monkeypatch)

        assert not passwords.verify_user(known, "nobody", SECRET)
        assert verify.call_count == 1

    def test_not_when_no_user_has_a_hash(self, mocker, monkeypatch):
        verify = count_hashing(mocker, monkeypatch)
        assert not passwords.verify_user(users(alice=SECRET), "nobody", SECRET)
        assert verify.call_count == 0


class TestConfig:
    def test_accepts_a_hash(self):
        stored = passwords.hash_password(SECRET, QUICK)
        assert UserConfig.from_dict({"password": stored}).password == stored

    @pytest.mark.parametrize(
        "stored",
        [
            "$argon2id$v=19$m=65536,t=3",
            "$argon2id$",
            "$argon2id$v=19$m=65536,t=3,p=4$$",
            "$argon2id$v=19$m=65536,t=3,p=4$c2FsdHNhbHQ$not+base64!",
            "$argon2id$v=19$m=65536,t=3,p=4$c2FsdA$aGFzaGhhc2hoYXNo",
            "$argon2id$v=19$m=8,t=3,p=4$c2FsdHNhbHQ$aGFzaGhhc2hoYXNo",
            PasswordHasher(1, 64, 1, type=Type.I).hash("x"),
        ],
    )
    def test_refuses_a_hash_that_can_never_match(self, stored):
        with pytest.raises(ValueError, match="password is an?|password is not") as ex:
            UserConfig.from_dict({"password": stored})
        assert stored not in str(ex.value)

    @pytest.mark.parametrize("field", [-2, -1])
    @pytest.mark.parametrize("change", ["padding", "spare bits"])
    def test_refuses_base64_that_argon2_cannot_read(self, field, change):
        parts = passwords.hash_password(SECRET, QUICK).split("$")
        if change == "padding":
            parts[field] += "="
        else:  # the last character holds bits that have to be zero
            parts[field] = parts[field][:-1] + chr(ord(parts[field][-1]) + 1)
        stored = "$".join(parts)

        assert not passwords.verify(stored, SECRET)
        with pytest.raises(ValueError, match="not a complete"):
            UserConfig.from_dict({"password": stored})

    def test_plain_text_that_only_looks_like_one_keeps_working(self):
        stored = UserConfig.from_dict({"password": "$argon2-example"}).password
        assert passwords.verify(stored, "$argon2-example")


class TestAuthenticate:
    @pytest.fixture
    def configured(self, monkeypatch):
        def set_users(found):
            monkeypatch.setattr(
                basic,
                "config",
                SimpleNamespace(vulquantafs=SimpleNamespace(users=found)),
            )

        return set_users

    async def test_a_hash_is_calculated_in_a_thread(self, configured):
        configured(users(alice=passwords.hash_password(SECRET, QUICK)))
        seen = []

        def check(username, password):
            seen.append(threading.current_thread() is threading.main_thread())
            return basic.authenticate(username, password)

        first = await basic.without_blocking(check, "alice", SECRET)
        again = await basic.without_blocking(check, "alice", SECRET)

        assert first.username == again.username == "alice"
        assert seen == [False, True]

    async def test_failures_come_through_without_the_password(self, configured, caplog):
        caplog.set_level(logging.DEBUG)
        configured(users(alice=passwords.hash_password(SECRET, QUICK)))

        with pytest.raises(LoginFailed) as ex:
            await basic.without_blocking(basic.authenticate, "alice", "my-typo")
        assert "my-typo" not in str(ex.value) + caplog.text


class TestCommand:
    def run(self, monkeypatch, capsys, arguments, typed=""):
        monkeypatch.setattr("sys.stdin", io.StringIO(typed))
        passwords.main(
            [*arguments, "--memory-mib", "1", "--time-cost", "1", "--parallelism", "1"]
        )
        return capsys.readouterr().out

    def test_hashes_a_password_from_standard_input(self, monkeypatch, capsys):
        out = self.run(monkeypatch, capsys, [], "it's: a #test\n")
        import yaml

        stored = yaml.safe_load(out)["password"]
        assert passwords.verify(stored, "it's: a #test")

    def test_refuses_an_empty_password(self, monkeypatch, capsys):
        with pytest.raises(SystemExit):
            self.run(monkeypatch, capsys, [], "\n")

    def test_shows_the_new_lines_for_a_config(self, monkeypatch, capsys):
        import yaml

        found = users(alice=SECRET, bob=passwords.hash_password("x", QUICK), carol=12)
        monkeypatch.setattr(
            "vulquantafs.config.get_config",
            lambda: SimpleNamespace(vulquantafs=SimpleNamespace(users=found)),
        )
        out = self.run(monkeypatch, capsys, ["--from-config"])

        assert SECRET not in out and "bob" not in out and "carol: has no" in out
        block = out.split("\n\n")[1]
        assert passwords.verify(yaml.safe_load(block)["alice"]["password"], SECRET)

    @pytest.mark.parametrize("name", ["on", "a: b", "it's", "007", "# x", "José", "*"])
    def test_the_new_line_keeps_the_username(self, monkeypatch, capsys, name):
        import yaml

        monkeypatch.setattr(
            "vulquantafs.config.get_config",
            lambda: SimpleNamespace(
                vulquantafs=SimpleNamespace(users=users(**{name: SECRET}))
            ),
        )
        out = self.run(monkeypatch, capsys, ["--from-config"])

        assert list(yaml.safe_load(out.split("\n\n")[1])) == [name]
