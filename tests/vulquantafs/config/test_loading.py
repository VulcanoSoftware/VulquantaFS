"""What people type wrong in config.yaml, and what the server makes of it."""

import pytest

from vulquantafs.config import DiscordConfig, TGFSConfig, _load_config

APP = {
    "users": {},
    "jwt": {"secret": "jwt_secret", "algorithm": "HS256", "life": 3600},
    "server": {"host": "0.0.0.0", "port": 8080},
}


@pytest.mark.parametrize("text", ["", "# nothing yet\n", "- a\n- b\n", "hello"])
def test_an_empty_file_is_explained(tmp_path, text):
    path = tmp_path / "config.yaml"
    path.write_text(text)
    with pytest.raises(ValueError, match="empty or not a VulquantaFS config"):
        _load_config(str(path))


def test_the_file_is_read_as_utf8(tmp_path, mocker):
    path = tmp_path / "config.yaml"
    path.write_bytes('name: "pässwörd"\n'.encode())
    from_dict = mocker.patch("vulquantafs.config.Config.from_dict")
    mocker.patch("locale.getpreferredencoding", return_value="cp1252")
    _load_config(str(path))
    from_dict.assert_called_once_with({"name": "pässwörd"})


@pytest.mark.parametrize("block", ["users", "jwt", "server"])
def test_a_missing_block_is_named(block):
    with pytest.raises(ValueError, match=f"vulquantafs.{block} is missing"):
        TGFSConfig.from_dict({k: v for k, v in APP.items() if k != block})


def test_a_username_of_digits_can_log_in():
    config = TGFSConfig.from_dict({**APP, "users": {1234: {"password": "secret"}}})
    assert list(config.users) == ["1234"]


def test_the_same_username_with_and_without_quotes():
    users = {"1234": {"password": "a"}, 1234: {"password": "b"}}
    with pytest.raises(ValueError, match="1234 twice"):
        TGFSConfig.from_dict({**APP, "users": users})


@pytest.mark.parametrize("seconds", [-1, float("nan"), float("inf")])
def test_discord_retry_interval(seconds):
    with pytest.raises(ValueError, match="upload_retry_interval"):
        DiscordConfig.from_dict({"bot_tokens": ["t"], "upload_retry_interval": seconds})
