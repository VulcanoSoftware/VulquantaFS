#!/bin/sh
# Builds the one part of liboqs (Open Quantum Safe) that asyncssh needs for the
# sntrup761x25519-sha512 key exchange and installs it in /usr/local. No
# distribution or wheel ships it. ML-KEM comes from the cryptography package.
#
# Used by the Dockerfile and by CI. Needs root, a C compiler, cmake and ninja.
set -eu

VERSION=0.17.0
SHA256=1f80061524a1db057e18197492cb5dc7aeea6210d24050fb314e2c94c22e11e7

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
python3 - "$VERSION" "$work/liboqs.tar.gz" <<'PY'
import sys
import urllib.request

url = "https://github.com/open-quantum-safe/liboqs/archive/refs/tags/%s.tar.gz"
with urllib.request.urlopen(url % sys.argv[1], timeout=60) as reply:
    with open(sys.argv[2], "wb") as file:
        file.write(reply.read())
PY
echo "$SHA256  $work/liboqs.tar.gz" | sha256sum -c -
tar -xzf "$work/liboqs.tar.gz" -C "$work"

# OQS_DIST_BUILD: one library for every CPU of this architecture.
cmake -S "$work/liboqs-$VERSION" -B "$work/build" -GNinja \
    -DCMAKE_BUILD_TYPE=Release \
    -DCMAKE_INSTALL_PREFIX=/usr/local \
    -DCMAKE_INSTALL_LIBDIR=lib \
    -DBUILD_SHARED_LIBS=ON \
    -DOQS_BUILD_ONLY_LIB=ON \
    -DOQS_DIST_BUILD=ON \
    -DOQS_USE_OPENSSL=OFF \
    -DOQS_MINIMAL_BUILD=KEM_ntruprime_sntrup761
ninja -C "$work/build"
ninja -C "$work/build" install
ldconfig
