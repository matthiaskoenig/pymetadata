"""Testing the download of the ontologies."""

import gzip
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx2
import pytest

from pymetadata.ontologies import _ontology_builder
from pymetadata.ontologies._ontology_builder import (
    ontology_files,
    update_ontology_file,
    update_ontology_files,
)

#: the `serve` fixture, which lets the shared client answer with a handler
Serve = Callable[[Callable[[httpx2.Request], httpx2.Response]], None]


class Download(httpx2.SyncByteStream):
    """Streamed body which can break off in the middle of the download."""

    def __init__(self, chunks: list[bytes], fail: bool) -> None:
        """Store the chunks and whether the download breaks off after them."""
        self.chunks = chunks
        self.fail = fail

    def __iter__(self) -> Iterator[bytes]:
        """Yield the chunks, then break off if requested."""
        yield from self.chunks
        if self.fail:
            raise httpx2.ReadError("connection reset")


@pytest.fixture
def resources(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Store the downloaded ontologies in a temporary directory."""
    monkeypatch.setattr(_ontology_builder, "RESOURCES_DIR", tmp_path)
    (tmp_path / "ontologies").mkdir()
    return tmp_path


def test_update_ontology_file(resources: Path, serve: Serve) -> None:
    """Test that the download is streamed through the shared client."""
    urls: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        urls.append(str(request.url))
        return httpx2.Response(200, stream=Download([b"<owl>", b"</owl>"], fail=False))

    serve(handler)
    update_ontology_file(ontology_files["SBO"])

    gzip_path = resources / "ontologies" / "sbo.owl.gz"
    assert gzip.decompress(gzip_path.read_bytes()) == b"<owl></owl>"
    assert urls == [ontology_files["SBO"].source]
    assert list((resources / "ontologies").iterdir()) == [gzip_path]


def test_interrupted_download_keeps_ontology(resources: Path, serve: Serve) -> None:
    """Test that a broken off download does not truncate the stored ontology."""
    gzip_path = resources / "ontologies" / "sbo.owl.gz"
    gzip_path.write_bytes(gzip.compress(b"<old/>"))
    serve(lambda request: httpx2.Response(200, stream=Download([b"<new>"], fail=True)))

    with pytest.raises(httpx2.ReadError):
        update_ontology_file(ontology_files["SBO"])

    assert gzip.decompress(gzip_path.read_bytes()) == b"<old/>"
    assert list((resources / "ontologies").iterdir()) == [gzip_path]


def test_update_ontology_files_raises_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that a failed download is not silently discarded."""

    def fail(ofile: Any) -> None:
        raise RuntimeError(f"download failed: {ofile.id}")

    monkeypatch.setattr(_ontology_builder, "update_ontology_file", fail)

    with pytest.raises(RuntimeError, match="download failed: SBO"):
        update_ontology_files(["SBO"])
