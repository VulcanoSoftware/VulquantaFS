"""Stores and file systems: the current config layout, the tgfs layout
translated on load, and the validation between the two."""

import logging

import pytest

from vulquantafs.config import (
    Config,
    FilesystemConfig,
    GitlabRepoConfig,
    MetadataConfig,
    MetadataPushConfig,
    MetadataType,
    StoreConfig,
)

TELEGRAM = {
    "api_id": 12345,
    "api_hash": "hash123",
    "bot": {"token": "bot_token", "session_file": "bot.session"},
}
APP = {
    "users": {},
    "jwt": {"secret": "jwt_secret", "algorithm": "HS256", "life": 3600},
    "server": {"host": "0.0.0.0", "port": 8080},
}


def current_layout(**overrides):
    data = {
        "backends": {"telegram": dict(TELEGRAM)},
        "stores": {
            "tg-main": {"backend": "telegram", "channel": "-1001"},
            "tg-spare": {"backend": "telegram", "channel": "-1002"},
        },
        "filesystems": {
            "media": {
                "primary": "tg-main",
                "mirrors": ["tg-spare"],
                "metadata": {"type": "pinned_message"},
            },
        },
        "vulquantafs": dict(APP),
    }
    data.update(overrides)
    return data


class TestStoreConfig:
    def test_from_dict(self):
        store = StoreConfig.from_dict("main", {"backend": "telegram", "channel": -1001})
        assert store.backend == "telegram"
        assert store.channel == "-1001"
        assert store.key == "tg:-1001"

    def test_backend_defaults_to_telegram(self):
        assert StoreConfig.from_dict("main", {"channel": "x"}).backend == "telegram"

    def test_unknown_backend_rejected(self):
        with pytest.raises(ValueError, match="unknown backend"):
            StoreConfig.from_dict("main", {"backend": "carrier-pigeon", "channel": "x"})

    def test_discord_store(self):
        store = StoreConfig.from_dict("main", {"backend": "discord", "channel": 1234})
        assert store.key == "dc:1234"

    def test_channel_required(self):
        with pytest.raises(ValueError, match="channel"):
            StoreConfig.from_dict("main", {"backend": "telegram"})


class TestFilesystemConfig:
    def test_defaults(self):
        fs = FilesystemConfig.from_dict("media", {"primary": "tg-main"})
        assert fs.mirrors == []
        assert fs.mode == "auto"
        assert fs.sync == "inline"
        assert fs.strict is False
        assert fs.read_preference == []
        assert fs.metadata.type == MetadataType.PINNED_MESSAGE
        assert fs.metadata.name == "media"
        assert fs.store_names == ["tg-main"]

    def test_github_metadata(self):
        fs = FilesystemConfig.from_dict(
            "media",
            {
                "primary": "tg-main",
                "metadata": {
                    "type": "github_repo",
                    "github_repo": {
                        "repo": "o/r",
                        "commit": "master",
                        "access_token": "t",
                    },
                },
            },
        )
        assert fs.metadata.type == MetadataType.GITHUB_REPO
        assert fs.metadata.github_repo is not None
        assert fs.metadata.github_repo.repo == "o/r"

    def test_github_metadata_squash_history(self):
        fs = FilesystemConfig.from_dict(
            "media",
            {
                "primary": "tg-main",
                "metadata": {
                    "type": "github_repo",
                    "github_repo": {
                        "repo": "o/r",
                        "commit": "master",
                        "access_token": "t",
                        "squash_history_max_commits": 250,
                    },
                },
            },
        )
        assert fs.metadata.github_repo is not None
        assert fs.metadata.github_repo.squash_history_max_commits == 250

    def test_primary_required(self):
        with pytest.raises(ValueError, match="primary"):
            FilesystemConfig.from_dict("media", {})

    def test_primary_cannot_be_a_mirror(self):
        with pytest.raises(ValueError, match="own mirror"):
            FilesystemConfig.from_dict("media", {"primary": "a", "mirrors": ["a"]})

    def test_duplicate_mirror_rejected(self):
        with pytest.raises(ValueError, match="duplicate"):
            FilesystemConfig.from_dict("media", {"primary": "a", "mirrors": ["b", "b"]})

    def test_bad_mode_rejected(self):
        with pytest.raises(ValueError, match="mode"):
            FilesystemConfig.from_dict("media", {"primary": "a", "mode": "raid5"})

    def test_bad_sync_rejected(self):
        with pytest.raises(ValueError, match="sync"):
            FilesystemConfig.from_dict("media", {"primary": "a", "sync": "later"})

    def test_strict_requires_inline(self):
        with pytest.raises(ValueError, match="inline"):
            FilesystemConfig.from_dict(
                "media", {"primary": "a", "strict": True, "sync": "background"}
            )

    def test_background_sync_is_accepted(self):
        fs = FilesystemConfig.from_dict("media", {"primary": "a", "sync": "background"})
        assert fs.sync == "background"
        assert fs.sync_is_default is False

    def test_tee_sync_is_accepted(self):
        fs = FilesystemConfig.from_dict("media", {"primary": "a", "sync": "tee"})
        assert fs.sync == "tee"
        assert fs.sync_is_default is False

    def test_strict_refuses_tee(self):
        with pytest.raises(ValueError, match="inline"):
            FilesystemConfig.from_dict(
                "media", {"primary": "a", "strict": True, "sync": "tee"}
            )

    def test_write_back_refuses_tee(self):
        with pytest.raises(ValueError, match="write_ack: cache"):
            FilesystemConfig.from_dict(
                "media", {"primary": "a", "sync": "tee", "write_ack": "cache"}
            )


class TestDerivedSync:
    """Left out, ``sync`` follows the mirrors: background when one re-uploads."""

    @staticmethod
    def stores(**backends: str):
        return {
            name: StoreConfig.from_dict(name, {"backend": backend, "channel": "1"})
            for name, backend in backends.items()
        }

    @staticmethod
    def fs(**data):
        return FilesystemConfig.from_dict("media", {"primary": "main", **data})

    def test_no_mirrors_stays_inline(self):
        fs = self.fs()
        fs.derive_sync(self.stores(main="telegram"))
        assert fs.sync == "inline"

    def test_telegram_forwarding_stays_inline(self):
        fs = self.fs(mirrors=["spare"])
        fs.derive_sync(self.stores(main="telegram", spare="telegram"))
        assert fs.sync == "inline"

    def test_discord_mirror_of_telegram_goes_background(self):
        fs = self.fs(mirrors=["spare", "dc"])
        fs.derive_sync(self.stores(main="telegram", spare="telegram", dc="discord"))
        assert fs.sync == "background"

    def test_telegram_mirror_of_discord_goes_background(self):
        fs = self.fs(mirrors=["tg"])
        fs.derive_sync(self.stores(main="discord", tg="telegram"))
        assert fs.sync == "background"

    def test_discord_to_discord_goes_background(self):
        fs = self.fs(mirrors=["dc2"])
        fs.derive_sync(self.stores(main="discord", dc2="discord"))
        assert fs.sync == "background"

    def test_reupload_mode_goes_background(self):
        fs = self.fs(mirrors=["spare"], mode="reupload")
        fs.derive_sync(self.stores(main="telegram", spare="telegram"))
        assert fs.sync == "background"

    def test_explicit_inline_is_kept(self):
        fs = self.fs(mirrors=["dc"], sync="inline")
        fs.derive_sync(self.stores(main="telegram", dc="discord"))
        assert fs.sync == "inline"

    def test_strict_keeps_inline(self):
        fs = self.fs(mirrors=["dc"], strict=True)
        fs.derive_sync(self.stores(main="telegram", dc="discord"))
        assert fs.sync == "inline"

    def test_applied_when_the_config_loads(self):
        data = current_layout()
        data["backends"]["discord"] = {"bot_tokens": ["t"]}
        data["stores"]["dc"] = {"backend": "discord", "channel": "1"}
        data["filesystems"]["media"]["mirrors"].append("dc")
        assert Config.from_dict(data).filesystems["media"].sync == "background"
        data["filesystems"]["media"]["mirrors"].remove("dc")
        assert Config.from_dict(data).filesystems["media"].sync == "inline"


class TestWritesWaitForMirrorsWarning:
    """An explicit ``inline`` (or ``strict``) over a re-uploading mirror is
    legal but keeps every upload waiting; the loader says so once."""

    stores = staticmethod(TestDerivedSync.stores)
    fs = staticmethod(TestDerivedSync.fs)

    def warnings(self, caplog) -> list[str]:
        return [
            r.getMessage()
            for r in caplog.records
            if r.levelno == logging.WARNING and r.name == "vulquantafs.config"
        ]

    def test_explicit_inline_over_discord_mirror_warns(self, caplog):
        fs = self.fs(mirrors=["dc"], sync="inline")
        with caplog.at_level(logging.WARNING):
            fs.warn_if_writes_wait_for_mirrors(
                self.stores(main="telegram", dc="discord")
            )
        (message,) = self.warnings(caplog)
        assert "filesystems.media" in message
        assert "'sync: inline'" in message
        assert "'dc'" in message
        assert "sync: background" in message

    def test_tee_over_discord_mirror_is_an_info_not_a_warning(self, caplog):
        fs = self.fs(mirrors=["dc"], sync="tee")
        with caplog.at_level(logging.INFO):
            fs.warn_if_writes_wait_for_mirrors(
                self.stores(main="telegram", dc="discord")
            )
        assert self.warnings(caplog) == []
        infos = [
            r.getMessage()
            for r in caplog.records
            if r.levelno == logging.INFO and r.name == "vulquantafs.config"
        ]
        (message,) = infos
        assert "'sync: tee'" in message and "'dc'" in message

    def test_strict_over_discord_mirror_names_strict(self, caplog):
        fs = self.fs(mirrors=["dc"], strict=True)
        with caplog.at_level(logging.WARNING):
            fs.warn_if_writes_wait_for_mirrors(
                self.stores(main="telegram", dc="discord")
            )
        (message,) = self.warnings(caplog)
        assert "'strict: true'" in message
        assert "drop 'strict: true'" in message

    def test_only_the_reuploading_mirrors_are_named(self, caplog):
        fs = self.fs(mirrors=["spare", "dc"], sync="inline")
        with caplog.at_level(logging.WARNING):
            fs.warn_if_writes_wait_for_mirrors(
                self.stores(main="telegram", spare="telegram", dc="discord")
            )
        (message,) = self.warnings(caplog)
        assert "'dc'" in message
        assert "'spare'" not in message

    def test_reupload_mode_names_every_mirror(self, caplog):
        fs = self.fs(mirrors=["spare"], mode="reupload", sync="inline")
        with caplog.at_level(logging.WARNING):
            fs.warn_if_writes_wait_for_mirrors(
                self.stores(main="telegram", spare="telegram")
            )
        (message,) = self.warnings(caplog)
        assert "'spare'" in message

    def test_background_is_silent(self, caplog):
        fs = self.fs(mirrors=["dc"], sync="background")
        with caplog.at_level(logging.WARNING):
            fs.warn_if_writes_wait_for_mirrors(
                self.stores(main="telegram", dc="discord")
            )
        assert self.warnings(caplog) == []

    def test_telegram_forwarding_is_silent(self, caplog):
        fs = self.fs(mirrors=["spare"], sync="inline", strict=True)
        with caplog.at_level(logging.WARNING):
            fs.warn_if_writes_wait_for_mirrors(
                self.stores(main="telegram", spare="telegram")
            )
        assert self.warnings(caplog) == []

    def test_derived_default_is_silent(self, caplog):
        fs = self.fs(mirrors=["dc"])
        stores = self.stores(main="telegram", dc="discord")
        fs.derive_sync(stores)
        with caplog.at_level(logging.WARNING):
            fs.warn_if_writes_wait_for_mirrors(stores)
        assert self.warnings(caplog) == []

    def test_emitted_when_the_config_loads(self, caplog):
        data = current_layout()
        data["backends"]["discord"] = {"bot_tokens": ["t"]}
        data["stores"]["dc"] = {"backend": "discord", "channel": "1"}
        data["filesystems"]["media"]["mirrors"].append("dc")
        data["filesystems"]["media"]["sync"] = "inline"
        data["filesystems"]["media"]["strict"] = True
        with caplog.at_level(logging.WARNING):
            Config.from_dict(data)
        assert any("'strict: true'" in m for m in self.warnings(caplog))


class TestCurrentLayout:
    def test_stores_and_filesystems(self):
        config = Config.from_dict(current_layout())

        assert set(config.stores) == {"tg-main", "tg-spare"}
        assert config.stores["tg-main"].key == "tg:-1001"
        fs = config.filesystems["media"]
        assert fs.primary == "tg-main"
        assert fs.mirrors == ["tg-spare"]
        assert fs.metadata.name == "media"
        assert config.telegram.api_id == 12345
        assert config.telegram.private_file_channel == []
        assert config.uses_backend == {"telegram": True, "discord": False}

    def test_lookups(self):
        config = Config.from_dict(current_layout())

        assert config.filesystem_for_store("tg-main").name == "media"  # type: ignore[union-attr]
        assert config.filesystem_for_store("tg-spare") is None
        assert config.filesystem_for_channel("telegram", "-1001").name == "media"  # type: ignore[union-attr]
        assert config.filesystem_for_channel("telegram", "-1002") is None
        assert config.filesystem_for_channel("discord", "-1001") is None

    def test_top_level_telegram_block_is_accepted(self):
        data = current_layout()
        data["telegram"] = data.pop("backends")["telegram"]
        config = Config.from_dict(data)
        assert config.telegram.api_id == 12345

    def test_unknown_store_rejected(self):
        data = current_layout()
        data["filesystems"]["media"]["mirrors"] = ["nope"]
        with pytest.raises(ValueError, match="unknown store 'nope'"):
            Config.from_dict(data)

    def test_read_preference_must_name_a_store_of_the_filesystem(self):
        data = current_layout()
        data["stores"]["other"] = {"backend": "telegram", "channel": "-1003"}
        data["filesystems"]["media"]["read_preference"] = ["other"]
        with pytest.raises(ValueError, match="read_preference"):
            Config.from_dict(data)

    def test_one_primary_per_store(self):
        data = current_layout()
        data["filesystems"]["notes"] = {"primary": "tg-main"}
        with pytest.raises(ValueError, match="already the primary"):
            Config.from_dict(data)

    def test_primary_of_one_cannot_mirror_another_by_default(self):
        data = current_layout()
        data["filesystems"]["notes"] = {"primary": "tg-spare", "mirrors": ["tg-main"]}
        with pytest.raises(ValueError, match="allow_shared_store"):
            Config.from_dict(data)

    def test_shared_store_can_be_allowed(self):
        data = current_layout()
        data["filesystems"]["notes"] = {
            "primary": "tg-spare",
            "mirrors": ["tg-main"],
            "allow_shared_store": True,
        }
        config = Config.from_dict(data)
        assert config.filesystems["notes"].mirrors == ["tg-main"]

    def test_private_file_channel_cannot_mix_with_stores(self):
        data = current_layout()
        data["backends"]["telegram"]["private_file_channel"] = ["-1001"]
        with pytest.raises(ValueError, match="private_file_channel"):
            Config.from_dict(data)

    def test_discord_store_needs_the_discord_backend(self):
        data = current_layout()
        data["stores"]["dc"] = {"backend": "discord", "channel": "1"}
        with pytest.raises(ValueError, match="backends.discord"):
            Config.from_dict(data)

    def test_discord_backend(self):
        data = current_layout()
        data["backends"]["discord"] = {
            "bot_tokens": ["t1", "t2"],
            "max_file_size_bytes": 20_000_000,
        }
        data["stores"]["dc"] = {"backend": "discord", "channel": "1"}
        data["filesystems"]["media"]["mirrors"].append("dc")
        config = Config.from_dict(data)
        assert config.discord is not None
        assert config.discord.bot_tokens == ["t1", "t2"]
        assert config.discord.max_file_size_bytes == 20_000_000
        assert config.discord.upload_max_retries == 10
        # One part in flight per bot, never fewer than three.
        assert config.discord.max_concurrent_uploads == 3
        assert config.uses_backend == {"telegram": True, "discord": True}

    def test_discord_upload_concurrency_follows_the_bots(self):
        data = current_layout()
        data["backends"]["discord"] = {"bot_tokens": ["t1", "t2", "t3", "t4", "t5"]}
        config = Config.from_dict(data)
        assert config.discord is not None
        assert config.discord.max_concurrent_uploads == 5
        data["backends"]["discord"]["max_concurrent_uploads"] = 2
        config = Config.from_dict(data)
        assert config.discord is not None
        assert config.discord.max_concurrent_uploads == 2

    def test_discord_backend_single_token(self):
        data = current_layout()
        data["backends"]["discord"] = {"bot_token": "t"}
        config = Config.from_dict(data)
        assert config.discord is not None
        assert config.discord.bot_tokens == ["t"]
        assert config.discord.max_file_size_bytes == 10_000_000

    def test_discord_backend_needs_a_token(self):
        data = current_layout()
        data["backends"]["discord"] = {}
        with pytest.raises(ValueError, match="bot_tokens"):
            Config.from_dict(data)

    def test_discord_backend_rejects_a_tiny_part_size(self):
        data = current_layout()
        data["backends"]["discord"] = {"bot_token": "t", "max_file_size_bytes": 10}
        with pytest.raises(ValueError, match="too small"):
            Config.from_dict(data)

    def test_telegram_store_needs_the_telegram_block(self):
        data = current_layout()
        del data["backends"]
        with pytest.raises(ValueError, match="backends.telegram"):
            Config.from_dict(data)

    def test_discord_only_deployment_needs_no_telegram_block(self):
        data = current_layout()
        data["backends"] = {"discord": {"bot_token": "t"}}
        data["stores"] = {"dc": {"backend": "discord", "channel": "1"}}
        data["filesystems"] = {"notes": {"primary": "dc"}}
        config = Config.from_dict(data)
        assert config.uses_backend == {"telegram": False, "discord": True}
        assert config.telegram.api_hash == ""
        assert config.telegram.delete_messages_on_remove is False

    def test_legacy_layout_still_needs_the_telegram_block(self):
        with pytest.raises(ValueError, match="backends.telegram"):
            Config.from_dict({"vulquantafs": dict(APP)})


class TestLegacyLayout:
    def legacy(self, redundancy=None):
        telegram = dict(TELEGRAM, private_file_channel=["-1001", "-1002"])
        if redundancy:
            telegram["redundancy"] = redundancy
        return {
            "telegram": telegram,
            "tgfs": dict(
                APP,
                metadata={
                    "-1001": {"name": "media", "type": "pinned_message"},
                    "-1002": {
                        "name": "notes",
                        "type": "github_repo",
                        "github_repo": {
                            "repo": "o/r",
                            "commit": "master",
                            "access_token": "t",
                        },
                    },
                },
            ),
        }

    def test_channels_become_stores_and_filesystems(self):
        config = Config.from_dict(self.legacy())

        assert set(config.stores) == {"tg--1001", "tg--1002"}
        assert config.stores["tg--1001"].key == "tg:-1001"
        assert set(config.filesystems) == {"media", "notes"}
        media = config.filesystems["media"]
        assert media.primary == "tg--1001"
        assert media.mirrors == []
        assert media.mode == "auto"
        assert media.metadata.type == MetadataType.PINNED_MESSAGE
        notes = config.filesystems["notes"]
        assert notes.metadata.type == MetadataType.GITHUB_REPO
        # The legacy fields stay readable for code that still looks there.
        assert config.telegram.private_file_channel == ["-1001", "-1002"]

    def test_redundancy_becomes_mirrors(self):
        config = Config.from_dict(
            self.legacy(
                redundancy={
                    "mirrors": {"-1001": ["-1003"]},
                    "mode": "reupload",
                    "strict": True,
                }
            )
        )

        assert "tg--1003" in config.stores
        media = config.filesystems["media"]
        assert media.mirrors == ["tg--1003"]
        assert media.mode == "reupload"
        assert media.strict is True
        assert media.sync == "inline"

    def test_legacy_allows_a_primary_to_mirror_another(self):
        config = Config.from_dict(
            self.legacy(redundancy={"mirrors": {"-1001": ["-1002"]}})
        )
        assert config.filesystems["media"].mirrors == ["tg--1002"]

    def test_channel_without_metadata_rejected(self):
        data = self.legacy()
        del data["tgfs"]["metadata"]["-1002"]
        with pytest.raises(ValueError, match="-1002"):
            Config.from_dict(data)

    def test_single_channel_as_scalar(self):
        data = self.legacy()
        data["telegram"]["private_file_channel"] = "-1001"
        del data["tgfs"]["metadata"]["-1002"]
        config = Config.from_dict(data)
        assert list(config.filesystems) == ["media"]


class TestMetadataMirrors:
    """Redundant metadata stores: parsing, defaults and the collision
    rules between the stores of one file system."""

    def test_no_mirrors_is_the_classic_setup(self):
        fs = FilesystemConfig.from_dict("media", {"primary": "tg-main"})
        assert fs.metadata_mirrors == []
        assert fs.metadata_stores == [fs.metadata]

    def test_pinned_store_defaults_to_the_primary(self):
        fs = FilesystemConfig.from_dict(
            "media",
            {"primary": "tg-main", "metadata": {"type": "pinned_message"}},
        )
        assert fs.metadata.store == "tg-main"

        # A lone pinned mirror defaults to the primary as well.
        fs = FilesystemConfig.from_dict(
            "media",
            {
                "primary": "tg-main",
                "metadata": {
                    "type": "github_repo",
                    "github_repo": {
                        "repo": "owner/repo",
                        "commit": "main",
                        "access_token": "t",
                    },
                },
                "metadata_mirrors": [{"type": "pinned_message"}],
            },
        )
        assert fs.metadata_mirrors[0].store == "tg-main"

    def test_a_pinned_mirror_can_target_a_mirror_store(self):
        fs = FilesystemConfig.from_dict(
            "media",
            {
                "primary": "tg-main",
                "mirrors": ["dc-spare"],
                "metadata": {"type": "pinned_message"},
                "metadata_mirrors": [{"type": "pinned_message", "store": "dc-spare"}],
            },
        )
        # Telegram and Discord pinned messages are two separate stores.
        assert fs.metadata.key == "pinned_message@tg-main"
        assert fs.metadata_mirrors[0].key == "pinned_message@dc-spare"

    def test_github_and_gitlab_mirrors(self):
        fs = FilesystemConfig.from_dict(
            "media",
            {
                "primary": "tg-main",
                "metadata": {"type": "pinned_message"},
                "metadata_mirrors": [
                    {
                        "type": "github_repo",
                        "github_repo": {
                            "repo": "owner/repo",
                            "commit": "main",
                            "access_token": "t",
                        },
                    },
                    {
                        "type": "gitlab_repo",
                        "gitlab_repo": {
                            "repo": "group/project",
                            "branch": "main",
                            "access_token": "t",
                        },
                    },
                ],
            },
        )
        assert fs.metadata_mirrors[0].type == MetadataType.GITHUB_REPO
        assert fs.metadata_mirrors[0].key == "github_repo@owner/repo@main"
        assert fs.metadata_mirrors[1].type == MetadataType.GITLAB_REPO
        assert fs.metadata_mirrors[1].key == "gitlab_repo@group/project@main"
        assert len(fs.metadata_stores) == 3

    def test_two_pinned_stores_on_one_channel_are_rejected(self):
        with pytest.raises(ValueError, match="two pinned_message metadata stores"):
            FilesystemConfig.from_dict(
                "media",
                {
                    "primary": "tg-main",
                    "metadata": {"type": "pinned_message"},
                    "metadata_mirrors": [{"type": "pinned_message"}],
                },
            )

    def test_a_pinned_store_outside_the_filesystem_is_rejected(self):
        data = current_layout(
            filesystems={
                "media": {
                    "primary": "tg-main",
                    "mirrors": ["tg-spare"],
                    "metadata": {"type": "pinned_message"},
                    "metadata_mirrors": [
                        {"type": "pinned_message", "store": "tg-elsewhere"}
                    ],
                },
            }
        )
        with pytest.raises(ValueError, match="neither the file system's primary"):
            Config.from_dict(data)

    def test_the_same_git_repo_twice_is_rejected(self):
        gh = {"repo": "owner/repo", "commit": "main", "access_token": "t"}
        with pytest.raises(ValueError, match="listed twice"):
            FilesystemConfig.from_dict(
                "media",
                {
                    "primary": "tg-main",
                    "metadata": {"type": "github_repo", "github_repo": gh},
                    "metadata_mirrors": [{"type": "github_repo", "github_repo": gh}],
                },
            )

    def test_a_gitlab_repo_without_a_gitlab_block_is_rejected(self):
        with pytest.raises(ValueError, match="GitLab repo configuration is required"):
            FilesystemConfig.from_dict(
                "media",
                {
                    "primary": "tg-main",
                    "metadata_mirrors": [{"type": "gitlab_repo"}],
                },
            )


class TestTokenRotationConfig:
    @staticmethod
    def rotation(**settings):
        data = {"repo": "a/b", "branch": "main", "access_token": "t", **settings}
        return GitlabRepoConfig.from_dict(data).token_rotation

    def test_on_by_default_for_a_config_that_does_not_mention_it(self):
        rotation = self.rotation()
        assert rotation.enabled is True
        assert rotation.renew_days_before == 30
        assert rotation.lifetime_days == 365
        assert self.rotation(token_rotation=None) == rotation
        assert self.rotation(token_rotation={}) == rotation

    @pytest.mark.parametrize("off", [False, {"enabled": False}])
    def test_off(self, off):
        assert self.rotation(token_rotation=off).enabled is False

    def test_the_numbers(self):
        rules = {"renew_days_before": 7, "lifetime_days": 60}
        rotation = self.rotation(token_rotation=rules)
        assert rotation.enabled is True
        assert rotation.renew_days_before == 7
        assert rotation.lifetime_days == 60

    @pytest.mark.parametrize(
        "bad, message",
        [
            ("no", "must be a mapping"),
            ({"enable": False}, "unknown option.* enable;"),
            ({"enabled": "no"}, "enabled must be true or false"),
            ({"renew_days_before": 0}, "between 1 and"),
            ({"renew_days_before": "30"}, "whole number"),
            ({"renew_days_before": True}, "whole number"),
            ({"lifetime_days": 1.5}, "whole number"),
            ({"lifetime_days": 10**9}, "between 1 and"),
            ({"lifetime_days": 30}, "must be more than"),
        ],
    )
    def test_mistakes_are_refused(self, bad, message):
        with pytest.raises(ValueError, match=message):
            self.rotation(token_rotation=bad)


class TestGitlabRepoConfig:
    def test_from_dict(self):
        config = GitlabRepoConfig.from_dict(
            {
                "repo": "group/project",
                "branch": "main",
                "access_token": "glpat-token",
            }
        )
        assert config.repo == "group/project"
        assert config.branch == "main"
        assert config.access_token == "glpat-token"
        assert config.base_url == "https://gitlab.com"
        assert config.file_path == "metadata.json"
        assert config.requests_per_second == 1.5

    def test_overrides(self):
        config = GitlabRepoConfig.from_dict(
            {
                "repo": "group/project",
                "branch": "main",
                "access_token": "glpat-token",
                "base_url": "https://gitlab.example.com/",
                "file_path": "/backups/meta.json",
                "requests_per_second": 2.5,
            }
        )
        assert config.base_url == "https://gitlab.example.com"
        assert config.file_path == "backups/meta.json"
        assert config.requests_per_second == 2.5

    @pytest.mark.parametrize("rate", [0, -1, float("inf"), float("nan")])
    def test_invalid_request_rate(self, rate):
        with pytest.raises(ValueError, match="requests_per_second"):
            GitlabRepoConfig.from_dict({"requests_per_second": rate})

    @pytest.mark.parametrize("missing", ["repo", "branch", "access_token"])
    def test_required_fields(self, missing):
        data = {
            "repo": "group/project",
            "branch": "main",
            "access_token": "glpat-token",
        }
        del data[missing]
        with pytest.raises(ValueError, match=missing):
            GitlabRepoConfig.from_dict(data)

    def test_a_non_http_base_url_is_rejected(self):
        with pytest.raises(ValueError, match="http"):
            GitlabRepoConfig.from_dict(
                {
                    "repo": "group/project",
                    "branch": "main",
                    "access_token": "t",
                    "base_url": "ftp://gitlab.example.com",
                }
            )

    def test_a_directory_file_path_is_rejected(self):
        with pytest.raises(ValueError, match="file"):
            GitlabRepoConfig.from_dict(
                {
                    "repo": "group/project",
                    "branch": "main",
                    "access_token": "t",
                    "file_path": "/",
                }
            )

    def test_blob_fetch_concurrency_defaults_to_eight(self):
        config = GitlabRepoConfig.from_dict(
            {"repo": "group/project", "branch": "main", "access_token": "t"}
        )
        assert config.blob_fetch_concurrency == 8

    def test_blob_fetch_concurrency_is_read_from_the_block(self):
        config = GitlabRepoConfig.from_dict(
            {
                "repo": "group/project",
                "branch": "main",
                "access_token": "t",
                "blob_fetch_concurrency": "16",
            }
        )
        assert config.blob_fetch_concurrency == 16

    @pytest.mark.parametrize("concurrency", [0, -3])
    def test_a_non_positive_blob_fetch_concurrency_is_rejected(self, concurrency):
        with pytest.raises(ValueError, match="blob_fetch_concurrency"):
            GitlabRepoConfig.from_dict(
                {
                    "repo": "group/project",
                    "branch": "main",
                    "access_token": "t",
                    "blob_fetch_concurrency": concurrency,
                }
            )

    def test_squash_history_defaults_to_disabled(self):
        config = GitlabRepoConfig.from_dict(
            {"repo": "group/project", "branch": "main", "access_token": "t"}
        )
        assert config.squash_history_max_commits == 0

    def test_squash_history_is_read_from_the_block(self):
        config = GitlabRepoConfig.from_dict(
            {
                "repo": "group/project",
                "branch": "main",
                "access_token": "t",
                "squash_history_max_commits": "500",
            }
        )
        assert config.squash_history_max_commits == 500

    def test_a_negative_squash_history_is_rejected(self):
        with pytest.raises(ValueError, match="squash_history_max_commits"):
            GitlabRepoConfig.from_dict(
                {
                    "repo": "group/project",
                    "branch": "main",
                    "access_token": "t",
                    "squash_history_max_commits": -1,
                }
            )

    def test_gitlab_is_listed_among_the_metadata_types(self):
        with pytest.raises(ValueError, match="gitlab_repo"):
            MetadataConfig.from_dict({"type": "carrier-pigeon"})


class TestMetadataPushConfig:
    def test_defaults(self):
        config = MetadataPushConfig()
        assert config.mode == "coalesced"
        assert config.window_ms == 300
        assert config.parallel_stores is True

    def test_every_field_is_read_from_the_block(self):
        config = MetadataPushConfig.from_dict(
            "media",
            {"mode": "inline", "window_ms": 750, "parallel_stores": False},
        )
        assert config.mode == "inline"
        assert config.window_ms == 750
        assert config.parallel_stores is False
        assert config.window_seconds == 0.75

    def test_a_filesystem_defaults_to_the_coalesced_push(self):
        fs = FilesystemConfig.from_dict("media", {"primary": "tg-main", "mirrors": []})
        assert fs.metadata_push.mode == "coalesced"

    @pytest.mark.parametrize("mode", ["immediate", "", "COALESCED"])
    def test_an_unknown_mode_is_rejected(self, mode):
        with pytest.raises(ValueError, match="metadata_push"):
            MetadataPushConfig.from_dict("media", {"mode": mode})

    @pytest.mark.parametrize("window_ms", [-1, 60001, "none"])
    def test_a_window_outside_the_bounds_is_rejected(self, window_ms):
        with pytest.raises(ValueError, match="window_ms"):
            MetadataPushConfig.from_dict("media", {"window_ms": window_ms})

    def test_the_boundaries_are_allowed(self):
        assert MetadataPushConfig.from_dict("media", {"window_ms": 0}).window_ms == 0
        assert (
            MetadataPushConfig.from_dict("media", {"window_ms": 60000}).window_ms
            == 60000
        )

    def test_a_filesystem_with_a_non_mapping_block_is_rejected(self):
        with pytest.raises(ValueError, match="metadata_push"):
            FilesystemConfig.from_dict(
                "media", {"primary": "tg-main", "metadata_push": "inline"}
            )

    def test_a_filesystem_reads_the_block(self):
        fs = FilesystemConfig.from_dict(
            "media",
            {
                "primary": "tg-main",
                "mirrors": [],
                "metadata_push": {"mode": "inline", "parallel_stores": False},
            },
        )
        assert fs.metadata_push.mode == "inline"
        assert fs.metadata_push.window_ms == 300
        assert fs.metadata_push.parallel_stores is False
