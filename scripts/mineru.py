#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MinerU precision-parse API client with a persistent local cache.

The API Token is read only from the ``MINERU_API_TOKEN`` environment variable;
it is never stored in the cache or printed. Only the Python standard library is
required. Run ``mineru.py --help`` for the CLI reference.
"""

from __future__ import print_function

import argparse
import base64
import datetime
import hashlib
import http.client
import json
import os
import re
import shutil
import ssl
import sys
import tempfile
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

API_BASE = os.environ.get("MINERU_API_BASE", "https://mineru.net").rstrip("/")
API_DOCS_URL = "https://mineru.net/apiManage/docs"
TOKEN_PAGE_URL = "https://mineru.net/apiManage/token"
TOKEN_ENV = "MINERU_API_TOKEN"
CACHE_VERSION = 2
USER_AGENT = "pdf-mineru-skill/1.0"
DEFAULT_WAIT_SECONDS = 900.0
DEFAULT_INTERVAL_SECONDS = 3.0
MAX_STANDARD_BYTES = 200 * 1024 * 1024

STANDARD_EXTS = {
    ".pdf", ".png", ".jpg", ".jpeg", ".jp2", ".webp", ".gif", ".bmp",
    ".doc", ".docx", ".ppt", ".pptx", ".html", ".htm",
}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".jp2"}
EXTRA_FORMAT_VALUES = {"docx", "html", "latex"}

QUIET = False


# ---------------------------------------------------------------------------
# Errors and small utilities
# ---------------------------------------------------------------------------

class MineruError(Exception):
    """An error that should be shown to the user without a traceback."""


class ApiError(MineruError):
    def __init__(self, message, code=None, http_status=None):
        MineruError.__init__(self, message)
        self.code = code
        self.http_status = http_status

    def is_task_gone(self):
        return self.http_status == 404 or self.code == -60012

    def is_transient(self):
        if self.http_status in (429, 500, 502, 503, 504):
            return True
        return self.http_status is None and self.code is None


class TaskFailed(MineruError):
    def __init__(self, message, code=None):
        MineruError.__init__(self, message)
        self.code = code


class TaskGone(MineruError):
    """The saved remote task no longer exists; a new one may be submitted."""


class UploadExpired(MineruError):
    """The signed upload URL is no longer usable."""


class DownloadError(MineruError):
    def __init__(self, message, http_status=None):
        MineruError.__init__(self, message)
        self.http_status = http_status


def log(message):
    if not QUIET:
        print("[mineru] " + message, file=sys.stderr, flush=True)


def log_error(message):
    print("[mineru] ERROR: " + message, file=sys.stderr, flush=True)


PAGE_LIMIT_HINT_MARKER = "页数超限分段建议"
PAGE_LIMIT_HINT = (
    "\n[" + PAGE_LIMIT_HINT_MARKER + "] 上游单次页数上限按账号限制（常见为 200 页，部分文档页写 600 页，"
    "以服务端实际返回为准）。本脚本不会自动分片合并，整篇重跑或加 --force 仍会撞同一上限。"
    "若是 PDF：改用 --pages 按连续页码分段解析，每段不超过实际上限（例如每段 200 页：--pages \"1-200\"、"
    "--pages \"201-400\"、--pages \"401-500\"；先确认文档总页数，不要无界尝试后续段）。"
    "每段参数不同会各自缓存、互不影响；同一段重跑或继续读取时必须带上同一个 --pages 才命中该段缓存。"
    "注意：云端对 --pages 选出的页子集会把 content_list.json 里的 page_idx 从 0 重新编号——"
    "连续段 \"A-B\" 的原书 1 基物理页码 = A + page_idx（非连续段用升序所选页码列表的第 page_idx+1 项）。"
    "引用页码时必须换算回原书页码并说明是分段局部结果，不要把 page_idx=0 当成原书第 1 页。"
    "若是 DOC/DOCX/PPT/PPTX 等非 PDF：--pages 不可靠且本地页数未知，请在外部拆成较小文件"
    "（PDF 每份不超过页数上限）后分别传文件路径解析。"
    "若当前环境规则要求用 DSH 插件 read_pdf/async_parse_pdf 读取 PDF，请遵守规则改用原生工具"
    "（插件 0.4.0+ 已自动分段合并）。")


def is_page_limit_failure(exc):
    """Recognize upstream per-request page-count limits on API or task errors."""
    if not isinstance(exc, (ApiError, TaskFailed)):
        return False
    code = getattr(exc, "code", None)
    if code is not None and str(code).strip() == "-60006":
        return True
    text = str(exc)
    if "code=-60006" in text:
        return True
    lower = text.lower()
    if re.search(r"页数.{0,8}(?:超过|超出|上限)|页数限制|too many pages", text, re.I):
        return True
    return bool(re.search(
        r"page\s*(count\s*)?limit\s*(is\s*)?(exceeded|reached)|exceed\w*\s+(?:the\s+|max(?:imum)?\s+)?pages?\b",
        lower))


def format_error_output(exc):
    message = str(exc)
    if PAGE_LIMIT_HINT_MARKER not in message and is_page_limit_failure(exc):
        return message + PAGE_LIMIT_HINT
    return message


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc).replace(
        microsecond=0).isoformat()


def emit_json(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=2), flush=True)


def load_json(path):
    try:
        with open(str(path), "r", encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        return None
    except Exception as exc:
        log("警告：无法读取 %s（按不存在处理）：%s" % (path, exc))
        return None


def write_json_atomic(path, obj):
    path = Path(path)
    tmp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".tmp-", suffix=".json",
                                   dir=str(path.parent))
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(obj, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, str(path))
        tmp = None
    except OSError as exc:
        raise MineruError(
            "无法写入缓存文件 %s：%s\n"
            "请用 --cache-dir 或环境变量 MINERU_CACHE_DIR 指定一个可写目录。"
            % (path, exc))
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def remove_file(path):
    try:
        os.unlink(str(path))
    except FileNotFoundError:
        pass
    except OSError as exc:
        log("警告：无法删除 %s：%s" % (path, exc))


def sha256_file(path):
    digest = hashlib.sha256()
    with open(str(path), "rb") as handle:
        while True:
            block = handle.read(1024 * 1024)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def read_text(path):
    return Path(path).read_text(encoding="utf-8", errors="replace")


# ---------------------------------------------------------------------------
# Configuration: cache directory and token
# ---------------------------------------------------------------------------

def default_cache_dir():
    env_dir = os.environ.get("MINERU_CACHE_DIR")
    if env_dir:
        return Path(env_dir).expanduser()
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(
            Path.home() / "AppData" / "Local")
        return Path(base) / "mineru-skill" / "cache"
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "mineru-skill"


def resolve_cache_dir(cli_value):
    path = Path(cli_value).expanduser() if cli_value else default_cache_dir()
    return path.resolve()


def load_token():
    """Read the API Token from the environment only; never from files."""
    value = os.environ.get(TOKEN_ENV)
    if not value:
        return None
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1].strip()
    return value or None


def token_help():
    return (
        "未检测到环境变量 %s。请先登录 %s 创建 API Token，然后在 Windows 的"
        "“用户变量”（不要用“系统变量”）中新建变量 %s，值为该 Token；设置后完全"
        "退出并重新打开 DSH/终端，再重试。为避免泄露，不要把 Token 发到对话里，也"
        "不要写入技能文件、项目文件或命令行参数。" % (
            TOKEN_ENV, TOKEN_PAGE_URL, TOKEN_ENV))


# ---------------------------------------------------------------------------
# Parsing options and cache keys
# ---------------------------------------------------------------------------

def normalize_pages(value):
    if not value:
        return ""
    text = re.sub(r"\s+", "", str(value))
    if not text:
        return ""
    if not re.match(r"^[0-9,\-]+$", text):
        raise MineruError('--pages 格式应类似 "2,4-6" 或 "1-10"。')
    return text


def normalize_extra_formats(value):
    if not value:
        return []
    if isinstance(value, (list, tuple)):
        parts = list(value)
    else:
        parts = re.split(r"[,\s]+", str(value))
    result = []
    for part in parts:
        item = part.strip().lower()
        if not item:
            continue
        if item not in EXTRA_FORMAT_VALUES:
            raise MineruError(
                "--extra-formats 仅支持 docx、html、latex；收到：%s" % part)
        if item not in result:
            result.append(item)
    return sorted(result)


def base_options(args):
    return {
        "language": (args.language or "ch").strip() or "ch",
        "is_ocr": bool(args.ocr),
        "enable_formula": bool(args.formula),
        "enable_table": bool(args.table),
        "pages": normalize_pages(args.pages),
        "extra_formats": normalize_extra_formats(args.extra_formats),
    }


def resolve_model(args, ext, base):
    if ext not in STANDARD_EXTS:
        raise MineruError(
            "不支持的文件类型 %s。MinerU 精准解析 API 支持 PDF、图片、DOC/DOCX、"
            "PPT/PPTX 和 HTML。" % (ext or "(无后缀)"))
    is_html = ext in (".html", ".htm")
    if is_html:
        if args.model and args.model != "MinerU-HTML":
            raise MineruError(
                "HTML 源文件必须使用 MinerU-HTML 模型（--model MinerU-HTML）。")
        if base["extra_formats"]:
            raise MineruError("HTML 源文件不支持 --extra-formats。")
        return "MinerU-HTML"
    if args.model == "MinerU-HTML":
        raise MineruError(
            "MinerU-HTML 仅用于 HTML 源文件；PDF 请使用 vlm 或 pipeline。")
    return args.model or "vlm"


def variant_options(base, model):
    opts = dict(base)
    opts["model"] = model
    opts["schema"] = CACHE_VERSION
    return opts


def options_hash(opts):
    payload = json.dumps(opts, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def cache_entry_dir(cache_dir, file_hash, opts):
    # Short hash prefixes keep Windows paths comfortably below MAX_PATH.
    return Path(cache_dir) / "entries" / file_hash[:20] / options_hash(opts)


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

def _try_json(raw):
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return None


def http_json(method, url_or_path, token=None, payload=None, timeout=60,
              attempts=3, retry_network=True, retry_server_errors=True):
    url = url_or_path if re.match(r"^https?://", url_or_path) else (
        API_BASE + url_or_path)
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = "Bearer " + token

    last_message = "unknown error"
    for attempt in range(attempts):
        request = urllib.request.Request(url, data=data, method=method,
                                         headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            raw = b""
            try:
                raw = exc.read()
            except Exception:
                pass
            parsed = _try_json(raw)
            code = parsed.get("code") if isinstance(parsed, dict) else None
            message = parsed.get("msg") if isinstance(parsed, dict) else None
            trace = parsed.get("trace_id") if isinstance(parsed, dict) else None
            retryable = exc.code == 429 or (
                retry_server_errors and exc.code in (500, 502, 503, 504))
            if retryable and attempt + 1 < attempts:
                delay = float(2 ** attempt)
                try:
                    retry_after = exc.headers.get("Retry-After")
                except Exception:
                    retry_after = None
                if retry_after:
                    try:
                        delay = min(max(float(retry_after), 0.5), 20.0)
                    except ValueError:
                        pass
                log("HTTP %s，%.1f 秒后重试 %s %s" % (
                    exc.code, delay, method, url.split("?")[0]))
                time.sleep(delay)
                continue
            detail = message or raw[:300].decode("utf-8", "replace") or str(
                exc.reason or "")
            suffix = (", trace_id=%s" % trace) if trace else ""
            raise ApiError(
                "MinerU API 请求失败（HTTP %s）：%s%s" % (exc.code, detail, suffix),
                code=code, http_status=exc.code)
        except (urllib.error.URLError, TimeoutError, OSError, ssl.SSLError) as exc:
            last_message = "%s: %s" % (type(exc).__name__, exc)
            if retry_network and attempt + 1 < attempts:
                delay = float(2 ** attempt)
                log("网络错误（%s），%.1f 秒后重试 %s %s" % (
                    last_message, delay, method, url.split("?")[0]))
                time.sleep(delay)
                continue
            raise ApiError(
                "无法连接 MinerU API（%s %s）：%s" % (
                    method, url.split("?")[0], last_message))
        parsed = _try_json(raw)
        if not isinstance(parsed, dict):
            snippet = raw[:300].decode("utf-8", "replace")
            raise ApiError("MinerU API 返回的不是 JSON：%s" % snippet)
        if parsed.get("code", 0) != 0:
            message = parsed.get("msg") or "未知错误"
            trace = parsed.get("trace_id")
            suffix = (", trace_id=%s" % trace) if trace else ""
            raise ApiError(
                "MinerU API 返回错误（code=%s）：%s%s" % (
                    parsed.get("code"), message, suffix),
                code=parsed.get("code"))
        return parsed
    raise ApiError("MinerU API 请求失败，已重试 %s 次：%s" % (
        attempts, last_message))


def _proxy_for(host):
    try:
        if urllib.request.proxy_bypass(host):
            return None
        proxies = urllib.request.getproxies()
    except Exception:
        return None
    proxy = proxies.get("https") or proxies.get("http") or proxies.get("all")
    if not proxy:
        return None
    if "://" not in proxy:
        proxy = "http://" + proxy
    return proxy


def put_file(url, path, timeout=600):
    """PUT a file to a signed URL without setting Content-Type.

    MinerU's upload links are signed and may reject an unexpected Content-Type
    header, so ``http.client`` is used to keep full control of the headers.
    """
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise MineruError("无效的上传链接：%s" % url)
    host = parts.hostname
    port = parts.port or (443 if parts.scheme == "https" else 80)
    target = parts.path or "/"
    if parts.query:
        target += "?" + parts.query
    host_header = host if port in (80, 443) else "%s:%s" % (host, port)
    proxy = _proxy_for(host)
    connection = None
    try:
        headers = {"User-Agent": USER_AGENT, "Host": host_header}
        if parts.scheme == "https":
            context = ssl.create_default_context()
            if proxy:
                proxy_parts = urllib.parse.urlsplit(proxy)
                if proxy_parts.scheme != "http":
                    raise MineruError("上传暂只支持 http:// 代理。")
                connection = http.client.HTTPSConnection(
                    proxy_parts.hostname, proxy_parts.port or 80,
                    timeout=timeout, context=context)
                tunnel_headers = {}
                if proxy_parts.username:
                    raw = "%s:%s" % (
                        urllib.parse.unquote(proxy_parts.username),
                        urllib.parse.unquote(proxy_parts.password or ""))
                    tunnel_headers["Proxy-Authorization"] = (
                        "Basic " + base64.b64encode(raw.encode("utf-8")).decode("ascii"))
                connection.set_tunnel(host, port, headers=tunnel_headers)
                request_target = target
            else:
                connection = http.client.HTTPSConnection(
                    host, port, timeout=timeout, context=context)
                request_target = target
        else:
            if proxy:
                proxy_parts = urllib.parse.urlsplit(proxy)
                if proxy_parts.scheme != "http":
                    raise MineruError("上传暂只支持 http:// 代理。")
                connection = http.client.HTTPConnection(
                    proxy_parts.hostname, proxy_parts.port or 80,
                    timeout=timeout)
                request_target = url
                if proxy_parts.username:
                    raw = "%s:%s" % (
                        urllib.parse.unquote(proxy_parts.username),
                        urllib.parse.unquote(proxy_parts.password or ""))
                    headers["Proxy-Authorization"] = (
                        "Basic " + base64.b64encode(raw.encode("utf-8")).decode("ascii"))
            else:
                connection = http.client.HTTPConnection(
                    host, port, timeout=timeout)
                request_target = target

        headers["Content-Length"] = str(os.path.getsize(str(path)))
        # Deliberately no Content-Type header: signed upload URLs may reject it.
        with open(str(path), "rb") as handle:
            connection.request("PUT", request_target, body=handle, headers=headers)
            response = connection.getresponse()
            body = response.read(2048)
        if response.status in (200, 201, 204):
            return
        detail = body[:300].decode("utf-8", "replace")
        if response.status in (403, 404):
            raise UploadExpired(
                "上传链接已失效（HTTP %s）%s" % (
                    response.status, (": " + detail) if detail else ""))
        raise MineruError(
            "文件上传失败（HTTP %s）%s" % (
                response.status, (": " + detail) if detail else ""))
    except (UploadExpired, MineruError):
        raise
    except Exception as exc:
        raise MineruError("文件上传失败：%s: %s" % (
            type(exc).__name__, exc))
    finally:
        if connection is not None:
            try:
                connection.close()
            except Exception:
                pass


def download_to_file(url, dest, timeout=180, attempts=5):
    dest = Path(dest)
    last_error = None
    for attempt in range(attempts):
        part = str(dest) + ".part"
        try:
            request = urllib.request.Request(
                url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(request, timeout=timeout) as response:
                with open(part, "wb") as handle:
                    while True:
                        block = response.read(256 * 1024)
                        if not block:
                            break
                        handle.write(block)
            if os.path.getsize(part) <= 0:
                raise DownloadError("结果文件为空。")
            os.replace(part, str(dest))
            return
        except urllib.error.HTTPError as exc:
            last_error = "HTTP %s" % exc.code
            try:
                os.unlink(part)
            except OSError:
                pass
            if exc.code in (400, 401, 403, 404):
                raise DownloadError(
                    "结果下载失败（HTTP %s）；链接可能已过期，或 CDN 被网络/VPN/代理阻断。"
                    % exc.code, http_status=exc.code)
        except DownloadError:
            try:
                os.unlink(part)
            except OSError:
                pass
            raise
        except (urllib.error.URLError, TimeoutError, OSError, ssl.SSLError) as exc:
            last_error = "%s: %s" % (type(exc).__name__, exc)
            try:
                os.unlink(part)
            except OSError:
                pass
        if attempt + 1 < attempts:
            delay = min(2 ** attempt, 20)
            log("下载失败（%s），%d 秒后重试（%d/%d）" % (
                last_error, delay, attempt + 1, attempts))
            time.sleep(delay)
    raise DownloadError("结果下载失败，已重试 %s 次：%s" % (attempts, last_error))


# ---------------------------------------------------------------------------
# MinerU precision-parse API calls
# ---------------------------------------------------------------------------

def api_create_standard(path, file_hash, base, model, token):
    file_entry = {
        "name": path.name,
        "data_id": file_hash[:32],
        "is_ocr": base["is_ocr"],
    }
    if base["pages"]:
        file_entry["page_ranges"] = base["pages"]
    payload = {
        "files": [file_entry],
        "language": base["language"],
        "enable_formula": base["enable_formula"],
        "enable_table": base["enable_table"],
        "model_version": model,
    }
    if base["extra_formats"]:
        payload["extra_formats"] = base["extra_formats"]
    response = http_json(
        "POST", "/api/v4/file-urls/batch", token=token, payload=payload,
        timeout=90, attempts=2, retry_network=False, retry_server_errors=False)
    data = response.get("data") or {}
    batch_id = data.get("batch_id")
    file_urls = data.get("file_urls") or []
    if not batch_id or not file_urls:
        raise ApiError("标准 API 未返回 batch_id/file_urls。")
    return batch_id, file_urls[0]


def api_query_standard(batch_id, file_name, token):
    response = http_json(
        "GET", "/api/v4/extract-results/batch/" + urllib.parse.quote(
            str(batch_id), safe=""),
        token=token, timeout=60, attempts=3)
    data = response.get("data") or {}
    results = data.get("extract_result") or []
    item = None
    for candidate in results:
        if candidate.get("file_name") == file_name:
            item = candidate
            break
    if item is None and len(results) == 1:
        item = results[0]
    if item is None:
        return {"state": "pending", "progress": None, "zip_url": None,
                "err_msg": "", "err_code": None}
    return {
        "state": item.get("state") or "pending",
        "zip_url": item.get("full_zip_url"),
        "err_msg": item.get("err_msg") or "",
        "err_code": item.get("err_code"),
        "progress": item.get("extract_progress"),
    }


# ---------------------------------------------------------------------------
# Result installation
# ---------------------------------------------------------------------------

def safe_extract_zip(zip_path, dest_dir):
    dest_root = Path(dest_dir).resolve()
    with zipfile.ZipFile(str(zip_path)) as archive:
        for info in archive.infolist():
            name = info.filename.replace("\\", "/")
            if not name:
                continue
            if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
                raise MineruError("压缩包包含不安全的绝对路径：%s" % info.filename)
            target = (dest_root / name).resolve()
            root_text = str(dest_root)
            target_text = str(target)
            if not (target_text == root_text or target_text.startswith(
                    root_text + os.sep)):
                raise MineruError("压缩包包含不安全的路径：%s" % info.filename)
            if info.is_dir() or name.endswith("/"):
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info, "r") as source:
                with open(str(target), "wb") as sink:
                    shutil.copyfileobj(source, sink)


def analyze_extract(root):
    root = Path(root)
    markdown_candidates = [
        p for p in root.rglob("full.md")
        if p.is_file() and p.stat().st_size > 0
    ]
    if not markdown_candidates:
        markdown_candidates = [
            p for p in root.rglob("*.md")
            if p.is_file() and p.stat().st_size > 0
        ]
    if not markdown_candidates:
        raise MineruError("解析结果中没有找到 Markdown 文件（full.md）。")

    def depth(path):
        return len(path.relative_to(root).parts)

    markdown = sorted(markdown_candidates,
                      key=lambda p: (depth(p), len(str(p))))[0]

    content_list = None
    content_candidates = [
        p for p in root.rglob("*content_list*.json") if p.is_file()
    ]
    if content_candidates:
        content_list = sorted(
            content_candidates,
            key=lambda p: (depth(p), len(p.name), p.name))[0]

    images_dir = None
    for possible in (markdown.parent / "images", root / "images"):
        if possible.is_dir():
            images_dir = possible
            break
    if images_dir is None:
        image_files = [
            p for p in root.rglob("*")
            if p.is_file() and p.suffix.lower() in IMAGE_EXTS
        ]
        if image_files:
            images_dir = sorted(image_files, key=depth)[0].parent

    def rel(path):
        return path.relative_to(root).as_posix()

    files = sorted(rel(p) for p in root.rglob("*") if p.is_file())
    return {
        "markdown": rel(markdown),
        "content_list": rel(content_list) if content_list else None,
        "images_dir": rel(images_dir) if images_dir else None,
        "files": files,
    }


def _progress_text(progress):
    if not isinstance(progress, dict):
        return ""
    extracted = progress.get("extracted_pages")
    total = progress.get("total_pages")
    if extracted is not None and total is not None:
        return "（已解析 %s/%s 页）" % (extracted, total)
    if total is not None:
        return "（共 %s 页）" % total
    return ""


def install_result(entry, task, path):
    entry = Path(entry)
    entry.mkdir(parents=True, exist_ok=True)
    work_dir = Path(tempfile.mkdtemp(prefix="result.tmp-", dir=str(entry)))
    try:
        zip_path = work_dir / "download.zip"
        log("下载解析结果压缩包 …")
        download_to_file(task["zip_url"], zip_path)
        extract_dir = work_dir / "extract"
        extract_dir.mkdir(parents=True, exist_ok=True)
        try:
            safe_extract_zip(zip_path, extract_dir)
        except zipfile.BadZipFile as exc:
            raise MineruError("结果压缩包无法解压：%s" % exc)
        info = analyze_extract(extract_dir)

        result_dir = entry / "result"
        if result_dir.exists():
            if result_dir.is_dir():
                shutil.rmtree(str(result_dir))
            else:
                result_dir.unlink()
        os.replace(str(extract_dir), str(result_dir))

        meta = {
            "cache_version": CACHE_VERSION,
            "state": "done",
            "model": task.get("model"),
            "options": task.get("options"),
            "file": {
                "sha256": task.get("file_sha256"),
                "size": task.get("file_size"),
                "name": task.get("file_name"),
                "source_path": task.get("source_path") or str(path),
            },
            "batch_id": task.get("batch_id"),
            "created_at": task.get("created_at"),
            "completed_at": utc_now(),
            "progress": task.get("progress"),
            "result": {
                "markdown": info["markdown"],
                "content_list": info["content_list"],
                "images_dir": info["images_dir"],
                "files": info["files"],
            },
        }
        write_json_atomic(entry / "meta.json", meta)
        remove_file(entry / "task.json")
        return meta
    finally:
        shutil.rmtree(str(work_dir), ignore_errors=True)


# ---------------------------------------------------------------------------
# Task submission, polling and resumption
# ---------------------------------------------------------------------------

def submit_new_task(entry, path, file_hash, base, model, token, size):
    entry = Path(entry)
    task = {
        "cache_version": CACHE_VERSION,
        "state": "submitted",
        "model": model,
        "options": variant_options(base, model),
        "file_sha256": file_hash,
        "file_name": path.name,
        "file_size": size,
        "source_path": str(path),
        "created_at": utc_now(),
        "upload_done": False,
        "last_state": "submitted",
    }
    batch_id, upload_url = api_create_standard(
        path, file_hash, base, model, token)
    task["batch_id"] = batch_id
    task["upload_url"] = upload_url
    # Persist immediately: if the process is killed while uploading or polling,
    # the next invocation can resume instead of submitting a second paid task.
    write_json_atomic(Path(entry) / "task.json", task)
    return task


def drive_task(entry, task, path, token, args):
    entry = Path(entry)
    no_wait = bool(getattr(args, "no_wait", False))
    timeout = max(0.0, float(getattr(args, "timeout", DEFAULT_WAIT_SECONDS)))
    interval = max(0.2, float(getattr(args, "interval", DEFAULT_INTERVAL_SECONDS)))
    deadline = time.monotonic() + timeout

    if not task.get("upload_done"):
        log("上传文件到 MinerU …")
        try:
            put_file(task.get("upload_url"), path)
        except UploadExpired as exc:
            remove_file(entry / "task.json")
            raise TaskGone(str(exc))
        task["upload_done"] = True
        task["uploaded_at"] = utc_now()
        task["last_state"] = "waiting-file"
        write_json_atomic(entry / "task.json", task)
        log("上传完成，等待 MinerU 自动提交解析 …")

    last_logged = None
    transient_failures = 0

    while True:
        if task.get("state") == "done" and task.get("zip_url"):
            try:
                meta = install_result(entry, task, path)
            except MineruError as exc:
                raise MineruError(
                    "解析已经完成，但结果下载/解压失败：%s\n"
                    "任务和结果链接已经保存在缓存中；稍后重新运行同一命令只会重试下载，"
                    "不会重新解析或消耗额度。若反复失败，请检查到结果 CDN 的网络、"
                    "VPN 或代理设置。" % exc)
            return {"complete": True, "meta": meta}

        try:
            info = api_query_standard(task.get("batch_id"),
                                      task.get("file_name"), token)
            transient_failures = 0
        except ApiError as exc:
            if exc.is_task_gone():
                remove_file(entry / "task.json")
                raise TaskGone("MinerU 中找不到已保存的任务：%s" % exc)
            if (exc.is_transient() and not no_wait
                    and time.monotonic() < deadline
                    and transient_failures < 5):
                transient_failures += 1
                log("查询任务状态暂时失败（%s），稍后重试（%s/5）" % (
                    exc, transient_failures))
                time.sleep(min(interval, max(0.0, deadline - time.monotonic())))
                continue
            raise

        state = info.get("state") or "pending"
        task["last_state"] = state
        task["last_checked_at"] = utc_now()
        if info.get("progress"):
            task["progress"] = info["progress"]

        if state == "done":
            url = info.get("zip_url")
            if not url:
                raise MineruError(
                    "MinerU 任务状态为 done，但响应缺少结果下载链接。")
            task["state"] = "done"
            task["zip_url"] = url
            write_json_atomic(entry / "task.json", task)
            log("解析完成%s，开始下载结果 …" % _progress_text(task.get("progress")))
            continue

        if state == "failed":
            error_message = info.get("err_msg") or "未知原因"
            remove_file(entry / "task.json")
            raise TaskFailed(
                "MinerU 解析失败：%s" % error_message,
                code=info.get("err_code"))

        progress_text = _progress_text(task.get("progress"))
        if (state, progress_text) != last_logged:
            log("MinerU 状态：%s%s" % (state, progress_text))
            last_logged = (state, progress_text)
        write_json_atomic(entry / "task.json", task)

        now = time.monotonic()
        if no_wait or timeout <= 0 or now >= deadline:
            return {
                "complete": False,
                "state": state,
                "task": task,
                "progress": task.get("progress"),
            }
        sleep_for = min(interval, max(0.0, deadline - now))
        if sleep_for > 0:
            time.sleep(sleep_for)
        interval = min(interval * 1.4, 15.0)


# ---------------------------------------------------------------------------
# Cache validation and summaries
# ---------------------------------------------------------------------------

def load_done_meta(entry):
    meta = load_json(Path(entry) / "meta.json")
    if not isinstance(meta, dict) or meta.get("state") != "done":
        return None
    if meta.get("cache_version") != CACHE_VERSION:
        return None
    result = meta.get("result") or {}
    markdown_rel = result.get("markdown")
    if not markdown_rel:
        return None
    markdown = Path(entry) / "result" / markdown_rel
    try:
        if not markdown.is_file():
            return None
    except OSError:
        return None
    return meta


def done_summary(entry, meta, cache_dir, cache_hit, current_path):
    entry = Path(entry).resolve()
    result_dir = entry / "result"
    result = meta.get("result") or {}
    markdown_path = result_dir / result.get("markdown", "full.md")
    content_rel = result.get("content_list")
    images_rel = result.get("images_dir")
    try:
        markdown_bytes = markdown_path.stat().st_size
    except OSError:
        markdown_bytes = None
    summary = {
        "complete": True,
        "cache_hit": bool(cache_hit),
        "model": meta.get("model"),
        "file": str(current_path),
        "sha256": (meta.get("file") or {}).get("sha256"),
        "cache_dir": str(cache_dir),
        "entry_dir": str(entry),
        "result_dir": str(result_dir),
        "markdown_path": str(markdown_path),
        "markdown_bytes": markdown_bytes,
        "content_list_path": (
            str(result_dir / content_rel) if content_rel else None),
        "images_dir": (
            str(result_dir / images_rel) if images_rel else None),
        "files": result.get("files") or [],
        "options": meta.get("options"),
        "completed_at": meta.get("completed_at"),
        "message": (
            "已命中本地缓存，未调用 MinerU API（文件内容和解析参数均未变化）。"
            if cache_hit else
            "MinerU 解析完成，结果已缓存到本地；后续同样请求会直接命中缓存。"),
    }
    if meta.get("batch_id"):
        summary["batch_id"] = meta.get("batch_id")
    return summary


def pending_summary(path, file_hash, cache_dir, entry, state, task, progress):
    summary = {
        "complete": False,
        "cache_hit": False,
        "state": state,
        "model": task.get("model"),
        "file": str(path),
        "sha256": file_hash,
        "cache_dir": str(cache_dir),
        "entry_dir": str(Path(entry).resolve()),
        "options": task.get("options"),
        "progress": progress or task.get("progress") or {},
        "message": (
            "任务仍由 MinerU 处理中。稍后重新运行同一命令会继续等待并复用已提交的任务，"
            "不会重复解析。"),
    }
    if task.get("batch_id"):
        summary["batch_id"] = task.get("batch_id")
    return summary


def format_task_failure(exc, model):
    if is_page_limit_failure(exc):
        return MineruError(str(exc) + PAGE_LIMIT_HINT)
    message = str(exc)
    lower = message.lower()
    if model == "vlm" and ("retry limit" in lower or "replace the file" in lower):
        message += (
            "\n这个错误来自 vlm 模型对当前文件的解析失败（不是 Token 或上传问题）。"
            "可以尝试改用 --model pipeline 重新解析；pipeline 和 vlm 的结果会分别缓存。")
    message += "\n失败的任务不会自动重新提交；修复问题后重新运行相同命令即可。"
    return MineruError(message)


def ensure_parsed(file_arg, args, cache_dir, token):
    path = Path(file_arg).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    path = path.resolve()
    if not path.exists():
        raise MineruError("文件不存在：%s" % path)
    if not path.is_file():
        raise MineruError("不是普通文件：%s" % path)
    size = path.stat().st_size
    if size <= 0:
        raise MineruError("文件为空：%s" % path)

    base = base_options(args)
    ext = path.suffix.lower()
    model = resolve_model(args, ext, base)
    digest = sha256_file(path)
    opts = variant_options(base, model)
    entry = cache_entry_dir(cache_dir, digest, opts)
    force = bool(getattr(args, "force", False))

    # Completed cache hits work even without a Token. A Token is required only
    # to talk to MinerU and create or resume a remote parse.
    if not force:
        meta = load_done_meta(entry)
        if meta is not None:
            log("缓存命中：%s（模型 %s）" % (path.name, meta.get("model")))
            return done_summary(entry, meta, cache_dir, True, path)

    if not token:
        raise MineruError(token_help())

    # Resume an existing task before creating a new one. This keeps an
    # interrupted upload/poll/download from being submitted a second time.
    if not force:
        task = load_json(entry / "task.json")
        if isinstance(task, dict):
            if task.get("file_sha256") != digest:
                log("警告：忽略文件哈希不匹配的任务记录 %s" % (entry / "task.json"))
            elif task.get("model") != model:
                log("警告：忽略模型不匹配的任务记录 %s" % (entry / "task.json"))
            else:
                try:
                    result = drive_task(entry, task, path, token, args)
                except TaskGone as exc:
                    log("已保存的任务无法恢复（%s），将重新提交。" % exc)
                except TaskFailed as exc:
                    raise format_task_failure(exc, model)
                else:
                    if result.get("complete"):
                        return done_summary(
                            entry, result["meta"], cache_dir, False, path)
                    return pending_summary(
                        path, digest, cache_dir, entry, result["state"],
                        result["task"], result.get("progress"))

    if size > MAX_STANDARD_BYTES:
        raise MineruError(
            "文件 %.1f MB，超过标准 API 的 200MB 单文件上限；请拆分文件后重试。"
            % (size / float(1024 * 1024)))

    try:
        entry.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise MineruError(
            "无法创建缓存目录 %s：%s；请用 --cache-dir 或 MINERU_CACHE_DIR "
            "指定可写目录。" % (entry, exc))
    if force:
        log("--force：忽略已有缓存/任务，重新提交解析。")
    log("提交 MinerU 解析任务：%s（模型 %s）" % (path.name, model))
    try:
        task = submit_new_task(entry, path, digest, base, model, token, size)
        result = drive_task(entry, task, path, token, args)
    except TaskFailed as exc:
        raise format_task_failure(exc, model)
    if result.get("complete"):
        return done_summary(entry, result["meta"], cache_dir, False, path)
    return pending_summary(
        path, digest, cache_dir, entry, result["state"], result["task"],
        result.get("progress"))


def require_complete(summary, action="读取"):
    if summary.get("complete"):
        return
    raise MineruError(
        "解析尚未完成（state=%s）。请稍后重新运行同一命令，脚本会复用已提交的任务继续等待，"
        "不会重复解析。（%s时需要完整结果）" % (summary.get("state"), action))


# ---------------------------------------------------------------------------
# Subcommands
# ---------------------------------------------------------------------------

def cmd_parse(args):
    cache_dir = resolve_cache_dir(args.cache_dir)
    token = load_token()
    summary = ensure_parsed(args.file, args, cache_dir, token)
    emit_json(summary)
    return 0


def cmd_read(args):
    if args.start < 0:
        raise MineruError("--start 不能为负数。")
    if args.length is not None and args.length <= 0:
        raise MineruError("--length 必须为正整数。")
    cache_dir = resolve_cache_dir(args.cache_dir)
    token = load_token()
    summary = ensure_parsed(args.file, args, cache_dir, token)
    require_complete(summary, "read")
    markdown_path = Path(summary["markdown_path"])
    text = read_text(markdown_path)
    total = len(text)
    start = min(args.start, total)
    if args.length is None:
        end = total
    else:
        end = min(total, start + args.length)
    content = text[start:end]
    sys.stdout.flush()
    try:
        sys.stdout.buffer.write(content.encode("utf-8"))
        sys.stdout.buffer.flush()
    except AttributeError:
        sys.stdout.write(content)
        sys.stdout.flush()
    log("已输出 %s 个字符（起始偏移 %s；文件共 %s 个字符；%s）" % (
        len(content), start, total, markdown_path))
    return 0


def outline_headings(text):
    headings = []
    fence_char = None
    fence_len = 0
    for number, line in enumerate(text.splitlines(), 1):
        match = re.match(r"^\s*(`{3,}|~{3,})", line)
        if match:
            marker = match.group(1)
            if fence_char is None:
                fence_char = marker[0]
                fence_len = len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len:
                fence_char = None
                fence_len = 0
            continue
        if fence_char is not None:
            continue
        heading = re.match(r"^ {0,3}(#{1,6})[ \t]+(.*?)[ \t]*#*[ \t]*$", line)
        if heading:
            headings.append({
                "line": number,
                "level": len(heading.group(1)),
                "title": heading.group(2).strip(),
            })
    return headings


def cmd_outline(args):
    cache_dir = resolve_cache_dir(args.cache_dir)
    token = load_token()
    summary = ensure_parsed(args.file, args, cache_dir, token)
    require_complete(summary, "outline")
    markdown_path = summary["markdown_path"]
    text = read_text(markdown_path)
    emit_json({
        "file": summary["file"],
        "markdown_path": markdown_path,
        "headings": outline_headings(text),
    })
    return 0


def _clip_line(line, start, end, limit=1200):
    if len(line) <= limit:
        return line
    radius = limit // 2
    left = max(0, min(start, len(line)) - radius)
    right = min(len(line), max(end, left) + radius)
    prefix = "..." if left > 0 else ""
    suffix = "..." if right < len(line) else ""
    return prefix + line[left:right] + suffix


def cmd_search(args):
    cache_dir = resolve_cache_dir(args.cache_dir)
    token = load_token()
    summary = ensure_parsed(args.file, args, cache_dir, token)
    require_complete(summary, "search")
    if not args.query:
        raise MineruError("搜索内容不能为空。")
    flags = 0 if args.case_sensitive else re.IGNORECASE
    try:
        pattern = re.compile(args.query if args.regex else re.escape(args.query),
                             flags)
    except re.error as exc:
        raise MineruError("无效的搜索表达式：%s" % exc)
    if args.max <= 0:
        raise MineruError("--max 必须为正整数。")
    if args.context < 0:
        raise MineruError("--context 不能为负数。")
    lines = read_text(summary["markdown_path"]).splitlines()
    matches = []
    truncated = False
    for index, line in enumerate(lines):
        found = pattern.search(line)
        if not found:
            continue
        if len(matches) >= args.max:
            truncated = True
            break
        before = []
        after = []
        if args.context:
            for offset in range(max(0, index - args.context), index):
                before.append({"line": offset + 1,
                               "text": _clip_line(lines[offset], 0, 0)})
            for offset in range(index + 1,
                                min(len(lines), index + 1 + args.context)):
                after.append({"line": offset + 1,
                              "text": _clip_line(lines[offset], 0, 0)})
        matches.append({
            "line": index + 1,
            "text": _clip_line(line, found.start(), found.end()),
            "before": before,
            "after": after,
        })
    emit_json({
        "file": summary["file"],
        "markdown_path": summary["markdown_path"],
        "query": args.query,
        "matches": matches,
        "truncated": truncated,
    })
    return 0


def cmd_list(args):
    cache_dir = resolve_cache_dir(args.cache_dir)
    entries_root = cache_dir / "entries"
    completed = []
    pending = []
    if entries_root.is_dir():
        for meta_path in sorted(entries_root.glob("*/*/meta.json")):
            meta = load_json(meta_path)
            if not isinstance(meta, dict):
                continue
            entry = meta_path.parent
            result = meta.get("result") or {}
            markdown_path = entry / "result" / result.get("markdown", "full.md")
            item = {
                "file_name": (meta.get("file") or {}).get("name"),
                "sha256": (meta.get("file") or {}).get("sha256"),
                "model": meta.get("model"),
                "options": meta.get("options"),
                "completed_at": meta.get("completed_at"),
                "entry_dir": str(entry),
                "markdown_path": str(markdown_path),
                "markdown_exists": markdown_path.is_file(),
            }
            if meta.get("state") != "done":
                item["state"] = meta.get("state")
            completed.append(item)
        for task_path in sorted(entries_root.glob("*/*/task.json")):
            task = load_json(task_path)
            if not isinstance(task, dict):
                continue
            item = {
                "file_name": task.get("file_name"),
                "sha256": task.get("file_sha256"),
                "model": task.get("model"),
                "state": task.get("last_state") or task.get("state"),
                "created_at": task.get("created_at"),
                "entry_dir": str(task_path.parent),
            }
            if task.get("batch_id"):
                item["batch_id"] = task.get("batch_id")
            pending.append(item)
    completed.sort(key=lambda x: x.get("completed_at") or "", reverse=True)
    pending.sort(key=lambda x: x.get("created_at") or "", reverse=True)
    emit_json({
        "cache_dir": str(cache_dir),
        "entries": completed,
        "pending_tasks": pending,
    })
    return 0


def cmd_doctor(args):
    cache_dir = resolve_cache_dir(args.cache_dir)
    token = load_token()
    writable = False
    cache_note = ""
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        probe = cache_dir / ".write-test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        writable = True
    except OSError as exc:
        cache_note = str(exc)
    try:
        proxies = urllib.request.getproxies() or {}
        proxy_keys = sorted(k for k in proxies.keys() if k != "no")
    except Exception:
        proxy_keys = []
    issues = []
    if not token:
        issues.append("环境变量 %s 未设置" % TOKEN_ENV)
    if not writable:
        issues.append("缓存目录不可写：%s" % cache_note)
    emit_json({
        "ok": bool(token and writable),
        "ready": bool(token and writable),
        "token_env": TOKEN_ENV,
        "token_present": bool(token),
        "token_page": TOKEN_PAGE_URL,
        "cache_dir": str(cache_dir),
        "cache_writable": writable,
        "cache_note": cache_note,
        "api_base": API_BASE,
        "api_docs": API_DOCS_URL,
        "python": sys.version.split()[0],
        "platform": sys.platform,
        "proxies_detected": proxy_keys,
        "issues": issues,
    })
    return 0


# ---------------------------------------------------------------------------
# CLI wiring
# ---------------------------------------------------------------------------

def add_parse_options(parser, include_no_wait=False):
    parser.add_argument("--model", choices=["vlm", "pipeline", "MinerU-HTML"],
                        default=None,
                        help="解析模型：vlm（PDF 默认，推荐）、pipeline；"
                             "HTML 文件自动使用 MinerU-HTML")
    parser.add_argument("--language", default="ch",
                        help="文档语言，默认 ch（中英文）；纯英文可用 en")
    parser.add_argument("--ocr", action="store_true", default=False,
                        help="开启 OCR（扫描件/纯图片 PDF 建议开启）")
    parser.add_argument("--no-formula", dest="formula", action="store_false",
                        default=True, help="关闭公式识别")
    parser.add_argument("--no-table", dest="table", action="store_false",
                        default=True, help="关闭表格识别")
    parser.add_argument("--pages", default=None,
                        help='页码范围，例如 "2,4-6" 或 "1-10"')
    parser.add_argument("--extra-formats", default=None,
                        help="额外导出格式，逗号分隔：docx,html,latex")
    parser.add_argument("--force", action="store_true", default=False,
                        help="忽略已有缓存并重新解析（会消耗额度）")
    parser.add_argument("--timeout", type=float, default=DEFAULT_WAIT_SECONDS,
                        help="等待解析完成的总秒数，默认 %s；0 表示提交后立即返回"
                             % int(DEFAULT_WAIT_SECONDS))
    parser.add_argument("--interval", type=float,
                        default=DEFAULT_INTERVAL_SECONDS,
                        help="首次轮询间隔秒数，默认 3（之后会逐渐放慢）")
    parser.add_argument("--cache-dir", default=None,
                        help="缓存目录（默认按用户缓存目录；也可用 MINERU_CACHE_DIR）")
    parser.add_argument("--quiet", action="store_true", default=False,
                        help="不在 stderr 输出进度日志")
    if include_no_wait:
        parser.add_argument("--no-wait", action="store_true", default=False,
                            help="提交并上传后立即返回；再次运行同一命令会继续等待")


def build_parser():
    parser = argparse.ArgumentParser(
        prog="mineru.py",
        description="用 MinerU 精准解析 API 解析文档，并按文件内容哈希 + 解析参数"
                    "缓存结果。Token 仅从环境变量 %s 读取。" % TOKEN_ENV)
    subparsers = parser.add_subparsers(dest="command", required=True)

    parse_parser = subparsers.add_parser(
        "parse", help="解析文件并返回 JSON 摘要（命中缓存时不会调用 API）")
    parse_parser.add_argument("file", help="要解析的文件路径")
    add_parse_options(parse_parser, include_no_wait=True)
    parse_parser.set_defaults(func=cmd_parse)

    read_parser = subparsers.add_parser(
        "read", help="确保已解析，并把 Markdown 输出到 stdout")
    read_parser.add_argument("file", help="文件路径")
    read_parser.add_argument("--start", type=int, default=0,
                             help="从 Markdown 的第几个字符开始，默认 0")
    read_parser.add_argument("--length", type=int, default=None,
                             help="最多输出多少个字符（默认全部）")
    add_parse_options(read_parser)
    read_parser.set_defaults(func=cmd_read)

    outline_parser = subparsers.add_parser(
        "outline", help="输出 Markdown 标题大纲（JSON）")
    outline_parser.add_argument("file", help="文件路径")
    add_parse_options(outline_parser)
    outline_parser.set_defaults(func=cmd_outline)

    search_parser = subparsers.add_parser(
        "search", help="在已解析的 Markdown 中搜索（JSON，带行号）")
    search_parser.add_argument("file", help="文件路径")
    search_parser.add_argument("query", help="要搜索的文本或正则表达式")
    search_parser.add_argument("--regex", action="store_true", default=False,
                               help="把 query 当作正则表达式")
    search_parser.add_argument("--case-sensitive", action="store_true",
                               default=False, help="区分大小写（默认不区分）")
    search_parser.add_argument("--context", type=int, default=0,
                               help="每个匹配项显示前后多少行，默认 0")
    search_parser.add_argument("--max", type=int, default=20,
                               help="最多返回多少个匹配行，默认 20")
    add_parse_options(search_parser)
    search_parser.set_defaults(func=cmd_search)

    list_parser = subparsers.add_parser(
        "list", help="列出缓存中的已完成结果和未完成任务")
    list_parser.add_argument("--cache-dir", default=None)
    list_parser.add_argument("--quiet", action="store_true", default=False)
    list_parser.set_defaults(func=cmd_list)

    doctor_parser = subparsers.add_parser(
        "doctor", help="检查 Token、缓存目录和代理环境")
    doctor_parser.add_argument("--cache-dir", default=None)
    doctor_parser.add_argument("--quiet", action="store_true", default=False)
    doctor_parser.set_defaults(func=cmd_doctor)

    return parser


def main(argv=None):
    global QUIET
    # Avoid Windows console encoding failures for Chinese paths/messages.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    parser = build_parser()
    args = parser.parse_args(argv)
    QUIET = bool(getattr(args, "quiet", False))
    try:
        return args.func(args)
    except MineruError as exc:
        log_error(format_error_output(exc))
        return 1
    except KeyboardInterrupt:
        print(
            "\n[mineru] 已中断。已提交的任务保存在缓存目录中，重新运行同一命令会继续"
            "等待/下载或重试下载，不会重复解析。",
            file=sys.stderr, flush=True)
        return 130
    except Exception as exc:
        if os.environ.get("MINERU_DEBUG"):
            traceback.print_exc()
        log_error("未预期错误：%s: %s" % (type(exc).__name__, exc))
        return 1


if __name__ == "__main__":
    sys.exit(main())
