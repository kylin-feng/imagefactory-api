import hashlib

import pytest

from imagefactory.archive import ArchiveError, ImageArchiver, sniff_extension

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64
JPG = b"\xff\xd8\xff" + b"0" * 64
WEBP = b"RIFF" + b"\x00\x00\x00\x00" + b"WEBP" + b"0" * 64


def test_sniff_extension():
    assert sniff_extension(PNG) == "png"
    assert sniff_extension(JPG) == "jpg"
    assert sniff_extension(WEBP) == "webp"
    with pytest.raises(ArchiveError):
        sniff_extension(b"GIF89a")


def make_archiver(tmp_path, payload=PNG, max_bytes=1024):
    calls = []

    def downloader(url, limit):
        calls.append((url, limit))
        return payload

    archiver = ImageArchiver(
        str(tmp_path / "images"),
        "https://img.example.com",
        downloader=downloader,
        max_bytes=max_bytes,
    )
    return archiver, calls


def test_archive_writes_content_addressed_file(tmp_path):
    archiver, calls = make_archiver(tmp_path)
    url = "https://dashscope-result-sh.oss-cn-shanghai.aliyuncs.com/a.png"
    public_url = archiver.archive(url)
    digest = hashlib.sha256(PNG).hexdigest()[:32]
    assert public_url == f"https://img.example.com/images/{digest}.png"
    stored = tmp_path / "images" / f"{digest}.png"
    assert stored.read_bytes() == PNG
    assert calls == [(url, 1024)]


def test_archive_is_idempotent(tmp_path):
    archiver, _ = make_archiver(tmp_path)
    url = "https://dashscope-result-sh.oss-cn-shanghai.aliyuncs.com/a.png"
    first = archiver.archive(url)
    second = archiver.archive(url)
    assert first == second
    assert len(list((tmp_path / "images").iterdir())) == 1


def test_archive_rejects_untrusted_url_before_download(tmp_path):
    archiver, calls = make_archiver(tmp_path)
    with pytest.raises(ArchiveError):
        archiver.archive("https://evil.example/a.png")
    assert calls == []


def test_archive_rejects_too_large_payload(tmp_path):
    archiver, _ = make_archiver(tmp_path, payload=b"x" * 2048, max_bytes=1024)
    with pytest.raises(ArchiveError):
        archiver.archive("https://x.aliyuncs.com/a.png")


def test_archive_rejects_empty_and_unknown_payloads(tmp_path):
    archiver, _ = make_archiver(tmp_path, payload=b"")
    with pytest.raises(ArchiveError):
        archiver.archive("https://x.aliyuncs.com/a.png")
    archiver, _ = make_archiver(tmp_path, payload=b"GIF89a")
    with pytest.raises(ArchiveError):
        archiver.archive("https://x.aliyuncs.com/a.png")


def test_read_roundtrip_and_traversal_rejection(tmp_path):
    archiver, _ = make_archiver(tmp_path)
    public_url = archiver.archive("https://x.aliyuncs.com/a.png")
    name = public_url.rsplit("/", 1)[1]
    data, content_type = archiver.read(name)
    assert data == PNG
    assert content_type == "image/png"
    assert archiver.read("../" + name) is None
    assert archiver.read("missing.png") is None
    assert archiver.read(name + ".extra") is None


def test_archive_dir_is_created(tmp_path):
    target = tmp_path / "nested" / "images"
    ImageArchiver(
        str(target),
        "https://img.example.com",
        downloader=lambda url, limit: PNG,
    )
    assert target.is_dir()
