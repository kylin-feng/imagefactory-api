"""Optional local mirror for provider images.

DashScope result URLs are signed object-storage links with a limited lifetime.
When ``IMAGE_ARCHIVE_DIR`` and ``PUBLIC_BASE_URL`` are configured the service
downloads each successful image once, stores it under a content-addressed name
and serves it from ``GET /images/<name>``.  Downloads are restricted to known
provider hosts and capped in size to avoid SSRF and disk-fill abuse.
"""
from __future__ import annotations

import hashlib
import os
import re
import tempfile
import urllib.error
import urllib.request
from typing import Callable, Optional, Tuple

from .validation import DEFAULT_IMAGE_HOST_SUFFIXES, is_allowed_image_url

MAX_IMAGE_BYTES = 10 * 1024 * 1024
PUBLIC_NAME_RE = re.compile(r"^[0-9a-f]{32}\.(png|jpg|webp)$")
_CONTENT_TYPES = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "webp": "image/webp",
}


class ArchiveError(RuntimeError):
    pass


def sniff_extension(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    raise ArchiveError("unsupported image format")


def _default_download(url: str, max_bytes: int, timeout: int = 20) -> bytes:
    class _SafeRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            if not is_allowed_image_url(newurl):
                raise urllib.error.HTTPError(
                    req.full_url, code, "redirect to untrusted host", headers, fp
                )
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    opener = urllib.request.build_opener(_SafeRedirect)
    request = urllib.request.Request(
        url, headers={"User-Agent": "imagefactory-api/1.0"}
    )
    with opener.open(request, timeout=timeout) as response:
        final_url = response.geturl()
        if not is_allowed_image_url(final_url):
            raise ArchiveError("redirected to an untrusted host")
        raw = response.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ArchiveError("image exceeds the archive size limit")
    return raw


class ImageArchiver:
    def __init__(
        self,
        archive_dir: str,
        public_base_url: str,
        *,
        downloader: Callable[[str, int], bytes] = _default_download,
        allowed_hosts=DEFAULT_IMAGE_HOST_SUFFIXES,
        max_bytes: int = MAX_IMAGE_BYTES,
    ) -> None:
        self.archive_dir = os.path.abspath(archive_dir)
        self.public_base_url = public_base_url.rstrip("/")
        self._downloader = downloader
        self._allowed_hosts = tuple(allowed_hosts)
        self._max_bytes = max_bytes
        os.makedirs(self.archive_dir, exist_ok=True)

    def archive(self, url: str) -> str:
        if not is_allowed_image_url(url, self._allowed_hosts):
            raise ArchiveError("image URL is not an allowed provider host")
        data = self._downloader(url, self._max_bytes)
        if not isinstance(data, (bytes, bytearray)):
            raise ArchiveError("downloader returned no bytes")
        data = bytes(data)
        if not data:
            raise ArchiveError("empty image")
        if len(data) > self._max_bytes:
            raise ArchiveError("image exceeds the archive size limit")
        extension = sniff_extension(data)
        digest = hashlib.sha256(data).hexdigest()[:32]
        name = f"{digest}.{extension}"
        target = os.path.join(self.archive_dir, name)
        if not os.path.exists(target):
            fd, tmp_path = tempfile.mkstemp(
                prefix=".tmp-", suffix=".part", dir=self.archive_dir
            )
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp_path, target)
            finally:
                if os.path.exists(tmp_path):
                    os.unlink(tmp_path)
        return f"{self.public_base_url}/images/{name}"

    def read(self, name: str) -> Optional[Tuple[bytes, str]]:
        if not PUBLIC_NAME_RE.match(name):
            return None
        path = os.path.join(self.archive_dir, name)
        if not os.path.isfile(path):
            return None
        with open(path, "rb") as handle:
            data = handle.read(self._max_bytes + 1)
        if len(data) > self._max_bytes:
            return None
        extension = name.rsplit(".", 1)[1]
        return data, _CONTENT_TYPES[extension]
