from __future__ import annotations

import hashlib
import io

import pytest
import requests
from rich.console import Console

from InstallRelease import utils


class _FakeResponse:
    def __init__(self) -> None:
        self.closed = False
        self.iterated_chunk_size: int | None = None
        self.headers = {"content-length": "6"}
        self.status_code = 200

    def raise_for_status(self) -> None:
        return None

    def iter_content(self, chunk_size: int = 1024 * 1024):
        self.iterated_chunk_size = chunk_size
        yield b"ab"
        yield b"cd"
        yield b"ef"

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.closed = True
        return False

    @property
    def content(self):
        raise AssertionError(
            "download() should stream chunks instead of reading content"
        )


def test_download_streams_to_disk_and_uses_timeout(tmp_path, monkeypatch):
    fake_response = _FakeResponse()
    captured: dict[str, object] = {}

    def fake_get(url: str, **kwargs):
        captured["url"] = url
        captured["kwargs"] = kwargs
        return fake_response

    monkeypatch.setattr(utils.requests_session, "get", fake_get)
    monkeypatch.setattr(
        utils, "console", Console(file=io.StringIO(), force_terminal=False)
    )

    output = utils.download(
        "https://example.com/helm-v4.2.0-linux-amd64.tar.gz", str(tmp_path)
    )

    assert output == f"{tmp_path}/helm-v4.2.0-linux-amd64.tar.gz"
    assert (tmp_path / "helm-v4.2.0-linux-amd64.tar.gz").read_bytes() == b"abcdef"
    assert captured["url"] == "https://example.com/helm-v4.2.0-linux-amd64.tar.gz"
    assert captured["kwargs"]["stream"] is True
    assert captured["kwargs"]["timeout"] == utils.REQUEST_TIMEOUT
    assert fake_response.iterated_chunk_size == utils.DOWNLOAD_CHUNK_SIZE
    assert fake_response.closed is True


@pytest.mark.parametrize("matches", [True, False])
def test_download_checks_sha256_and_removes_mismatched_bytes(
    tmp_path, monkeypatch, matches
):
    monkeypatch.setattr(utils.requests_session, "get", lambda *a, **kw: _FakeResponse())
    expected = hashlib.sha256(b"abcdef").hexdigest().upper() if matches else "0" * 64
    target = tmp_path / "asset.tar.gz"
    if matches:
        assert utils.download(
            "https://example.com/asset.tar.gz", str(tmp_path), sha256=expected
        ) == str(target)
        assert target.read_bytes() == b"abcdef"
    else:
        with pytest.raises(ValueError, match="SHA-256 mismatch"):
            utils.download(
                "https://example.com/asset.tar.gz", str(tmp_path), sha256=expected
            )
        assert not target.exists()


@pytest.mark.parametrize(
    "invalid", ["a" * 63, "a" * 65, "g" * 64, "sha256:" + "a" * 64]
)
def test_bad_sha256_never_starts_download(tmp_path, monkeypatch, invalid):
    def forbidden(*args, **kwargs):
        pytest.fail("Invalid checksum must be rejected before making a request")

    monkeypatch.setattr(utils.requests_session, "get", forbidden)
    output = tmp_path / "absent"
    with pytest.raises(ValueError, match="64 hexadecimal"):
        utils.download("https://example.com/asset", str(output), sha256=invalid)
    assert not output.exists()


@pytest.mark.parametrize("supports_range", [False, True])
def test_sha256_covers_the_complete_file_after_resume_or_restart(
    tmp_path, monkeypatch, supports_range
):
    calls = []

    class Interrupted(_FakeResponse):
        def iter_content(self, chunk_size):
            yield b"abc"
            raise requests.exceptions.ChunkedEncodingError("interrupted fixture")

    class Completed(_FakeResponse):
        status_code = 206 if supports_range else 200

        def __init__(self):
            super().__init__()
            self.status_code = 206 if supports_range else 200

        def iter_content(self, chunk_size):
            yield b"def" if supports_range else b"abcdef"

    def transfer(url, **kwargs):
        calls.append(kwargs["headers"])
        return Interrupted() if len(calls) == 1 else Completed()

    monkeypatch.setattr(utils.requests_session, "get", transfer)
    monkeypatch.setattr(utils.time, "sleep", lambda seconds: None)
    output = utils.download(
        "https://example.com/asset",
        str(tmp_path),
        sha256=hashlib.sha256(b"abcdef").hexdigest(),
    )
    from pathlib import Path

    assert Path(output).read_bytes() == b"abcdef"
    assert calls == [{}, {"Range": "bytes=3-"}]
