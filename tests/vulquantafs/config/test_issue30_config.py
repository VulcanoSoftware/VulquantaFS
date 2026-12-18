import copy

import pytest
import yaml

from vulquantafs.config import Config

BASE = yaml.safe_load(open("config-test.yaml"))


def cfg(**changes):
    d = copy.deepcopy(BASE)
    for k, v in changes.items():
        if k.startswith("vq_"):
            d["vulquantafs"][k[3:]] = v
        else:
            d[k] = v
    return Config.from_dict(d)


def test_existing_configs_load_unchanged():
    c = cfg()
    assert c.network.proxies == {} and c.vulquantafs.memory.max_mb is None
    assert c.admin_users == [] and c.vulquantafs.shutdown_timeout_s == 20.0
    assert all(u.admin is False for u in c.vulquantafs.users.values())


def test_admins_are_configured_per_user():
    c = cfg(
        vq_users={
            "a": {"password": "x", "admin": True},
            "b": {"password": "y"},
            "c": {"password": "z", "admin": True},
        }
    )
    assert c.admin_users == ["a", "c"]


def test_admin_must_be_a_real_boolean_and_writable():
    with pytest.raises(ValueError, match="true or false"):
        cfg(vq_users={"a": {"password": "x", "admin": "yes"}})
    with pytest.raises(ValueError, match="readonly: false"):
        cfg(vq_users={"a": {"password": "x", "admin": True, "readonly": True}})


def test_network_and_memory_blocks_are_validated_at_startup():
    c = cfg(
        network={"proxies": {"github": {"url": "https://u:p@proxy:8443"}}},
        vq_memory={"max_mb": 256},
    )
    assert (
        c.network.proxies["github"].spec.scheme == "https"
        and c.vulquantafs.memory.max_mb == 256
    )
    with pytest.raises(ValueError, match="network.proxies.telegram"):
        cfg(network={"proxies": {"telegram": {"url": "https://proxy"}}})
    with pytest.raises(ValueError, match="max_mb"):
        cfg(vq_memory={"max_mb": 5})
    with pytest.raises(ValueError, match="shutdown_timeout_s"):
        cfg(vq_shutdown_timeout_s=0)


def test_non_finite_timeouts_are_rejected():
    import pytest

    from vulquantafs.config import TGFSConfig
    from vulquantafs.utils.memlimit import MemoryConfig

    for bad in (float("inf"), float("nan")):
        with pytest.raises(ValueError):
            MemoryConfig.from_dict({"max_mb": 128, "defer_timeout_s": bad})
        with pytest.raises(ValueError):
            TGFSConfig.from_dict({"shutdown_timeout_s": bad})
