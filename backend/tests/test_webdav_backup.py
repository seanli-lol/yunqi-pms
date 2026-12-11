"""坚果云 WebDAV 备份工具（scripts/webdav_backup.py）离线全链路单元测试。

通过本地 ThreadingHTTPServer 搭建标准 RFC 4918 WebDAV 桩服务（模拟坚果云 /dav/），
离线覆盖：
  1. Basic Auth 校验与错误提示（401）
  2. 多级目录逐级 MKCOL 幂等创建与 PROPFIND 探测（含中文/编码路径）
  3. 流式 PUT 上传、临时 503 自动重试、HEAD 体积核验及截断异常检测
  4. sync-dir 增量补传（跳过远端已存在等长文件、忽略无关日志）
  5. 30 天保留策略（删除超期 .sql.gz 及配对 .summary.txt、无关文件豁免、至少保留最新 1 份护栏、dry-run）
  6. CLI 子命令（check / upload / sync-dir / list / prune）端到端调用
"""
from __future__ import annotations

import base64
import datetime
import http.server
import importlib.util
import os
import socketserver
import sys
import threading
import urllib.parse
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "webdav_backup.py"


def _load_webdav_module():
    spec = importlib.util.spec_from_file_location("webdav_backup", SCRIPT_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["webdav_backup"] = mod
    spec.loader.exec_module(mod)
    return mod


webdav = _load_webdav_module()


class MockWebDAVState:
    """内存模拟标准 WebDAV 服务端（/dav/ 为根）。"""

    def __init__(self, username: str = "user@example.com", password: str = "app-pass-123") -> None:
        self.username = username
        self.password = password
        self.dirs: set[str] = {"/dav"}
        # normalized path -> bytes
        self.files: dict[str, bytes] = {}
        self.deleted_paths: list[str] = []
        self.fail_put_once: bool = False
        self.corrupt_propfind_size: bool = False
        self.zero_head_length: bool = True  # 模拟坚果云 HEAD 固定返回 Content-Length: 0

    def norm(self, raw_path: str) -> str:
        unq = urllib.parse.unquote(urllib.parse.urlsplit(raw_path).path)
        clean = "/" + "/".join(p for p in unq.split("/") if p)
        return clean

    def is_auth_ok(self, auth_header: str | None) -> bool:
        expected = "Basic " + base64.b64encode(f"{self.username}:{self.password}".encode()).decode("ascii")
        return auth_header == expected

    def add_dir(self, path: str) -> None:
        self.dirs.add(self.norm(path))

    def add_file(self, path: str, content: bytes) -> None:
        n = self.norm(path)
        parent = n.rsplit("/", 1)[0] or "/"
        self.dirs.add(parent)
        self.files[n] = content


class _MockHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


def _make_handler(state: MockWebDAVState):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _require_auth(self) -> bool:
            if not state.is_auth_ok(self.headers.get("Authorization")):
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="jianguoyun"')
                self.send_header("Content-Length", "12")
                self.end_headers()
                self.wfile.write(b"Unauthorized")
                return False
            return True

        def _read_body(self) -> bytes:
            length = int(self.headers.get("Content-Length") or 0)
            return self.rfile.read(length) if length else b""

        def _send_empty(self, status: int, extra_headers: dict[str, str] | None = None) -> None:
            self.send_response(status)
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_PROPFIND(self) -> None:
            if not self._require_auth():
                return
            _ = self._read_body()
            depth = (self.headers.get("Depth") or "0").strip()
            target = state.norm(self.path)

            is_dir = target in state.dirs
            is_file = target in state.files
            if not is_dir and not is_file:
                self._send_empty(404)
                return

            entries: list[tuple[str, bool, int | None]] = []
            if is_dir:
                entries.append((target + "/", True, None))
                if depth == "1":
                    prefix = target + "/"
                    for d in sorted(state.dirs):
                        if d.startswith(prefix) and "/" not in d[len(prefix) :]:
                            entries.append((d + "/", True, None))
                    for fpath, blob in sorted(state.files.items()):
                        if fpath.startswith(prefix) and "/" not in fpath[len(prefix) :]:
                            entries.append((fpath, False, len(blob)))
            else:
                size = len(state.files[target]) + (99 if state.corrupt_propfind_size else 0)
                entries.append((target, False, size))

            blocks = []
            for href, col, size in entries:
                quoted_href = urllib.parse.quote(href, safe="/")
                if col:
                    rt = "<d:resourcetype><d:collection/></d:resourcetype>"
                    sz = ""
                else:
                    rt = "<d:resourcetype/>"
                    sz = f"<d:getcontentlength>{size}</d:getcontentlength>"
                blocks.append(
                    "<d:response>"
                    f"<d:href>{escape(quoted_href)}</d:href>"
                    "<d:propstat><d:prop>"
                    f"{rt}{sz}"
                    "<d:getlastmodified>Mon, 07 Dec 2026 03:00:00 GMT</d:getlastmodified>"
                    "</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat>"
                    "</d:response>"
                )
            xml_bytes = (
                '<?xml version="1.0" encoding="utf-8"?>'
                '<d:multistatus xmlns:d="DAV:">'
                + "".join(blocks)
                + "</d:multistatus>"
            ).encode("utf-8")

            self.send_response(207)
            self.send_header("Content-Type", "application/xml; charset=utf-8")
            self.send_header("Content-Length", str(len(xml_bytes)))
            self.end_headers()
            self.wfile.write(xml_bytes)

        def do_MKCOL(self) -> None:
            if not self._require_auth():
                return
            _ = self._read_body()
            target = state.norm(self.path)
            if target in state.dirs:
                self._send_empty(405)
                return
            if target in state.files:
                self._send_empty(405)
                return
            parent = target.rsplit("/", 1)[0] or "/"
            if parent not in state.dirs:
                self._send_empty(409)
                return
            state.dirs.add(target)
            self._send_empty(201)

        def do_PUT(self) -> None:
            if not self._require_auth():
                return
            data = self._read_body()
            if state.fail_put_once:
                state.fail_put_once = False
                self._send_empty(503)
                return
            target = state.norm(self.path)
            parent = target.rsplit("/", 1)[0] or "/"
            if parent not in state.dirs:
                self._send_empty(409)
                return
            existed = target in state.files
            state.files[target] = data
            self._send_empty(204 if existed else 201)

        def do_HEAD(self) -> None:
            if not self._require_auth():
                return
            target = state.norm(self.path)
            if target not in state.files:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            size = 0 if state.zero_head_length else len(state.files[target])
            self.send_response(200)
            self.send_header("Content-Length", str(size))
            self.end_headers()

        def do_DELETE(self) -> None:
            if not self._require_auth():
                return
            target = state.norm(self.path)
            if target in state.files:
                state.files.pop(target)
                state.deleted_paths.append(target)
                self._send_empty(204)
                return
            self._send_empty(404)

    return Handler


@pytest.fixture()
def mock_webdav():
    state = MockWebDAVState()
    server = _MockHTTPServer(("127.0.0.1", 0), _make_handler(state))
    host, port = server.server_address
    base_url = f"http://{host}:{port}/dav/"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield state, base_url
    finally:
        server.shutdown()
        server.server_close()


def _make_client(
    base_url: str,
    *,
    username: str = "user@example.com",
    password: str = "app-pass-123",
    remote_dir: str = "/yunqi-pms-backups",
    keep_days: int = 30,
) -> webdav.WebDAVClient:
    cfg = webdav.WebDAVConfig(
        url=base_url,
        username=username,
        password=password,
        remote_dir=remote_dir,
        keep_days=keep_days,
        retry_count=3,
        retry_backoff=0.01,
    )
    return webdav.WebDAVClient(cfg)


def test_auth_failure_raises_helpful_error(mock_webdav):
    _, base_url = mock_webdav
    client = _make_client(base_url, password="wrong-password")
    with pytest.raises(webdav.WebDAVRequestError, match="第三方应用密码"):
        client.ensure_remote_dir()


def test_nested_and_unicode_dir_creation_idempotent(mock_webdav):
    state, base_url = mock_webdav
    client = _make_client(base_url, remote_dir="/云栖备份/mysql")
    assert client.ensure_remote_dir() == "/云栖备份/mysql"
    assert "/dav/云栖备份" in state.dirs
    assert "/dav/云栖备份/mysql" in state.dirs
    # 再次调用幂等成功
    assert client.ensure_remote_dir() == "/云栖备份/mysql"


def test_upload_retry_and_propfind_size_verification(mock_webdav, tmp_path: Path):
    state, base_url = mock_webdav
    client = _make_client(base_url)
    client.ensure_remote_dir()

    payload = b"GZIP-SQL-PAYLOAD-" * 300
    f1 = tmp_path / "pms-20261207-030001.sql.gz"
    f1.write_bytes(payload)

    # 模拟坚果云 HEAD 返回 Content-Length: 0 + 注入 1 次 503，自动重试并通过 PROPFIND 核验体积
    state.zero_head_length = True
    state.fail_put_once = True
    res = client.upload_file(f1)
    assert res.status == "uploaded"
    assert res.size == len(payload)
    assert state.files["/dav/yunqi-pms-backups/pms-20261207-030001.sql.gz"] == payload

    # 云端 PROPFIND 返回体积不符必须显式报错
    f2 = tmp_path / "pms-20261207-030002.sql.gz"
    f2.write_bytes(b"second-backup-payload")
    state.corrupt_propfind_size = True
    with pytest.raises(webdav.WebDAVRequestError, match="体积校验失败"):
        client.upload_file(f2)


def test_sync_dir_uploads_missing_and_skips_existing(mock_webdav, tmp_path: Path):
    state, base_url = mock_webdav
    client = _make_client(base_url)
    state.add_dir("/dav/yunqi-pms-backups")

    local_dir = tmp_path / "backups"
    local_dir.mkdir()

    f1 = local_dir / "pms-20261205-030001.sql.gz"
    s1 = local_dir / "pms-20261205-030001.summary.txt"
    f1.write_bytes(b"day1-gzip")
    s1.write_text("day1 summary", encoding="utf-8")
    state.add_file(f"/dav/yunqi-pms-backups/{f1.name}", f1.read_bytes())
    state.add_file(f"/dav/yunqi-pms-backups/{s1.name}", s1.read_bytes())

    f2 = local_dir / "pms-20261206-030001.sql.gz"
    s2 = local_dir / "pms-20261206-030001.summary.txt"
    f3 = local_dir / "pms-20261207-030001.sql.gz"
    unrelated = local_dir / "backup.log"
    f2.write_bytes(b"day2-gzip")
    s2.write_text("day2 summary", encoding="utf-8")
    f3.write_bytes(b"day3-gzip")
    unrelated.write_text("log", encoding="utf-8")

    summary = client.sync_dir(local_dir, prefix="pms", prune=False)
    assert [u.name for u in summary["uploaded"]] == [f2.name, s2.name, f3.name]
    assert sorted(summary["skipped"]) == sorted([f1.name, s1.name])
    assert "/dav/yunqi-pms-backups/backup.log" not in state.files


def test_prune_backups_retention_and_safety_guard(mock_webdav):
    state, base_url = mock_webdav
    client = _make_client(base_url, keep_days=30)
    state.add_dir("/dav/yunqi-pms-backups")

    base = "/dav/yunqi-pms-backups"
    state.add_file(f"{base}/pms-20261001-030000.sql.gz", b"old1")
    state.add_file(f"{base}/pms-20261001-030000.summary.txt", b"old1s")
    state.add_file(f"{base}/pms-20261101-030000.sql.gz", b"old2")
    state.add_file(f"{base}/pms-20261101-030000.summary.txt", b"old2s")
    state.add_file(f"{base}/pms-20261120-030000.sql.gz", b"recent1")
    state.add_file(f"{base}/pms-20261207-030000.sql.gz", b"recent2")
    state.add_file(f"{base}/README.txt", b"keep me")
    state.add_file(f"{base}/other-20200101-000000.sql.gz", b"other prefix")

    now = datetime.datetime(2026, 12, 7, 12, 0, 0)

    # dry-run 不实际删除
    dry = client.prune_backups(prefix="pms", keep_days=30, dry_run=True, now=now)
    assert dry["kept_backups"] == 2
    assert set(dry["deleted_files"]) == {
        "pms-20261001-030000.sql.gz",
        "pms-20261001-030000.summary.txt",
        "pms-20261101-030000.sql.gz",
        "pms-20261101-030000.summary.txt",
    }
    assert state.deleted_paths == []

    # 正式清理
    res = client.prune_backups(prefix="pms", keep_days=30, dry_run=False, now=now)
    assert res["kept_backups"] == 2
    assert f"{base}/pms-20261001-030000.sql.gz" not in state.files
    assert f"{base}/pms-20261001-030000.summary.txt" not in state.files
    assert f"{base}/pms-20261101-030000.sql.gz" not in state.files
    assert f"{base}/pms-20261101-030000.summary.txt" not in state.files
    assert f"{base}/pms-20261120-030000.sql.gz" in state.files
    assert f"{base}/pms-20261207-030000.sql.gz" in state.files
    assert f"{base}/README.txt" in state.files
    assert f"{base}/other-20200101-000000.sql.gz" in state.files

    # 安全护栏：全部超期时仍强制保留最新 1 份
    far_future = datetime.datetime(2027, 12, 7, 12, 0, 0)
    res2 = client.prune_backups(prefix="pms", keep_days=30, dry_run=False, now=far_future)
    assert res2["kept_backups"] == 1
    assert f"{base}/pms-20261207-030000.sql.gz" in state.files
    assert f"{base}/pms-20261120-030000.sql.gz" not in state.files


def test_cli_end_to_end_with_env_file(mock_webdav, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state, base_url = mock_webdav
    for key in list(os.environ):
        if key.startswith("WEBDAV_"):
            monkeypatch.delenv(key, raising=False)

    env_file = tmp_path / ".webdav-backup.env"
    env_file.write_text(
        "\n".join(
            [
                f"WEBDAV_URL={base_url}",
                "WEBDAV_USERNAME=user@example.com",
                "WEBDAV_PASSWORD=app-pass-123",
                "WEBDAV_REMOTE_DIR=/yunqi-pms-backups",
                "WEBDAV_KEEP_DAYS=30",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    assert webdav.main(["--env-file", str(env_file), "check"]) == 0

    backup_dir = tmp_path / "local-backups"
    backup_dir.mkdir()
    (backup_dir / "pms-20261207-030001.sql.gz").write_bytes(b"gzip-cli-data")
    (backup_dir / "pms-20261207-030001.summary.txt").write_text("tables: 10\n", encoding="utf-8")

    assert webdav.main(["--env-file", str(env_file), "sync-dir", str(backup_dir)]) == 0
    assert webdav.main(["--env-file", str(env_file), "list"]) == 0
    assert webdav.main(["--env-file", str(env_file), "prune", "--dry-run"]) == 0

    assert state.files["/dav/yunqi-pms-backups/pms-20261207-030001.sql.gz"] == b"gzip-cli-data"
    assert state.files["/dav/yunqi-pms-backups/pms-20261207-030001.summary.txt"] == b"tables: 10\n"


def test_security_guards_https_and_path_traversal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for key in list(os.environ):
        if key.startswith("WEBDAV_"):
            monkeypatch.delenv(key, raising=False)
    # 拒绝公网明文 http://
    env_http = tmp_path / ".http.env"
    env_http.write_text(
        "WEBDAV_URL=http://dav.jianguoyun.com/dav/\nWEBDAV_USERNAME=u\nWEBDAV_PASSWORD=p\n",
        encoding="utf-8",
    )
    with pytest.raises(webdav.WebDAVConfigError, match="https://"):
        webdav.WebDAVConfig.from_env(env_http)
    # 拒绝路径遍历段 ..
    with pytest.raises(webdav.WebDAVConfigError, match="相对路径"):
        webdav.normalize_remote_dir("/yunqi/../escape")
