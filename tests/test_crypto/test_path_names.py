"""Tests for :mod:`vulquantafs.crypto.path_names`.

Covers the round-trip property, the *deterministic* property that makes the
ciphertext usable as a stable path identifier (same plaintext -> same
output, unlike the randomized document-name scheme), authentication
(wrong key / tampering), filename-safety, and the mixed-read prefix helper.
"""

from __future__ import annotations

import pytest

from vulquantafs.crypto.path_names import (
    PATH_NAME_PREFIX,
    PathNameEncryptionError,
    decrypt_path_name,
    derive_path_name_key,
    encrypt_path_name,
    is_encrypted_path_name,
)


def _key() -> bytes:
    return derive_path_name_key(b"\x42" * 32)


# --- key derivation --------------------------------------------------------


def test_derive_key_length_is_64() -> None:
    # 64 bytes -> AES-256-SIV
    assert len(_key()) == 64


def test_derive_key_rejects_short_master() -> None:
    with pytest.raises(ValueError):
        derive_path_name_key(b"\x00" * 16)


def test_derive_key_is_deterministic() -> None:
    assert derive_path_name_key(b"\x01" * 32) == derive_path_name_key(b"\x01" * 32)


def test_derive_key_is_domain_separated() -> None:
    from vulquantafs.crypto.names import derive_name_key

    master = b"\x07" * 32
    # The path-name key must differ from the document-name key (truncate the
    # 64-byte path key for comparison with the 32-byte name key).
    assert derive_path_name_key(master)[:32] != derive_name_key(master)


# --- round-trip + determinism ----------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "Filme",
        "Better Call Saul",
        "Van Damme - Born to Kill (2024).mp4",
        "Ümläute und Leerzeichen",
        "a/b weird",  # a slash in the logical name
        "x",
        "." * 3,
    ],
)
def test_round_trip(name: str) -> None:
    key = _key()
    enc = encrypt_path_name(key, name)
    assert decrypt_path_name(key, enc) == name


def test_is_deterministic() -> None:
    key = _key()
    assert encrypt_path_name(key, "Serien") == encrypt_path_name(key, "Serien")


def test_output_is_prefixed_and_filename_safe() -> None:
    key = _key()
    enc = encrypt_path_name(key, "Van Damme - Born to Kill (2024).mp4")
    assert enc.startswith(PATH_NAME_PREFIX)
    assert is_encrypted_path_name(enc)
    # single path segment, filename-safe base64url alphabet only
    body = enc[len(PATH_NAME_PREFIX) :]
    assert "/" not in enc and "+" not in enc and "=" not in enc
    assert all(c.isalnum() or c in "-_" for c in body)


# --- authentication / errors ----------------------------------------------


def test_wrong_key_fails_authentication() -> None:
    enc = encrypt_path_name(_key(), "secret-folder")
    other = derive_path_name_key(b"\x99" * 32)
    with pytest.raises(PathNameEncryptionError):
        decrypt_path_name(other, enc)


def test_tampered_ciphertext_fails() -> None:
    key = _key()
    enc = encrypt_path_name(key, "secret-folder")
    tampered = enc[:-1] + ("A" if enc[-1] != "A" else "B")
    with pytest.raises(PathNameEncryptionError):
        decrypt_path_name(key, tampered)


def test_decrypt_rejects_non_prefixed() -> None:
    with pytest.raises(PathNameEncryptionError):
        decrypt_path_name(_key(), "Filme")  # plaintext, no prefix


def test_is_encrypted_path_name() -> None:
    assert is_encrypted_path_name(PATH_NAME_PREFIX + "abc")
    assert not is_encrypted_path_name("Filme")
    assert not is_encrypted_path_name("movie.mp4.123")


# --- memoization -----------------------------------------------------------


def test_encrypting_the_same_name_twice_constructs_one_cipher(monkeypatch) -> None:
    """The full-tree sync re-encrypts every name it meets; the second call
    for the same ``(key, name)`` must be a dict lookup, not an AES-SIV
    construction."""
    import vulquantafs.crypto.path_names as path_names

    key = _key()
    path_names._encrypt_path_name.cache_clear()
    calls = []
    real = path_names.AESSIV

    def counting(inner_key):
        calls.append(inner_key)
        return real(inner_key)

    monkeypatch.setattr(path_names, "AESSIV", counting)
    first = encrypt_path_name(key, "some-deep-file.txt")
    second = encrypt_path_name(key, "some-deep-file.txt")

    assert first == second
    assert len(calls) == 1


def test_the_memoized_helper_is_the_public_behaviour() -> None:
    from vulquantafs.crypto.path_names import _encrypt_path_name

    key = _key()
    _encrypt_path_name.cache_clear()

    assert encrypt_path_name(key, "a") == _encrypt_path_name(key, "a")
    info = _encrypt_path_name.cache_info()
    assert info.misses == 1 and info.hits >= 1
    assert info.maxsize == 32768


def test_a_different_key_is_a_different_entry() -> None:
    from vulquantafs.crypto.path_names import _encrypt_path_name

    _encrypt_path_name.cache_clear()

    assert encrypt_path_name(_key(), "a") != encrypt_path_name(b"\x43" * 64, "a")
    assert _encrypt_path_name.cache_info().misses == 2


def test_a_cached_name_still_round_trips() -> None:
    key = _key()
    encrypted = encrypt_path_name(key, "naïve résumé.txt")

    assert decrypt_path_name(key, encrypt_path_name(key, "naïve résumé.txt")) == (
        "naïve résumé.txt"
    )
    assert decrypt_path_name(key, encrypted) == "naïve résumé.txt"
