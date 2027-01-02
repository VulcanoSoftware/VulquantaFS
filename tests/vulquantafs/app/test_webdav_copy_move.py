"""WebDAV MOVE and COPY -- the verbs behind renaming and duplicating.

Both handlers used to hand anything but the happy path to the ops layer and
let it blow up, so a MOVE or COPY onto an existing name, into a missing
folder or with "Overwrite: F" all ended in a 500. Clients that save by
writing a temporary file and renaming it over the original (davfs2, rclone,
most desktop file managers) never got the rename through.

The tests drive the real WebDAV app down to ``Ops`` / ``FileApi`` with
message deletion switched on.
"""

from typing import Dict, cast

import pytest
from fastapi.testclient import TestClient

from vulquantafs.app.webdav import create_webdav_app
from vulquantafs.core.client import Client
from vulquantafs.core.ops import Ops
from tests.vulquantafs.core.test_copy_and_move import FakeClient


@pytest.fixture
def client() -> FakeClient:
    fake = FakeClient()
    root = fake.dir_api.root
    root.create_dir("src")
    root.create_dir("dest")
    return fake


@pytest.fixture
def ops(client) -> Ops:
    return Ops(cast(Client, client))


@pytest.fixture
def http(client) -> TestClient:
    app = create_webdav_app(cast(Dict[str, Client], {"test": client}), "/webdav")
    return TestClient(app)


def transfer(
    http: TestClient, verb: str, source: str, destination: str, **headers: str
):
    return http.request(
        verb,
        f"/test{source}",
        headers={
            "Destination": f"http://vulquantafs/webdav/test{destination}",
            **headers,
        },
    )


def move(http: TestClient, source: str, destination: str, **headers: str):
    return transfer(http, "MOVE", source, destination, **headers)


def copy(http: TestClient, source: str, destination: str, **headers: str):
    return transfer(http, "COPY", source, destination, **headers)


async def size_of(ops: Ops, path: str) -> int:
    fd = await ops.desc(path)
    return fd.get_latest_version().size


class TestRename:
    @pytest.mark.asyncio
    async def test_renaming_a_file_keeps_its_content(self, http, ops):
        await ops.upload_from_bytes(b"x" * 42, "/src/old.txt")

        resp = move(http, "/src/old.txt", "/src/new.txt")

        assert resp.status_code == 201
        assert await size_of(ops, "/src/new.txt") == 42
        assert [f.name for f in ops.cd("/src").find_files()] == ["new.txt"]

    @pytest.mark.asyncio
    async def test_renaming_a_folder_keeps_the_files_below_it(self, http, ops):
        await ops.mkdir("/src/sub", False)
        await ops.upload_from_bytes(b"x" * 7, "/src/sub/file.txt")

        resp = move(http, "/src/sub/", "/src/renamed/")

        assert resp.status_code == 201
        assert await size_of(ops, "/src/renamed/file.txt") == 7
        assert [d.name for d in ops.cd("/src").find_dirs()] == ["renamed"]

    @pytest.mark.asyncio
    async def test_names_are_url_decoded(self, http, ops):
        await ops.upload_from_bytes(b"x", "/src/a.txt")

        resp = move(http, "/src/a.txt", "/src/with%20space%20%C3%A4.txt")

        assert resp.status_code == 201
        ops.stat_file("/src/with space ä.txt")


class TestExistingDestination:
    @pytest.mark.asyncio
    async def test_overwrites_an_existing_file_by_default(self, http, ops, client):
        await ops.upload_from_bytes(b"n" * 10, "/src/a.txt")
        await ops.upload_from_bytes(b"o" * 20, "/dest/a.txt")
        replaced = ops.stat_file("/dest/a.txt").message_id

        resp = move(http, "/src/a.txt", "/dest/a.txt")

        assert resp.status_code == 204
        assert await size_of(ops, "/dest/a.txt") == 10
        assert ops.cd("/src").find_files() == []
        assert len(ops.cd("/dest").find_files()) == 1
        # The replaced file's descriptor is gone from the channel ...
        assert replaced not in client.channel.messages
        # ... the moved one is untouched.
        assert ops.stat_file("/dest/a.txt").message_id in client.channel.messages

    @pytest.mark.asyncio
    async def test_overwrite_false_keeps_both_files(self, http, ops):
        await ops.upload_from_bytes(b"n" * 10, "/src/a.txt")
        await ops.upload_from_bytes(b"o" * 20, "/dest/a.txt")

        resp = move(http, "/src/a.txt", "/dest/a.txt", Overwrite="F")

        assert resp.status_code == 412
        assert await size_of(ops, "/src/a.txt") == 10
        assert await size_of(ops, "/dest/a.txt") == 20

    @pytest.mark.asyncio
    async def test_overwrites_an_existing_folder(self, http, ops):
        await ops.mkdir("/src/sub", False)
        await ops.upload_from_bytes(b"x" * 3, "/src/sub/new.txt")
        await ops.mkdir("/dest/sub", False)
        await ops.upload_from_bytes(b"x" * 5, "/dest/sub/old.txt")

        resp = move(http, "/src/sub", "/dest/sub")

        assert resp.status_code == 204
        assert [f.name for f in ops.cd("/dest/sub").find_files()] == ["new.txt"]
        assert ops.cd("/src").find_dirs() == []


class TestRejectedMoves:
    @pytest.mark.asyncio
    async def test_missing_parent_is_a_conflict(self, http, ops):
        await ops.upload_from_bytes(b"x", "/src/a.txt")

        resp = move(http, "/src/a.txt", "/nope/a.txt")

        assert resp.status_code == 409
        ops.stat_file("/src/a.txt")

    @pytest.mark.asyncio
    async def test_moving_onto_itself_is_forbidden(self, http, ops):
        await ops.upload_from_bytes(b"x", "/src/a.txt")

        resp = move(http, "/src/a.txt", "/src/a.txt")

        assert resp.status_code == 403
        ops.stat_file("/src/a.txt")

    @pytest.mark.asyncio
    async def test_moving_a_folder_into_itself_is_a_conflict(self, http, ops):
        await ops.mkdir("/src/sub", False)

        resp = move(http, "/src", "/src/sub/src")

        assert resp.status_code == 409
        ops.cd("/src/sub")

    @pytest.mark.asyncio
    async def test_replacing_a_parent_does_not_delete_the_source(self, http, ops):
        await ops.mkdir("/src/sub", False)
        await ops.upload_from_bytes(b"x" * 9, "/src/sub/a.txt")

        resp = move(http, "/src/sub/a.txt", "/src")

        assert resp.status_code == 409
        assert await size_of(ops, "/src/sub/a.txt") == 9

    def test_missing_source_is_not_found(self, http):
        assert move(http, "/src/none.txt", "/dest/none.txt").status_code == 404

    def test_missing_destination_header_is_a_bad_request(self, http):
        assert http.request("MOVE", "/test/src").status_code == 400


class TestCopy:
    @pytest.mark.asyncio
    async def test_copies_a_file(self, http, ops):
        await ops.upload_from_bytes(b"x" * 11, "/src/a.txt")

        resp = copy(http, "/src/a.txt", "/dest/a.txt")

        assert resp.status_code == 201
        assert await size_of(ops, "/src/a.txt") == 11
        assert await size_of(ops, "/dest/a.txt") == 11

    @pytest.mark.asyncio
    async def test_overwrites_an_existing_file_by_default(self, http, ops, client):
        await ops.upload_from_bytes(b"n" * 10, "/src/a.txt")
        await ops.upload_from_bytes(b"o" * 20, "/dest/a.txt")
        replaced = ops.stat_file("/dest/a.txt").message_id

        resp = copy(http, "/src/a.txt", "/dest/a.txt")

        assert resp.status_code == 204
        assert await size_of(ops, "/dest/a.txt") == 10
        assert len(ops.cd("/dest").find_files()) == 1
        assert replaced not in client.channel.messages
        # The copy is independent: the original keeps its own descriptor.
        assert (
            ops.stat_file("/src/a.txt").message_id
            != ops.stat_file("/dest/a.txt").message_id
        )

    @pytest.mark.asyncio
    async def test_overwrite_false_keeps_both_files(self, http, ops):
        await ops.upload_from_bytes(b"n" * 10, "/src/a.txt")
        await ops.upload_from_bytes(b"o" * 20, "/dest/a.txt")

        resp = copy(http, "/src/a.txt", "/dest/a.txt", Overwrite="F")

        assert resp.status_code == 412
        assert await size_of(ops, "/dest/a.txt") == 20

    @pytest.mark.asyncio
    async def test_overwrites_an_existing_folder(self, http, ops):
        await ops.mkdir("/src/sub", False)
        await ops.upload_from_bytes(b"x" * 3, "/src/sub/new.txt")
        await ops.mkdir("/dest/sub", False)
        await ops.upload_from_bytes(b"x" * 5, "/dest/sub/old.txt")

        resp = copy(http, "/src/sub", "/dest/sub")

        assert resp.status_code == 204
        assert [f.name for f in ops.cd("/dest/sub").find_files()] == ["new.txt"]
        assert [f.name for f in ops.cd("/src/sub").find_files()] == ["new.txt"]

    @pytest.mark.asyncio
    async def test_missing_parent_is_a_conflict(self, http, ops):
        await ops.upload_from_bytes(b"x", "/src/a.txt")

        assert copy(http, "/src/a.txt", "/nope/a.txt").status_code == 409

    @pytest.mark.asyncio
    async def test_copying_onto_itself_is_forbidden(self, http, ops):
        await ops.upload_from_bytes(b"x", "/src/a.txt")

        assert copy(http, "/src/a.txt", "/src/a.txt").status_code == 403

    @pytest.mark.asyncio
    async def test_copying_a_folder_into_itself_is_a_conflict(self, http, ops):
        await ops.mkdir("/src/sub", False)

        resp = copy(http, "/src", "/src/sub/src")

        assert resp.status_code == 409
        assert [d.name for d in ops.cd("/src/sub").find_dirs()] == []

    @pytest.mark.asyncio
    async def test_replacing_a_parent_does_not_delete_the_source(self, http, ops):
        await ops.mkdir("/src/sub", False)
        await ops.upload_from_bytes(b"x" * 9, "/src/sub/a.txt")

        resp = copy(http, "/src/sub/a.txt", "/src")

        assert resp.status_code == 409
        assert await size_of(ops, "/src/sub/a.txt") == 9

    def test_missing_source_is_not_found(self, http):
        assert copy(http, "/src/none.txt", "/dest/none.txt").status_code == 404


class TestUnknownFileSystem:
    def test_path_outside_every_file_system_is_not_found(self, http):
        # A browser asks for /webdav/favicon.ico; that is a 404, not a crash.
        assert http.get("/webdav/favicon.ico").status_code == 404
        assert (
            http.request(
                "PROPFIND", "/webdav/nope/", headers={"Depth": "0"}
            ).status_code
            == 404
        )


class TestOddRequests:
    """What used to hit another file than the one in the request."""

    @pytest.fixture
    async def files(self, ops):
        await ops.upload_from_bytes(b"aaa", "/src/a.txt")
        await ops.upload_from_bytes(b"bbbb", "/src/b.txt")

    async def test_a_missing_name_in_a_folder_is_not_the_folder(
        self, files, http, client
    ):
        assert http.request("DELETE", "/test/src//nope.txt").status_code == 404
        src = client.dir_api.root.find_dir("src")
        assert {f.name for f in src.find_files()} == {"a.txt", "b.txt"}

    @pytest.mark.parametrize("verb", ["DELETE", "PUT"])
    async def test_something_below_a_file_is_not_the_file(self, files, http, ops, verb):
        response = http.request(verb, "/test/src/a.txt/x")
        assert 400 <= response.status_code < 500
        assert (await ops.desc("/src/a.txt")).get_latest_version().size == 3

    async def test_a_refused_move_leaves_the_destination(self, files, client):
        other = FakeClient()
        other.name = "other"
        other_ops = Ops(cast(Client, other))
        other.dir_api.root.create_dir("src")
        await other_ops.upload_from_bytes(b"keep", "/src/b.txt")
        both = cast(Dict[str, Client], {"test": client, "other": other})
        http = TestClient(create_webdav_app(both, "/webdav"))

        response = http.request(
            "MOVE",
            "/test/src/a.txt",
            headers={"Destination": "http://h/webdav/other/src/b.txt"},
        )

        assert response.status_code >= 400
        assert (await other_ops.desc("/src/b.txt")).get_latest_version().size == 4

    async def test_a_semicolon_is_part_of_the_name(self, files, http, client):
        assert move(http, "/src/a.txt", "/src/c;v=1.txt").status_code == 201
        src = client.dir_api.root.find_dir("src")
        assert {f.name for f in src.find_files()} == {"c;v=1.txt", "b.txt"}

    async def test_a_part_of_a_file_does_not_replace_it(self, files, http, ops):
        response = http.put(
            "/test/src/a.txt", content=b"z", headers={"Content-Range": "bytes 2-2/3"}
        )
        assert response.status_code == 400
        assert (await ops.desc("/src/a.txt")).get_latest_version().size == 3

    async def test_a_control_character_does_not_break_the_listing(self, http, client):
        client.dir_api.root.find_dir("src").create_file_ref("x\x01y", 5)
        response = http.request("PROPFIND", "/test/src/", headers={"Depth": "1"})
        assert response.status_code == 207

    @pytest.mark.parametrize("name", ["..", "-x"])
    async def test_an_impossible_name_is_refused(self, files, http, ops, name):
        response = move(http, "/src/a.txt", f"/src/{name}")
        assert 400 <= response.status_code < 500
        assert (await ops.desc("/src/a.txt")).get_latest_version().size == 3

    def test_the_root_cannot_be_deleted(self, http):
        assert http.request("DELETE", "/").status_code == 403

    def test_a_negative_depth_is_refused(self, http):
        response = http.request("PROPFIND", "/test/", headers={"Depth": "-1"})
        assert response.status_code == 400


class TestVersions:
    async def test_a_stream_without_bytes_makes_an_empty_file(self, ops):
        async def nothing():
            return
            yield b""

        await ops.upload_from_stream(nothing(), -1, "/src/empty.txt")
        latest = (await ops.desc("/src/empty.txt")).get_latest_version()
        assert latest.is_empty and latest.size == 0
