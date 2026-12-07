import hashlib

from solarminer_gateway import updates


class _Response:
    def __init__(self, content: bytes):
        self.content = content
        self.read_once = False

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def geturl(self):
        return "https://github.com/owner/repo/releases/download/gateway-v1/pkg.deb"

    def read(self, _size):
        if self.read_once:
            return b""
        self.read_once = True
        return self.content


def test_package_download_allows_temporary_20_second_network_pauses(tmp_path, monkeypatch):
    content = b"signed package payload"
    calls = {}

    def open_url(_request, origins, *, timeout):
        calls.update(origins=origins, timeout=timeout)
        return _Response(content)

    monkeypatch.setattr(updates, "open_allowed_https_url", open_url)
    manifest = {
        "package_url": "https://github.com/owner/repo/releases/download/gateway-v1/pkg.deb",
        "package_name": "pkg.deb",
        "package_size": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
    }

    path = updates.download_and_verify_package(manifest, tmp_path, {"https://github.com"})

    assert calls == {"origins": {"https://github.com"}, "timeout": 60}
    assert path.read_bytes() == content
