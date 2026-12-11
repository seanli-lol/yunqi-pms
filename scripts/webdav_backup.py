#!/usr/bin/env python3
"""云栖 PMS · 坚果云 WebDAV 数据库异地备份工具

基于标准 WebDAV 协议（RFC 4918，默认适配坚果云 https://dav.jianguoyun.com/dav/，
也兼容任意标准 WebDAV 服务），仅使用 Python 3 标准库实现（零第三方依赖，
Ubuntu / macOS 宿主机开箱即用）。

常用子命令：
  python3 scripts/webdav_backup.py check                  # 校验账号密码与云端目录连通性
  python3 scripts/webdav_backup.py upload <file...>       # 上传指定备份文件并清理云端超期备份
  python3 scripts/webdav_backup.py sync-dir <dir>         # 补传本地目录缺失备份并清理云端超期备份
  python3 scripts/webdav_backup.py list                   # 列出云端备份目录现有文件
  python3 scripts/webdav_backup.py prune [--dry-run]      # 清理云端超期备份（坚果云自动进回收站）

配置加载优先级：shell 环境变量 > scripts/.webdav-backup.env > 代码默认值。
"""
from __future__ import annotations

import argparse
import base64
import dataclasses
import datetime
import http.client
import os
import posixpath
import re
import ssl
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_ENV_FILE = SCRIPT_DIR / ".webdav-backup.env"
DEFAULT_WEBDAV_URL = "https://dav.jianguoyun.com/dav/"
DEFAULT_REMOTE_DIR = "/yunqi-pms-backups"
DEFAULT_KEEP_DAYS = 30
DEFAULT_TIMEOUT = 60.0
DEFAULT_RETRY_COUNT = 3
DEFAULT_RETRY_BACKOFF = 2.0
STREAM_CHUNK_SIZE = 1024 * 1024  # 1 MiB 流式发送，恒定低内存

DAV_NS = "{DAV:}"
PROPFIND_BODY = (
    b'<?xml version="1.0" encoding="utf-8"?>\n'
    b'<d:propfind xmlns:d="DAV:">\n'
    b"  <d:prop>\n"
    b"    <d:resourcetype/>\n"
    b"    <d:getcontentlength/>\n"
    b"    <d:getlastmodified/>\n"
    b"  </d:prop>\n"
    b"</d:propfind>\n"
)

# 仅匹配受控命名的数据库备份文件，绝不误删用户手动放入目录的其他文件
BACKUP_FILE_RE_TEMPLATE = r"^{prefix}-(\d{{8}})-(\d{{6}})\.sql\.gz$"


def log(msg: str) -> None:
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] [webdav] {msg}", flush=True)


class WebDAVError(RuntimeError):
    """WebDAV 备份工具基础异常。"""


class WebDAVConfigError(WebDAVError):
    """配置缺失或非法。"""


class WebDAVRequestError(WebDAVError):
    """WebDAV HTTP 请求失败。"""

    def __init__(self, message: str, *, status: int | None = None, body: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.body = body


def load_env_file(env_path: Path) -> None:
    """加载本地 .env 文件，已存在于 os.environ 的变量不被覆盖。"""
    if not env_path.is_file():
        return
    with env_path.open("r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            if key:
                os.environ.setdefault(key, value)


def normalize_remote_dir(path: str) -> str:
    cleaned = (path or "").strip()
    if not cleaned or cleaned == "/":
        return "/"
    parts = [p for p in cleaned.split("/") if p]
    if any(p in (".", "..") or "\\" in p for p in parts):
        raise WebDAVConfigError(f"远端目录路径非法（不允许相对路径段）：{path}")
    return "/" + "/".join(parts) if parts else "/"


@dataclasses.dataclass
class WebDAVConfig:
    url: str
    username: str
    password: str
    remote_dir: str = DEFAULT_REMOTE_DIR
    keep_days: int = DEFAULT_KEEP_DAYS
    timeout: float = DEFAULT_TIMEOUT
    retry_count: int = DEFAULT_RETRY_COUNT
    retry_backoff: float = DEFAULT_RETRY_BACKOFF

    @classmethod
    def from_env(cls, env_file: Path | None = None) -> "WebDAVConfig":
        target_env = env_file or Path(os.environ.get("WEBDAV_ENV_FILE", str(DEFAULT_ENV_FILE)))
        load_env_file(target_env)

        url = os.environ.get("WEBDAV_URL", DEFAULT_WEBDAV_URL).strip()
        if not url.endswith("/"):
            url += "/"
        username = os.environ.get("WEBDAV_USERNAME", "").strip()
        password = os.environ.get("WEBDAV_PASSWORD", "").strip()

        missing = [
            k
            for k, v in (("WEBDAV_USERNAME", username), ("WEBDAV_PASSWORD", password))
            if not v
        ]
        if missing:
            raise WebDAVConfigError(
                f"缺少必要配置：{'、'.join(missing)}（请在 {target_env} 或环境变量中配置）"
            )

        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise WebDAVConfigError(f"WEBDAV_URL 格式无效：{url}")
        allow_http = os.environ.get("WEBDAV_ALLOW_INSECURE_HTTP", "").lower() in ("1", "true", "yes", "on")
        is_local = parsed.hostname in ("localhost", "127.0.0.1", "::1")
        if parsed.scheme == "http" and not (is_local or allow_http):
            raise WebDAVConfigError(
                f"WEBDAV_URL 必须使用 https://（避免明文传输 Basic Auth 与数据库备份）：{url}"
            )

        remote_dir = normalize_remote_dir(os.environ.get("WEBDAV_REMOTE_DIR", DEFAULT_REMOTE_DIR))

        try:
            keep_days = int(os.environ.get("WEBDAV_KEEP_DAYS", str(DEFAULT_KEEP_DAYS)))
            timeout = float(os.environ.get("WEBDAV_TIMEOUT", str(DEFAULT_TIMEOUT)))
            retry_count = int(os.environ.get("WEBDAV_RETRY_COUNT", str(DEFAULT_RETRY_COUNT)))
            retry_backoff = float(os.environ.get("WEBDAV_RETRY_BACKOFF", str(DEFAULT_RETRY_BACKOFF)))
        except ValueError as exc:
            raise WebDAVConfigError(f"数值配置项格式错误：{exc}") from exc

        if keep_days < 1:
            raise WebDAVConfigError("WEBDAV_KEEP_DAYS 必须 >= 1")

        return cls(
            url=url,
            username=username,
            password=password,
            remote_dir=remote_dir,
            keep_days=keep_days,
            timeout=timeout,
            retry_count=max(1, retry_count),
            retry_backoff=max(0.0, retry_backoff),
        )


@dataclasses.dataclass
class RemoteEntry:
    name: str
    is_dir: bool
    size: int | None = None
    last_modified: str = ""


@dataclasses.dataclass
class UploadResult:
    name: str
    size: int
    status: str  # "uploaded" | "skipped_exists"


def _is_retryable_status(status: int | None) -> bool:
    return status in (429, 500, 502, 503, 504)


class WebDAVClient:
    """标准 WebDAV 客户端（纯 Python 3 标准库实现，默认适配坚果云）。"""

    def __init__(self, config: WebDAVConfig) -> None:
        self.config = config
        parsed = urllib.parse.urlsplit(config.url)
        self._scheme = parsed.scheme
        self._host = parsed.hostname or ""
        self._port = parsed.port or (443 if self._scheme == "https" else 80)
        self._base_path = parsed.path.rstrip("/")
        raw_auth = f"{config.username}:{config.password}".encode("utf-8")
        self._auth_header = "Basic " + base64.b64encode(raw_auth).decode("ascii")
        self._ssl_ctx = ssl.create_default_context()

    def _build_path(self, rel_path: str, *, trailing_slash: bool = False) -> str:
        segments = [p for p in rel_path.strip("/").split("/") if p]
        if any(seg in (".", "..") or "\\" in seg for seg in segments):
            raise WebDAVError(f"非法的 WebDAV 路径段：{rel_path}")
        quoted = [urllib.parse.quote(seg, safe="") for seg in segments]
        parts = [self._base_path] if self._base_path else []
        parts.extend(quoted)
        full = "/".join(parts)
        if not full.startswith("/"):
            full = "/" + full
        if trailing_slash and not full.endswith("/"):
            full += "/"
        return full

    def _open_conn(self) -> http.client.HTTPConnection:
        if self._scheme == "https":
            return http.client.HTTPSConnection(
                self._host, self._port, timeout=self.config.timeout, context=self._ssl_ctx
            )
        return http.client.HTTPConnection(self._host, self._port, timeout=self.config.timeout)

    def _request(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        file_path: Path | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        req_headers: dict[str, str] = {
            "Authorization": self._auth_header,
            "User-Agent": "yunqi-pms-backup/1.0",
        }
        if headers:
            req_headers.update(headers)

        content_length = 0
        if file_path is not None:
            content_length = file_path.stat().st_size
            req_headers["Content-Length"] = str(content_length)
        elif body is not None:
            content_length = len(body)
            req_headers["Content-Length"] = str(content_length)

        last_err: Exception | None = None
        for attempt in range(1, self.config.retry_count + 1):
            conn: http.client.HTTPConnection | None = None
            try:
                conn = self._open_conn()
                conn.putrequest(method, path)
                for k, v in req_headers.items():
                    conn.putheader(k, v)
                conn.endheaders()

                if file_path is not None and content_length > 0:
                    with file_path.open("rb") as fh:
                        while True:
                            chunk = fh.read(STREAM_CHUNK_SIZE)
                            if not chunk:
                                break
                            conn.send(chunk)
                elif body:
                    conn.send(body)

                resp = conn.getresponse()
                # 响应体读取设 4 MiB 上限，防止异常/恶意超大 XML 导致内存耗尽
                max_resp = 4 * 1024 * 1024
                resp_body = resp.read(max_resp + 1)
                if len(resp_body) > max_resp:
                    raise WebDAVRequestError(f"WebDAV {method} {path} 响应体超过 4 MiB 上限", status=resp.status)
                resp_headers = {k.lower(): v for k, v in resp.getheaders()}
                if _is_retryable_status(resp.status) and attempt < self.config.retry_count:
                    last_err = WebDAVRequestError(
                        f"WebDAV {method} {path} 临时失败 (HTTP {resp.status})",
                        status=resp.status,
                        body=resp_body.decode("utf-8", errors="replace")[:300],
                    )
                    time.sleep(self.config.retry_backoff * attempt)
                    continue
                return resp.status, resp_headers, resp_body
            except (http.client.HTTPException, TimeoutError, OSError) as exc:
                last_err = WebDAVRequestError(f"WebDAV {method} {path} 网络异常：{exc}")
                if attempt < self.config.retry_count:
                    time.sleep(self.config.retry_backoff * attempt)
                    continue
                raise last_err from exc
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
        assert last_err is not None
        raise last_err

    def _check_auth_failure(self, status: int, method: str, path: str, body: bytes) -> None:
        if status in (401, 403):
            snippet = body.decode("utf-8", errors="replace").strip()[:200]
            raise WebDAVRequestError(
                f"WebDAV 认证或权限失败 ({method} {path}, HTTP {status})。"
                f"请检查 WEBDAV_USERNAME（注册邮箱）与 WEBDAV_PASSWORD（坚果云第三方应用密码，非登录密码）。"
                + (f" 服务端响应：{snippet}" if snippet else ""),
                status=status,
                body=snippet,
            )

    def ensure_remote_dir(self, remote_dir: str | None = None) -> str:
        target = normalize_remote_dir(remote_dir if remote_dir is not None else self.config.remote_dir)
        if target == "/":
            # 校验根目录连通性与认证
            root_path = self._build_path("/", trailing_slash=True)
            status, _, body = self._request(
                "PROPFIND",
                root_path,
                headers={"Depth": "0", "Content-Type": "application/xml; charset=utf-8"},
                body=PROPFIND_BODY,
            )
            self._check_auth_failure(status, "PROPFIND", root_path, body)
            if status not in (200, 207):
                raise WebDAVRequestError(
                    f"无法访问 WebDAV 根目录 {root_path} (HTTP {status})", status=status
                )
            return "/"

        # 1) 优先探测目标目录是否已存在
        target_path = self._build_path(target, trailing_slash=True)
        status, _, body = self._request(
            "PROPFIND",
            target_path,
            headers={"Depth": "0", "Content-Type": "application/xml; charset=utf-8"},
            body=PROPFIND_BODY,
        )
        self._check_auth_failure(status, "PROPFIND", target_path, body)
        if status in (200, 207):
            entries = self._parse_propfind(body, target_path, include_self=True)
            if entries and not entries[0].is_dir:
                raise WebDAVError(f"远端路径 {target} 已存在同名非目录文件，请更换 WEBDAV_REMOTE_DIR")
            return target
        if status != 404:
            raise WebDAVRequestError(
                f"探测远端目录 {target} 失败 (HTTP {status})",
                status=status,
                body=body.decode("utf-8", errors="replace")[:200],
            )

        # 2) 不存在则逐级 MKCOL 创建
        cur = ""
        for seg in [p for p in target.split("/") if p]:
            cur = f"{cur}/{seg}"
            seg_path = self._build_path(cur, trailing_slash=True)
            st, _, resp_body = self._request("MKCOL", seg_path)
            self._check_auth_failure(st, "MKCOL", seg_path, resp_body)
            # 201=新建成功；405/200/204/301=目录已存在（幂等）
            if st not in (200, 201, 204, 301, 405):
                raise WebDAVRequestError(
                    f"创建远端目录 {cur} 失败 (HTTP {st})",
                    status=st,
                    body=resp_body.decode("utf-8", errors="replace")[:200],
                )
        return target

    def _parse_propfind(
        self, xml_bytes: bytes, req_path: str, *, include_self: bool = False
    ) -> list[RemoteEntry]:
        if not xml_bytes.strip():
            return []
        try:
            root = ET.fromstring(xml_bytes)
        except ET.ParseError as exc:
            raise WebDAVRequestError(f"解析 WebDAV PROPFIND XML 响应失败：{exc}") from exc

        req_norm = urllib.parse.unquote(req_path).rstrip("/")
        entries: list[RemoteEntry] = []

        for resp in root.findall(f".//{DAV_NS}response"):
            href_el = resp.find(f"{DAV_NS}href")
            if href_el is None or not href_el.text:
                continue
            href_path = urllib.parse.unquote(urllib.parse.urlsplit(href_el.text.strip()).path).rstrip("/")
            if not include_self and href_path == req_norm:
                continue

            # 优先选取 HTTP 200 的 propstat
            prop_el = None
            for ps in resp.findall(f"{DAV_NS}propstat"):
                status_el = ps.find(f"{DAV_NS}status")
                status_text = (status_el.text or "") if status_el is not None else ""
                if " 200 " in status_text or prop_el is None:
                    candidate = ps.find(f"{DAV_NS}prop")
                    if candidate is not None:
                        prop_el = candidate
                        if " 200 " in status_text:
                            break

            is_dir = False
            size: int | None = None
            last_modified = ""
            if prop_el is not None:
                rt = prop_el.find(f"{DAV_NS}resourcetype")
                if rt is not None and rt.find(f"{DAV_NS}collection") is not None:
                    is_dir = True
                len_el = prop_el.find(f"{DAV_NS}getcontentlength")
                if len_el is not None and len_el.text and len_el.text.strip().isdigit():
                    size = int(len_el.text.strip())
                lm_el = prop_el.find(f"{DAV_NS}getlastmodified")
                if lm_el is not None and lm_el.text:
                    last_modified = lm_el.text.strip()

            name = posixpath.basename(href_path) if href_path else "/"
            entries.append(RemoteEntry(name=name, is_dir=is_dir, size=size, last_modified=last_modified))

        return entries

    def list_files(self, remote_dir: str | None = None) -> list[RemoteEntry]:
        target = normalize_remote_dir(remote_dir if remote_dir is not None else self.config.remote_dir)
        req_path = self._build_path(target, trailing_slash=True)
        status, _, body = self._request(
            "PROPFIND",
            req_path,
            headers={"Depth": "1", "Content-Type": "application/xml; charset=utf-8"},
            body=PROPFIND_BODY,
        )
        self._check_auth_failure(status, "PROPFIND", req_path, body)
        if status not in (200, 207):
            raise WebDAVRequestError(
                f"列举远端目录 {target} 失败 (HTTP {status})",
                status=status,
                body=body.decode("utf-8", errors="replace")[:200],
            )
        entries = self._parse_propfind(body, req_path, include_self=False)
        files = [e for e in entries if not e.is_dir]
        files.sort(key=lambda e: e.name, reverse=True)
        return files

    def _remote_file_size(self, file_url_path: str) -> int | None:
        # 优先使用标准 WebDAV PROPFIND Depth: 0 读取 <d:getcontentlength>：
        # 坚果云等部分服务的 HEAD 响应固定返回 Content-Length: 0，不能作为文件体积依据。
        pf_status, _, pf_body = self._request(
            "PROPFIND",
            file_url_path,
            headers={"Depth": "0", "Content-Type": "application/xml; charset=utf-8"},
            body=PROPFIND_BODY,
        )
        if pf_status in (200, 207):
            items = self._parse_propfind(pf_body, file_url_path, include_self=True)
            if items and items[0].size is not None:
                return items[0].size
        status, headers, _ = self._request("HEAD", file_url_path)
        if status == 200 and headers.get("content-length", "").isdigit():
            val = int(headers["content-length"])
            if val > 0:
                return val
        return None

    def upload_file(self, local_path: Path, remote_dir: str | None = None) -> UploadResult:
        if not local_path.is_file():
            raise WebDAVError(f"待上传文件不存在：{local_path}")

        target = normalize_remote_dir(remote_dir if remote_dir is not None else self.config.remote_dir)
        file_size = local_path.stat().st_size
        rel_file = f"{target.rstrip('/')}/{local_path.name}" if target != "/" else f"/{local_path.name}"
        file_url_path = self._build_path(rel_file, trailing_slash=False)

        status, _, body = self._request(
            "PUT",
            file_url_path,
            headers={"Content-Type": "application/octet-stream"},
            file_path=local_path,
        )
        self._check_auth_failure(status, "PUT", file_url_path, body)
        if status not in (200, 201, 204):
            raise WebDAVRequestError(
                f"上传文件 {local_path.name} 失败 (HTTP {status})",
                status=status,
                body=body.decode("utf-8", errors="replace")[:200],
            )

        # 上传完成后核验云端字节数，防止静默截断
        remote_size = self._remote_file_size(file_url_path)
        if remote_size is not None and remote_size != file_size:
            raise WebDAVRequestError(
                f"云端体积校验失败：{local_path.name} 本地 {file_size} B ≠ 云端 {remote_size} B"
            )

        return UploadResult(name=local_path.name, size=file_size, status="uploaded")

    def delete_file(self, filename: str, remote_dir: str | None = None) -> None:
        target = normalize_remote_dir(remote_dir if remote_dir is not None else self.config.remote_dir)
        rel_file = f"{target.rstrip('/')}/{filename}" if target != "/" else f"/{filename}"
        file_url_path = self._build_path(rel_file, trailing_slash=False)
        status, _, body = self._request("DELETE", file_url_path)
        self._check_auth_failure(status, "DELETE", file_url_path, body)
        if status not in (200, 204, 404):
            raise WebDAVRequestError(
                f"删除远端文件 {filename} 失败 (HTTP {status})",
                status=status,
                body=body.decode("utf-8", errors="replace")[:200],
            )

    # ---- 高层备份编排 ----

    def prune_backups(
        self,
        *,
        remote_dir: str | None = None,
        prefix: str = "pms",
        keep_days: int | None = None,
        dry_run: bool = False,
        now: datetime.datetime | None = None,
    ) -> dict[str, Any]:
        days = keep_days if keep_days is not None else self.config.keep_days
        current = now or datetime.datetime.now()
        cutoff = current - datetime.timedelta(days=days)
        pattern = re.compile(BACKUP_FILE_RE_TEMPLATE.format(prefix=re.escape(prefix)))

        files = self.list_files(remote_dir)
        files_by_name = {f.name: f for f in files}

        matched: list[tuple[datetime.datetime, RemoteEntry]] = []
        for entry in files:
            m = pattern.match(entry.name)
            if not m:
                continue
            try:
                ts = datetime.datetime.strptime(f"{m.group(1)}-{m.group(2)}", "%Y%m%d-%H%M%S")
            except ValueError:
                continue
            matched.append((ts, entry))

        # 最新在前；无论是否超期，始终保留最新至少 1 份，防止停跑超过保留期后云端被清空
        matched.sort(key=lambda pair: pair[0], reverse=True)
        deleted_names: list[str] = []
        kept_count = 0

        for idx, (ts, entry) in enumerate(matched):
            if idx == 0 or ts >= cutoff:
                kept_count += 1
                continue
            if not dry_run:
                self.delete_file(entry.name, remote_dir)
            deleted_names.append(entry.name)

            summary_name = entry.name[: -len(".sql.gz")] + ".summary.txt"
            if summary_name in files_by_name:
                if not dry_run:
                    self.delete_file(summary_name, remote_dir)
                deleted_names.append(summary_name)

        return {
            "total_backups": len(matched),
            "kept_backups": kept_count,
            "deleted_files": deleted_names,
            "keep_days": days,
            "dry_run": dry_run,
        }

    def sync_dir(
        self,
        local_dir: Path,
        *,
        remote_dir: str | None = None,
        prefix: str = "pms",
        prune: bool = True,
        keep_days: int | None = None,
    ) -> dict[str, Any]:
        if not local_dir.is_dir():
            raise WebDAVError(f"本地备份目录不存在：{local_dir}")

        target = self.ensure_remote_dir(remote_dir)
        pattern = re.compile(BACKUP_FILE_RE_TEMPLATE.format(prefix=re.escape(prefix)))
        remote_files = {f.name: f for f in self.list_files(target)}

        local_candidates: list[Path] = []
        for entry in sorted(local_dir.iterdir(), key=lambda p: p.name):
            if not entry.is_file():
                continue
            if pattern.match(entry.name):
                local_candidates.append(entry)
                summary = entry.with_name(entry.name[: -len(".sql.gz")] + ".summary.txt")
                if summary.is_file():
                    local_candidates.append(summary)

        uploaded: list[UploadResult] = []
        skipped: list[str] = []

        for path in local_candidates:
            existing = remote_files.get(path.name)
            local_size = path.stat().st_size
            if existing is not None and existing.size is not None and existing.size == local_size:
                skipped.append(path.name)
                continue
            res = self.upload_file(path, target)
            uploaded.append(res)
            log(f"已上传 {res.name}（{_fmt_bytes(res.size)}）")

        prune_result = None
        if prune:
            prune_result = self.prune_backups(
                remote_dir=target,
                prefix=prefix,
                keep_days=keep_days,
            )
            if prune_result["deleted_files"]:
                log(
                    f"云端过期清理：已删除 {len(prune_result['deleted_files'])} 个文件"
                    f"（坚果云自动保留在回收站；保留 {prune_result['keep_days']} 天，"
                    f"当前云端留存 {prune_result['kept_backups']} 份）"
                )

        return {
            "uploaded": uploaded,
            "skipped": skipped,
            "prune": prune_result,
        }


def _fmt_bytes(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{n} B"


# ---- CLI 入口 ----


def cmd_check(client: WebDAVClient, _args: argparse.Namespace) -> int:
    target = client.ensure_remote_dir()
    files = client.list_files(target)
    backups = [f for f in files if f.name.endswith(".sql.gz")]
    log(
        f"连通性正常：服务={client.config.url}，账号={client.config.username}，"
        f"目录={target}，现有备份 {len(backups)} 份"
    )
    return 0


def cmd_upload(client: WebDAVClient, args: argparse.Namespace) -> int:
    target = client.ensure_remote_dir()
    remote_files = {f.name: f for f in client.list_files(target)}
    uploaded_cnt = 0
    skipped_cnt = 0

    for raw in args.files:
        path = Path(raw).expanduser().resolve()
        if not path.is_file():
            raise WebDAVError(f"待上传文件不存在：{path}")
        existing = remote_files.get(path.name)
        if not args.force and existing is not None and (existing.size is None or existing.size == path.stat().st_size):
            skipped_cnt += 1
            log(f"云端已存在同名等长文件，跳过：{path.name}")
            continue
        res = client.upload_file(path, target)
        uploaded_cnt += 1
        log(f"上传完成：{res.name}（{_fmt_bytes(res.size)}）")

    if not args.no_prune:
        prune_res = client.prune_backups(remote_dir=target, prefix=args.prefix)
        if prune_res["deleted_files"]:
            log(
                f"云端过期清理：删除 {len(prune_res['deleted_files'])} 个文件"
                f"（保留 {prune_res['keep_days']} 天，留存 {prune_res['kept_backups']} 份）"
            )

    log(f"本次上传 {uploaded_cnt} 个文件，跳过 {skipped_cnt} 个已存在文件")
    return 0


def cmd_sync_dir(client: WebDAVClient, args: argparse.Namespace) -> int:
    summary = client.sync_dir(
        Path(args.dir).expanduser().resolve(),
        prefix=args.prefix,
        prune=not args.no_prune,
    )
    log(
        f"同步完成：新上传 {len(summary['uploaded'])} 个文件，"
        f"云端已有跳过 {len(summary['skipped'])} 个文件"
    )
    return 0


def cmd_list(client: WebDAVClient, _args: argparse.Namespace) -> int:
    target = client.ensure_remote_dir()
    files = client.list_files(target)
    log(f"目录 {target} 共 {len(files)} 个文件：")
    for f in files:
        size = _fmt_bytes(f.size) if f.size is not None else "-"
        print(f"  {f.name:40s}  {size:>10s}  {f.last_modified}")
    return 0


def cmd_prune(client: WebDAVClient, args: argparse.Namespace) -> int:
    target = client.ensure_remote_dir()
    res = client.prune_backups(
        remote_dir=target,
        prefix=args.prefix,
        keep_days=args.keep_days,
        dry_run=args.dry_run,
    )
    mode = "（预演 dry-run，未实际删除）" if args.dry_run else ""
    log(
        f"云端清理完成{mode}：共扫描 {res['total_backups']} 份备份，"
        f"保留 {res['kept_backups']} 份，待清理 {len(res['deleted_files'])} 个文件"
    )
    for name in res["deleted_files"]:
        print(f"  - {name}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="webdav_backup.py",
        description="云栖 PMS · 坚果云 WebDAV 数据库异地备份工具",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help=f"配置文件路径（默认 {DEFAULT_ENV_FILE}）",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser("check", help="校验 WebDAV 账号、应用密码与云端目录连通性")
    p_check.set_defaults(func=cmd_check)

    p_upload = sub.add_parser("upload", help="上传指定文件到 WebDAV 备份目录")
    p_upload.add_argument("files", nargs="+", help="待上传的本地文件路径")
    p_upload.add_argument("--prefix", default="pms", help="备份文件名前缀（用于清理识别）")
    p_upload.add_argument("--force", action="store_true", help="强制覆盖云端同名文件")
    p_upload.add_argument("--no-prune", action="store_true", help="上传后跳过云端过期清理")
    p_upload.set_defaults(func=cmd_upload)

    p_sync = sub.add_parser("sync-dir", help="同步本地备份目录中缺失的备份到 WebDAV 并清理过期文件")
    p_sync.add_argument("dir", help="本地备份目录路径")
    p_sync.add_argument("--prefix", default="pms", help="备份文件名前缀（默认 pms）")
    p_sync.add_argument("--no-prune", action="store_true", help="同步后跳过云端过期清理")
    p_sync.set_defaults(func=cmd_sync_dir)

    p_list = sub.add_parser("list", help="列出云端备份目录现有文件")
    p_list.set_defaults(func=cmd_list)

    p_prune = sub.add_parser("prune", help="清理云端超过保留天数的旧备份")
    p_prune.add_argument("--prefix", default="pms", help="备份文件名前缀（默认 pms）")
    p_prune.add_argument("--keep-days", type=int, default=None, help="覆盖 WEBDAV_KEEP_DAYS")
    p_prune.add_argument("--dry-run", action="store_true", help="只列出将被删除的文件，不实际操作")
    p_prune.set_defaults(func=cmd_prune)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        config = WebDAVConfig.from_env(env_file=args.env_file)
        client = WebDAVClient(config)
        return int(args.func(client, args))
    except WebDAVError as exc:
        log(f"ERROR: {exc}")
        return 1
    except KeyboardInterrupt:
        log("已取消")
        return 130


if __name__ == "__main__":
    sys.exit(main())
