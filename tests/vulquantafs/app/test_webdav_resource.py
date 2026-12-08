"""The WebDAV resource's write path -- a PUT that lands under memory
pressure is refused before any byte is forwarded to the ops layer, so
the store never sees an upload the process cannot afford."""

import pytest

from vulquantafs.app.fs_cache import FSCache, gfc
from vulquantafs.app.webdav import resource as resource_module
from vulquantafs.app.webdav.resource import Resource
from vulquantafs.errors import TechnicalError


def build_resource(mocker):
    ops = mocker.Mock()
    ops.stat_file.return_value = object()
    mocker.patch.object(resource_module, "Ops", return_value=ops)
    client = mocker.Mock()
    client.name = "test"
    gfc["test"] = FSCache()
    try:
        return Resource("/file.txt", client), ops
    finally:
        gfc.pop("test", None)


class TestOverwrite:
    async def test_a_put_under_memory_pressure_is_refused(self, mocker):
        mocker.patch.object(resource_module, "memory_admits", return_value=False)
        res, ops = build_resource(mocker)
        ops.upload_from_stream = mocker.AsyncMock()

        with pytest.raises(TechnicalError, match="memory pressure"):
            await res.overwrite(b"content", 7)

        ops.upload_from_stream.assert_not_awaited()

    async def test_a_put_when_the_memory_admits_is_forwarded(self, mocker):
        mocker.patch.object(resource_module, "memory_admits", return_value=True)
        res, ops = build_resource(mocker)
        ops.upload_from_stream = mocker.AsyncMock()

        await res.overwrite(b"content", 7)

        ops.upload_from_stream.assert_awaited_once_with(b"content", 7, "/file.txt")
