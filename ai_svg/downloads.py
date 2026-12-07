"""Small, dependency-free HTTP downloader with durable resumable transfers.

Only a verified completed file is published at ``destination``.  Partial bytes
and their validator are kept beside it across application/process restarts.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable

Progress = Callable[[dict], None]
USER_AGENT = "UnlimitedSVG-Setup/2.0"
CHUNK_SIZE = 256 * 1024


class SetupPaused(Exception):
    """Cooperative pause; incomplete downloads remain available for resuming."""


class DownloadError(RuntimeError):
    pass


class _Restart(DownloadError):
    pass


def check_cancel(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise SetupPaused("安装已暂停；已接收的数据保留，下次继续。")


def emit(progress: Progress | None, phase: str, message: str, **fields) -> None:
    event = dict(phase=phase, message=message, filename="", downloaded=0,
                 total=0, speed=0.0, eta=None)
    event.update(fields)
    if progress is not None:
        progress(event)


def _wait(seconds: float, cancel_event: threading.Event | None) -> None:
    if cancel_event is not None:
        if cancel_event.wait(seconds):
            check_cancel(cancel_event)
    else:
        time.sleep(seconds)


def sha256_file(path: Path, *, cancel_event=None, progress=None) -> str:
    check_cancel(cancel_event)
    digest = hashlib.sha256()
    total = path.stat().st_size
    count = 0
    last_emit = 0.0
    with path.open("rb") as handle:
        while True:
            check_cancel(cancel_event)
            chunk = handle.read(8 * 1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
            count += len(chunk)
            if time.monotonic() - last_emit >= 0.25 or count == total:
                emit(progress, "verify", f"校验 {path.name}", filename=path.name,
                     downloaded=count, total=total)
                last_emit = time.monotonic()
    return digest.hexdigest()


def _git_blob_hash(path: Path, cancel_event=None) -> str:
    digest = hashlib.sha1(b"blob " + str(path.stat().st_size).encode("ascii") + b"\0")
    with path.open("rb") as handle:
        while True:
            check_cancel(cancel_event)
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_json(path: Path, data: dict) -> None:
    temporary = path.with_name(path.name + ".tmp")
    if path.is_symlink() or temporary.is_symlink():
        raise DownloadError(f"下载元数据路径是符号链接: {path}")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def _read_meta(path: Path) -> dict:
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
        return result if isinstance(result, dict) else {}
    except (OSError, ValueError):
        return {}


def _reset(part: Path, meta_path: Path) -> None:
    # These are exact downloader-owned files, never a recursive directory removal.
    part.unlink(missing_ok=True)
    meta_path.unlink(missing_ok=True)


def _number(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        number = int(value)
        if number < 0:
            raise ValueError
        return number
    except ValueError as exc:
        raise DownloadError(f"无效的 HTTP 长度: {value!r}") from exc


def _valid(path: Path, expected_size, expected_sha256, cancel_event, progress,
           expected_git_sha1=None) -> bool:
    if not path.is_file():
        return False
    if expected_size is not None and path.stat().st_size != expected_size:
        return False
    if expected_sha256 and sha256_file(path, cancel_event=cancel_event, progress=progress) != expected_sha256:
        return False
    if expected_git_sha1 and _git_blob_hash(path, cancel_event) != expected_git_sha1:
        return False
    return True


def download_file(url: str, destination: Path, *, expected_sha256: str | None = None,
                  expected_git_sha1: str | None = None,
                  expected_size: int | None = None, progress: Progress | None = None,
                  cancel_event: threading.Event | None = None, max_retries: int = 8,
                  timeout: float = 10.0, backoff: float = 1.0,
                  chunk_size: int = CHUNK_SIZE) -> Path:
    """Download with Range/If-Range, retries and atomic verified publication.

    ``max_retries`` counts failures after the initial attempt.  A 200 response to
    Range restarts from byte zero.  Invalid ranges or changed validators discard
    partial content.  Pause is never treated as an error or caught for retry.
    A completed destination with an expected hash/size is verified and skipped.
    """
    destination = Path(destination)
    if expected_sha256 is not None:
        expected_sha256 = expected_sha256.lower()
        if not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
            raise ValueError("expected_sha256 must be 64 hexadecimal characters")
    if expected_git_sha1 is not None:
        expected_git_sha1 = expected_git_sha1.lower()
        if not re.fullmatch(r"[0-9a-f]{40}", expected_git_sha1):
            raise ValueError("expected_git_sha1 must be 40 hexadecimal characters")
    if expected_size is not None and expected_size < 0:
        raise ValueError("expected_size must be nonnegative")
    if max_retries < 0 or timeout <= 0 or chunk_size <= 0:
        raise ValueError("invalid retry/timeout/chunk size")
    check_cancel(cancel_event)
    destination.parent.mkdir(parents=True, exist_ok=True)
    part = destination.with_name(destination.name + ".part")
    meta_path = destination.with_name(destination.name + ".part.json")
    if any(p.is_symlink() for p in (destination, part, meta_path)):
        raise DownloadError("下载目标或断点文件是符号链接")
    if (expected_sha256 is not None or expected_git_sha1 is not None or expected_size is not None) and _valid(
            destination, expected_size, expected_sha256, cancel_event, progress, expected_git_sha1):
        emit(progress, "download", f"已校验，跳过 {destination.name}", filename=destination.name,
             downloaded=destination.stat().st_size, total=destination.stat().st_size)
        return destination

    identity = {"url": url, "sha256": expected_sha256, "size": expected_size, "git_sha1": expected_git_sha1}
    metadata = _read_meta(meta_path)
    if any(metadata.get(k) != v for k, v in identity.items()) or not metadata:
        _reset(part, meta_path)
        metadata = dict(identity)
    last_error = None

    for attempt in range(max_retries + 1):
        check_cancel(cancel_event)
        retry_after = 0.0
        offset = part.stat().st_size if part.is_file() else 0
        if expected_size is not None and offset > expected_size:
            _reset(part, meta_path)
            metadata = dict(identity)
            offset = 0
        headers = {"User-Agent": USER_AGENT, "Accept-Encoding": "identity"}
        if offset:
            headers["Range"] = f"bytes={offset}-"
            validator = metadata.get("etag") or metadata.get("last_modified")
            if validator:
                headers["If-Range"] = validator
        request = urllib.request.Request(url, headers=headers)
        started = time.monotonic()
        last_emit = 0.0
        received = 0
        try:
            try:
                response = urllib.request.urlopen(request, timeout=timeout)
            except urllib.error.HTTPError as exc:
                if exc.code == 416:
                    value = exc.headers.get("Content-Range", "")
                    match = re.fullmatch(r"bytes \*/(\d+)", value.strip())
                    remote_size = int(match.group(1)) if match else None
                    changed = ((metadata.get("etag") and exc.headers.get("ETag") and
                                metadata["etag"] != exc.headers.get("ETag")) or
                               (not metadata.get("etag") and metadata.get("last_modified") and
                                exc.headers.get("Last-Modified") and
                                metadata["last_modified"] != exc.headers.get("Last-Modified")))
                    exc.close()
                    if offset and not changed and remote_size == offset and (
                            expected_size is None or expected_size == remote_size) and _valid(
                                part, remote_size, expected_sha256, cancel_event, progress, expected_git_sha1):
                        check_cancel(cancel_event)
                        os.replace(part, destination)
                        meta_path.unlink(missing_ok=True)
                        emit(progress, "download", f"完成 {destination.name}",
                             filename=destination.name, downloaded=offset, total=offset)
                        return destination
                    raise _Restart("服务器断点已失效 (HTTP 416)，从零重新下载")
                if exc.code not in (408, 425, 429) and not 500 <= exc.code <= 599:
                    exc.close()
                    raise DownloadError(f"HTTP {exc.code}: {url}") from exc
                try:
                    retry_after = min(float(exc.headers.get("Retry-After", "0")), 120.0)
                except ValueError:
                    pass
                exc.close()
                raise

            with response:
                status = getattr(response, "status", 200)
                if response.headers.get("Content-Encoding", "identity").lower() not in ("", "identity"):
                    raise DownloadError("服务器对二进制文件启用了 Content-Encoding，字节偏移不可靠")
                content_length = _number(response.headers.get("Content-Length"))
                etag = response.headers.get("ETag")
                modified = response.headers.get("Last-Modified")
                if status == 206:
                    match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+|\*)",
                                         response.headers.get("Content-Range", "").strip())
                    if not match:
                        raise _Restart("206 响应缺少有效 Content-Range")
                    begin, end = int(match.group(1)), int(match.group(2))
                    total = int(match.group(3)) if match.group(3) != "*" else expected_size
                    if begin != offset or end < begin or (total is not None and end >= total):
                        raise _Restart("206 响应起点/终点与本地断点不一致")
                    if content_length is not None and content_length != end - begin + 1:
                        raise _Restart("206 Content-Length 与区间长度不一致")
                    content_length = end - begin + 1
                    if offset and ((etag and metadata.get("etag") and etag != metadata["etag"]) or
                                   (not metadata.get("etag") and modified and metadata.get("last_modified")
                                    and modified != metadata["last_modified"])):
                        raise _Restart("文件版本已变更，丢弃旧断点")
                    mode = "ab" if offset else "wb"
                elif status == 200:
                    # Range ignored, or If-Range signalled a changed resource.
                    offset = 0
                    mode = "wb"
                    total = content_length if content_length is not None else expected_size
                else:
                    raise DownloadError(f"下载服务器返回异常状态: HTTP {status}")
                if expected_size is not None and total is not None and expected_size != total:
                    raise _Restart(f"服务器文件大小不符: {total}，预期 {expected_size}")
                if total is None:
                    total = metadata.get("total") if status == 206 else None
                # Weak etags are not legal If-Range entity tags.
                metadata = dict(identity, etag=etag if etag and not etag.startswith("W/") else None,
                                last_modified=modified, total=total)
                # Truncate before changing validators: a pause/crash never associates
                # bytes from the previous entity with the new response validator.
                with part.open(mode) as handle:
                    _atomic_json(meta_path, metadata)
                    emit(progress, "download", f"下载 {destination.name}", filename=destination.name,
                         downloaded=offset, total=total or 0, retry=attempt, retries=max_retries)
                    while True:
                        check_cancel(cancel_event)
                        # read1 retains partial data on socket closure instead of
                        # losing a whole chunk to HTTPResponse.read's IncompleteRead.
                        chunk = (response.read1(chunk_size) if hasattr(response, "read1")
                                 else response.read(chunk_size))
                        if not chunk:
                            break
                        handle.write(chunk)
                        received += len(chunk)
                        if content_length is not None and received > content_length:
                            raise _Restart("服务器响应超过声明的字节区间")
                        now = time.monotonic()
                        if now - last_emit >= 0.2:
                            speed = received / max(now - started, 0.001)
                            emit(progress, "download", f"下载 {destination.name}", filename=destination.name,
                                 downloaded=offset + received, total=total or 0, speed=speed,
                                 eta=max(0, total - offset - received) / speed if total and speed else None,
                                 retry=attempt, retries=max_retries)
                            last_emit = now
                    handle.flush()
                    os.fsync(handle.fileno())
                check_cancel(cancel_event)
                actual_size = part.stat().st_size
                if content_length is not None and received != content_length:
                    raise ConnectionError(f"连接提前结束: 本次收到 {received}/{content_length} 字节")
                if total is not None and actual_size != total:
                    raise ConnectionError(f"文件尚未收全: {actual_size}/{total} 字节")
                if expected_size is not None and actual_size != expected_size:
                    raise ConnectionError(f"文件大小不符: {actual_size}/{expected_size} 字节")
                if expected_sha256 and sha256_file(part, cancel_event=cancel_event,
                                                   progress=progress) != expected_sha256:
                    raise _Restart(f"SHA256 校验失败: {destination.name}，从零重新下载")
                if expected_git_sha1 and _git_blob_hash(part, cancel_event) != expected_git_sha1:
                    raise _Restart(f"Git blob SHA1 校验失败: {destination.name}，从零重新下载")
                check_cancel(cancel_event)
                os.replace(part, destination)
                meta_path.unlink(missing_ok=True)
                emit(progress, "download", f"完成 {destination.name}", filename=destination.name,
                     downloaded=actual_size, total=actual_size)
                print(f"[DOWNLOAD] 完成 {destination.name} ({actual_size} bytes)", flush=True)
                return destination
        except SetupPaused:
            raise
        except _Restart as exc:
            _reset(part, meta_path)
            metadata = dict(identity)
            last_error = exc
        except (urllib.error.URLError, urllib.error.HTTPError, socket.timeout,
                ConnectionError, http.client.HTTPException, TimeoutError) as exc:
            last_error = exc
        if attempt == max_retries:
            break
        check_cancel(cancel_event)
        delay = max(retry_after, min(backoff * 2 ** min(attempt, 10), 30.0))
        message = f"{destination.name}: {last_error}；{delay:g} 秒后重试 ({attempt + 1}/{max_retries})"
        print(f"[RETRY] {message}", flush=True)
        emit(progress, "retry", message, filename=destination.name,
             downloaded=part.stat().st_size if part.is_file() else 0,
             total=expected_size or metadata.get("total") or 0,
             retry=attempt + 1, retries=max_retries)
        _wait(delay, cancel_event)
    raise DownloadError(f"下载重试已用尽，断点已保留: {destination.name}: {last_error}") from last_error


def fetch_json(url: str, *, progress=None, cancel_event=None, max_retries=5,
               timeout=10.0, max_bytes=8 * 1024 * 1024) -> dict:
    """Fetch bounded metadata, retrying transient network errors without a SDK."""
    for attempt in range(max_retries + 1):
        check_cancel(cancel_event)
        try:
            request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = bytearray()
                while len(payload) <= max_bytes:
                    check_cancel(cancel_event)
                    chunk = response.read(min(CHUNK_SIZE, max_bytes + 1 - len(payload)))
                    if not chunk:
                        break
                    payload.extend(chunk)
                if len(payload) > max_bytes:
                    raise DownloadError("模型元数据超过长度限制")
                result = json.loads(payload)
                if not isinstance(result, dict):
                    raise DownloadError("模型元数据应为 JSON 对象")
                return result
        except urllib.error.HTTPError as exc:
            code = exc.code
            exc.close()
            if code not in (408, 425, 429) and not 500 <= code <= 599:
                raise DownloadError(f"元数据请求 HTTP {code}") from exc
            failure = exc
        except (urllib.error.URLError, ConnectionError, http.client.HTTPException,
                TimeoutError, ValueError) as exc:
            failure = exc
        if attempt == max_retries:
            raise DownloadError(f"模型元数据读取失败: {failure}") from failure
        emit(progress, "retry", f"元数据连接重试: {failure}", retry=attempt + 1,
             retries=max_retries)
        _wait(min(2 ** attempt, 30), cancel_event)
    raise AssertionError("unreachable")
