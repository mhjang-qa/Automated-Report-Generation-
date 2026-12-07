#!/usr/bin/env python3
import base64
import ipaddress
import json
import os
import re
import hashlib
import secrets
from http.cookies import SimpleCookie
import socket
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from notion_html_service import GenerateRequest, generate_report, list_target_versions
from pdf_analysis import (
    MAX_PDF_BYTES, PDF_PROMPT_RULES, PdfAnalysisError, PdfSummaryFormatError,
    merge_pdf_summaries, pdf_summary_items, read_pdf_pages,
)
from pdf_source import MAX_PDF_PAGES
from ticket_sources import normalize_notion, normalize_pdf, pdf_chunks


ROOT = Path(__file__).resolve().parent
STATIC_DIR = ROOT / "static"
LOADING_DIR = ROOT / "logding"
TARGET_DB_URL_DEFAULT = "https://app.notion.com/p/39673fbd1951801baa4dea29b16a155a?v=39673fbd19518011b206000c9f5cdcfb&source=copy_link"
TARGET_DATABASE_ID_DEFAULT = "39673fbd-1951-801b-aa4d-ea29b16a155a"
PUBLIC_LANDING_URL_DEFAULT = "https://mhjang-qa.github.io/Automated-Report-Generation-/"
LOCALIZATION_VALIDATOR_URL_DEFAULT = "http://127.0.0.1:5173/"
LOCALIZATION_VALIDATOR_REPO_URL = "https://github.com/mhjang-qa/go_hanpass_localization_validator"
NOTION_VERSION = "2022-06-28"
DEFAULT_GEMINI_MODEL = "gemini-2.5-flash-lite"
DEFAULT_GEMINI_FALLBACK_MODELS = "gemini-2.5-flash,gemini-3.1-flash-lite"
DEFAULT_SUMMARY_CONTENT_LIMIT = 12000
DEFAULT_TC_SOURCE_LIMIT = 6000
DEFAULT_GEMINI_429_COOLDOWN_SECONDS = 60
DEFAULT_NOTION_IMAGE_LIMIT = 4
DEFAULT_NOTION_IMAGE_MAX_BYTES = 4 * 1024 * 1024
DEFAULT_NOTION_COMMENT_LIMIT = 30
DEFAULT_NOTION_COMMENT_BLOCK_SCAN_LIMIT = 80
DEFAULT_NOTION_COMMENTS_VERSION = "2026-03-11"
DEFAULT_PIXEL_PROXY_MAX_BYTES = 2 * 1024 * 1024
PIXELAUDIT_MOBILE_UA = "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Mobile Safari/537.36"
DEFAULT_FIGMA_RENDER_CACHE_TTL_SECONDS = 60 * 60 * 6
DEFAULT_FIGMA_RENDER_CACHE_MAX_ITEMS = 24
GEMINI_429_MESSAGE = "Gemini API 사용 제한(429)이 발생했습니다. 쿼터 소진, 분당 요청 제한, 토큰 사용량 초과 중 하나일 수 있습니다. 잠시 후 다시 시도하거나 입력 본문을 줄여 주세요."
ACTIVE_ANALYZE_LOCK = threading.Lock()
ACTIVE_ANALYZE_KEYS = set()
GEMINI_LIMIT_LOCK = threading.Lock()
GEMINI_LIMIT_UNTIL = 0.0
GEMINI_LIMIT_REASON = ""
GEMINI_LIMIT_DETAILS = {}
FIGMA_RENDER_CACHE_LOCK = threading.Lock()
FIGMA_RENDER_CACHE = {}
EMBED_JOBS_LOCK = threading.Lock()
EMBED_JOBS = {}
EMBED_JOB_TTL_SECONDS = 3600
EMBED_JOB_MAX_ACTIVE = 2
PDF_ANALYSIS_PATH = "/api/pdf-analysis"
PDF_JOBS_LOCK = threading.Lock()
PDF_JOBS = {}
PDF_JOB_TTL_SECONDS = 600
PDF_JOB_MAX_ACTIVE = 2
PDF_UPLOAD_SLOTS = threading.BoundedSemaphore(PDF_JOB_MAX_ACTIVE)


class UserFacingError(Exception):
    def __init__(self, message, status=400, extra=None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.extra = extra or {}


def load_env():
    env_path = ROOT / ".env"
    if not env_path.exists():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


load_env()


def json_response(handler, status, payload, extra_headers=None):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    for key, value in extra_headers or ():
        handler.send_header(key, value)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Access-Control-Allow-Origin", "*")
    handler.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
    handler.send_header("Access-Control-Allow-Headers", "Content-Type")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def read_json_body(handler):
    length = int(handler.headers.get("Content-Length", "0") or "0")
    if length <= 0:
        return {}
    raw = handler.rfile.read(length)
    try:
        return json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError:
        raise UserFacingError("요청 형식이 올바르지 않습니다.", 400)


def require_env(name, label):
    value = os.environ.get(name, "").strip()
    if not value:
        raise UserFacingError(f"{label} 환경변수가 설정되어 있지 않습니다.", 500)
    return value


def env_int(name, default, minimum=1):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        print(f"[Config] {name} must be an integer. Using default {default}.", file=sys.stderr)
        return default
    if value < minimum:
        print(f"[Config] {name} must be >= {minimum}. Using default {default}.", file=sys.stderr)
        return default
    return value


def env_csv(name, default=""):
    raw = os.environ.get(name, default).strip()
    if not raw:
        return []
    return [item.strip() for item in raw.split(",") if item.strip()]


def unique_ordered(items):
    seen = set()
    result = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            result.append(item)
    return result


def log_event(request_id, message):
    print(f"[request_id={request_id}] {message}", file=sys.stderr)


def parse_gemini_error_body(body):
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return {"raw": body}
    error = data.get("error") or {}
    parsed = {
        "status": error.get("status"),
        "message": error.get("message"),
        "code": error.get("code"),
        "violations": [],
        "retryDelaySeconds": None,
    }
    for detail in error.get("details", []) or []:
        detail_type = detail.get("@type", "")
        if detail_type.endswith("RetryInfo") and detail.get("retryDelay"):
            parsed["retryDelaySeconds"] = parse_retry_delay_seconds(detail.get("retryDelay"))
        violations = detail.get("violations") or detail.get("quotaViolations") or []
        for violation in violations:
            parsed["violations"].append(
                {
                    "quotaMetric": violation.get("quotaMetric"),
                    "quotaId": violation.get("quotaId"),
                    "quotaDimensions": violation.get("quotaDimensions"),
                    "quotaValue": violation.get("quotaValue"),
                }
            )
    if parsed["retryDelaySeconds"] is None and parsed["message"]:
        match = re.search(r"retry in ([0-9.]+)s", parsed["message"], re.IGNORECASE)
        if match:
            parsed["retryDelaySeconds"] = max(1, int(float(match.group(1)) + 0.999))
    return parsed


def parse_retry_delay_seconds(value):
    if not value:
        return None
    text = str(value).strip()
    if text.isdigit():
        return max(1, int(text))
    match = re.fullmatch(r"([0-9.]+)s", text)
    if match:
        return max(1, int(float(match.group(1)) + 0.999))
    return None


def summarize_gemini_limit(parsed):
    violations = parsed.get("violations") or []
    quota_ids = " ".join(str(item.get("quotaId") or "") for item in violations)
    metrics = " ".join(str(item.get("quotaMetric") or "") for item in violations)
    if "PerDay" in quota_ids:
        return "Gemini 일일 요청 한도 또는 무료 티어 한도에 도달했습니다."
    if "PerMinute" in quota_ids or "input_token_count" in metrics:
        return "Gemini 분당 요청/토큰 제한에 도달했습니다."
    if parsed.get("status") == "RESOURCE_EXHAUSTED":
        return "Gemini 프로젝트 사용 제한에 도달했습니다."
    return "Gemini API 사용 제한이 발생했습니다."


def gemini_limit_state():
    with GEMINI_LIMIT_LOCK:
        remaining = max(0, int(GEMINI_LIMIT_UNTIL - time.time() + 0.999))
        return {
            "available": remaining <= 0,
            "retryAfterSeconds": remaining,
            "reason": GEMINI_LIMIT_REASON,
            "details": GEMINI_LIMIT_DETAILS,
        }


def set_gemini_limit_cooldown(request_id, parsed, retry_after=None):
    global GEMINI_LIMIT_UNTIL, GEMINI_LIMIT_REASON, GEMINI_LIMIT_DETAILS
    retry_seconds = parse_retry_delay_seconds(retry_after) if retry_after else None
    retry_seconds = retry_seconds or parsed.get("retryDelaySeconds")
    retry_seconds = retry_seconds or env_int("GEMINI_429_COOLDOWN_SECONDS", DEFAULT_GEMINI_429_COOLDOWN_SECONDS)
    retry_seconds = max(1, retry_seconds)
    reason = summarize_gemini_limit(parsed)
    with GEMINI_LIMIT_LOCK:
        GEMINI_LIMIT_UNTIL = max(GEMINI_LIMIT_UNTIL, time.time() + retry_seconds)
        GEMINI_LIMIT_REASON = reason
        GEMINI_LIMIT_DETAILS = {
            "status": parsed.get("status"),
            "code": parsed.get("code"),
            "violations": parsed.get("violations") or [],
        }
    log_event(request_id, f"Gemini cooldown enabled seconds={retry_seconds} reason={reason}")
    return retry_seconds, reason


def gemini_limit_error_payload(retry_seconds, reason):
    message = (
        f"{GEMINI_429_MESSAGE} 현재 Gemini 호출을 약 {retry_seconds}초 동안 일시 중지했습니다. "
        f"원인: {reason}"
    )
    return UserFacingError(
        message,
        429,
        {
            "geminiUnavailable": True,
            "retryAfterSeconds": retry_seconds,
            "reason": reason,
        },
    )


def raise_if_gemini_limited(request_id, operation):
    state = gemini_limit_state()
    if state["available"]:
        return
    log_event(
        request_id,
        f"Gemini {operation} blocked by cooldown retry_after={state['retryAfterSeconds']} reason={state['reason']}",
    )
    raise gemini_limit_error_payload(state["retryAfterSeconds"], state["reason"])


def extract_notion_id(url):
    if not url or not url.strip():
        raise UserFacingError("노션 링크를 입력해 주세요.", 400)
    parsed = urllib.parse.urlparse(url.strip())
    host = parsed.netloc.lower()
    if "notion." not in host and "notion.site" not in host:
        raise UserFacingError("올바른 노션 링크를 입력해 주세요.", 400)

    # A database link may explicitly open a page with p=. v= identifies a view,
    # not a page, and must never override the page ID in the URL path.
    query = urllib.parse.parse_qs(parsed.query)
    if query.get("p"):
        return normalize_uuid(query["p"][-1])
    candidates = re.findall(
        r"(?i)([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{32})",
        parsed.path,
    )
    if not candidates:
        raise UserFacingError("노션 페이지 ID를 링크에서 찾을 수 없습니다.", 400)
    return normalize_uuid(candidates[-1])


def extract_notion_database_id(url):
    if not url or not url.strip():
        raise UserFacingError("대상 노션 DB URL이 설정되어 있지 않습니다.", 500)
    parsed = urllib.parse.urlparse(url.strip())
    host = parsed.netloc.lower()
    if "notion." not in host and "notion.site" not in host:
        raise UserFacingError("대상 노션 DB URL 형식이 올바르지 않습니다.", 500)

    path_candidates = re.findall(r"(?i)([0-9a-f]{32})", parsed.path)
    if not path_candidates:
        path_candidates = re.findall(
            r"(?i)([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
            parsed.path,
        )
    if path_candidates:
        return normalize_uuid(path_candidates[-1])
    return extract_notion_id(url)


def normalize_uuid(value):
    compact = value.replace("-", "").lower()
    if not re.fullmatch(r"[0-9a-f]{32}", compact):
        raise UserFacingError("노션 ID 형식이 올바르지 않습니다.", 400)
    return f"{compact[0:8]}-{compact[8:12]}-{compact[12:16]}-{compact[16:20]}-{compact[20:32]}"


def notion_request(method, path, payload=None):
    token = require_env("NOTION_TOKEN", "NOTION_TOKEN")
    url = f"https://api.notion.com/v1{path}"
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Notion-Version", NOTION_VERSION)
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=40) as resp:
            body = resp.read().decode("utf-8")
            return json.loads(body) if body else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        print(f"[Notion API] {method} {path} failed: {exc.code} {detail}", file=sys.stderr)
        if exc.code in (401, 403):
            raise UserFacingError("노션 접근 권한이 없습니다. Integration 연결과 토큰 권한을 확인해 주세요.", 502)
        if exc.code == 404:
            raise UserFacingError("노션 페이지 또는 DB를 찾을 수 없습니다. 링크와 Integration 공유 여부를 확인해 주세요.", 404)
        raise UserFacingError("노션 API 요청에 실패했습니다. 잠시 후 다시 시도해 주세요.", 502)
    except urllib.error.URLError as exc:
        print(f"[Notion API] network error: {exc}", file=sys.stderr)
        raise UserFacingError("노션 API에 연결할 수 없습니다. 네트워크 상태를 확인해 주세요.", 502)


def rich_text_plain(items):
    return "".join(item.get("plain_text", "") for item in items or [])


def property_to_text(prop):
    kind = prop.get("type")
    if kind == "title":
        return rich_text_plain(prop.get("title"))
    if kind == "rich_text":
        return rich_text_plain(prop.get("rich_text"))
    if kind == "select":
        return (prop.get("select") or {}).get("name", "")
    if kind == "multi_select":
        return ", ".join(item.get("name", "") for item in prop.get("multi_select", []))
    if kind == "status":
        return (prop.get("status") or {}).get("name", "")
    if kind == "date":
        date = prop.get("date") or {}
        return date.get("start", "")
    if kind == "url":
        return prop.get("url") or ""
    if kind == "number":
        return "" if prop.get("number") is None else str(prop.get("number"))
    if kind == "checkbox":
        return "true" if prop.get("checkbox") else "false"
    if kind == "people":
        return ", ".join(person.get("name", "") for person in prop.get("people", []))
    return ""


def block_to_text(block):
    kind = block.get("type")
    if not kind or kind not in block:
        return ""
    data = block[kind]
    if kind in {"paragraph", "heading_1", "heading_2", "heading_3", "bulleted_list_item", "numbered_list_item", "to_do", "quote", "callout"}:
        text = rich_text_plain(data.get("rich_text"))
        if kind == "heading_1":
            return f"# {text}"
        if kind == "heading_2":
            return f"## {text}"
        if kind == "heading_3":
            return f"### {text}"
        if kind == "bulleted_list_item":
            return f"- {text}"
        if kind == "numbered_list_item":
            return f"1. {text}"
        if kind == "to_do":
            return f"[{'x' if data.get('checked') else ' '}] {text}"
        if kind == "quote":
            return f"> {text}"
        return text
    if kind == "code":
        language = data.get("language", "")
        return f"```{language}\n{rich_text_plain(data.get('rich_text'))}\n```"
    if kind == "child_page":
        return data.get("title", "")
    if kind == "child_database":
        return data.get("title", "")
    if kind == "table_row":
        cells = [rich_text_plain(cell) for cell in data.get("cells", [])]
        return " | ".join(cells)
    return ""


def block_to_image(block):
    if block.get("type") != "image" or "image" not in block:
        return None
    data = block["image"]
    source_type = data.get("type")
    url = ""
    if source_type == "file":
        url = (data.get("file") or {}).get("url", "")
    elif source_type == "external":
        url = (data.get("external") or {}).get("url", "")
    if not url:
        return None
    return {
        "block_id": block.get("id", ""),
        "source_type": source_type or "unknown",
        "url": url,
        "caption": rich_text_plain(data.get("caption")),
    }


def get_page_title(page):
    for prop in page.get("properties", {}).values():
        if prop.get("type") == "title":
            title = rich_text_plain(prop.get("title"))
            if title:
                return title
    return "노션 티켓 요약"


def collect_blocks(block_id, depth=0, images=None, block_ids=None):
    if depth > 8:
        return []
    if images is None:
        images = []
    if block_ids is None:
        block_ids = []
    results = []
    cursor = None
    while True:
        qs = f"?page_size=100"
        if cursor:
            qs += f"&start_cursor={urllib.parse.quote(cursor)}"
        data = notion_request("GET", f"/blocks/{block_id}/children{qs}")
        for block in data.get("results", []):
            if block.get("id"):
                block_ids.append(block["id"])
            image = block_to_image(block)
            if image:
                images.append(image)
                caption = image["caption"] or "캡션 없음"
                results.append(f"[이미지 {len(images)}] {caption}")
            text = block_to_text(block)
            if text:
                results.append(text)
            if block.get("has_children"):
                results.extend(collect_blocks(block["id"], depth + 1, images, block_ids))
        if not data.get("has_more"):
            break
        cursor = data.get("next_cursor")
    return results


def comment_to_text(comment, index):
    text = rich_text_plain(comment.get("rich_text")).strip()
    if not text:
        text = "텍스트 없이 첨부만 있는 댓글"
    author = (comment.get("display_name") or {}).get("resolved_name") or "작성자 미상"
    created = comment.get("created_time") or ""
    edited = comment.get("last_edited_time") or ""
    edited_note = " / 수정됨" if edited and edited != created else ""
    return f"- 댓글 {index} [{created}{edited_note}] {author}: {text}"


def comment_attachment_images(comment, comment_index):
    text = rich_text_plain(comment.get("rich_text")).strip()
    caption_base = text[:120] if text else f"댓글 {comment_index} 첨부"
    images = []
    for attachment_index, attachment in enumerate(comment.get("attachments") or [], start=1):
        url = ""
        if isinstance(attachment, dict):
            if "file" in attachment:
                url = (attachment.get("file") or {}).get("url", "")
            elif "external" in attachment:
                url = (attachment.get("external") or {}).get("url", "")
        if not url:
            continue
        images.append(
            {
                "block_id": comment.get("id", ""),
                "source_type": "comment_attachment",
                "url": url,
                "caption": f"댓글 {comment_index} 첨부 이미지 {attachment_index}: {caption_base}",
            }
        )
    return images


def list_comments_for_block(block_id, remaining, request_id="-"):
    comments = []
    cursor = None
    while remaining > 0:
        page_size = min(100, remaining)
        qs = f"?block_id={urllib.parse.quote(block_id)}&page_size={page_size}"
        if cursor:
            qs += f"&start_cursor={urllib.parse.quote(cursor)}"
        token = require_env("NOTION_TOKEN", "NOTION_TOKEN")
        url = f"https://api.notion.com/v1/comments{qs}"
        req = urllib.request.Request(url, method="GET")
        req.add_header("Authorization", f"Bearer {token}")
        req.add_header("Notion-Version", os.environ.get("NOTION_COMMENTS_VERSION", DEFAULT_NOTION_COMMENTS_VERSION))
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = resp.read().decode("utf-8")
                data = json.loads(body) if body else {}
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            log_event(request_id, f"Notion comments failed block_id={block_id} status={exc.code} detail={detail[:500]}")
            if exc.code in {401, 403}:
                return comments, "노션 댓글 읽기 권한이 없습니다. Notion Integration의 comment read capability를 켜 주세요."
            if exc.code == 404:
                return comments, ""
            return comments, "노션 댓글 조회에 실패했습니다. 본문 기준으로 분석을 계속합니다."
        except urllib.error.URLError as exc:
            log_event(request_id, f"Notion comments network failed block_id={block_id}: {exc}")
            return comments, "노션 댓글 API에 연결할 수 없어 본문 기준으로 분석을 계속합니다."
        batch = data.get("results") or []
        comments.extend(batch)
        remaining -= len(batch)
        if not data.get("has_more"):
            break
        cursor = data.get("next_cursor")
    return comments, ""


def collect_comments(page_id, block_ids, request_id="-"):
    comment_limit = env_int("NOTION_COMMENT_LIMIT", DEFAULT_NOTION_COMMENT_LIMIT, minimum=0)
    if comment_limit <= 0:
        return [], [], ""
    block_scan_limit = env_int("NOTION_COMMENT_BLOCK_SCAN_LIMIT", DEFAULT_NOTION_COMMENT_BLOCK_SCAN_LIMIT, minimum=0)
    targets = [page_id, *block_ids[:block_scan_limit]]
    seen = set()
    comments = []
    warning = ""
    for target in targets:
        if len(comments) >= comment_limit:
            break
        batch, maybe_warning = list_comments_for_block(target, comment_limit - len(comments), request_id)
        if maybe_warning and not warning:
            warning = maybe_warning
            break
        for comment in batch:
            comment_id = comment.get("id")
            if comment_id and comment_id in seen:
                continue
            if comment_id:
                seen.add(comment_id)
            comments.append(comment)
            if len(comments) >= comment_limit:
                break
    lines = [comment_to_text(comment, index) for index, comment in enumerate(comments, start=1)]
    images = []
    for index, comment in enumerate(comments, start=1):
        images.extend(comment_attachment_images(comment, index))
    log_event(
        request_id,
        f"Notion comments collected comments={len(comments)} attachment_images={len(images)} targets_scanned={len(targets)} warning={'yes' if warning else 'no'}",
    )
    return lines, images, warning


def infer_image_mime(url, content_type=""):
    mime = (content_type or "").split(";", 1)[0].strip().lower()
    supported = {"image/png", "image/jpeg", "image/webp", "image/gif"}
    if mime in supported:
        return mime
    path = urllib.parse.urlparse(url).path.lower()
    if path.endswith(".png"):
        return "image/png"
    if path.endswith((".jpg", ".jpeg")):
        return "image/jpeg"
    if path.endswith(".webp"):
        return "image/webp"
    if path.endswith(".gif"):
        return "image/gif"
    return "image/jpeg"


def fetch_image_for_gemini(image, request_id, index):
    max_bytes = env_int("NOTION_IMAGE_MAX_BYTES", DEFAULT_NOTION_IMAGE_MAX_BYTES)
    req = urllib.request.Request(image["url"], method="GET", headers={"User-Agent": "Silce-QA/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            content_type = resp.headers.get("Content-Type", "")
            content_length = int(resp.headers.get("Content-Length", "0") or "0")
            if content_length and content_length > max_bytes:
                log_event(
                    request_id,
                    f"Notion image skipped index={index} reason=content_length_too_large bytes={content_length} max_bytes={max_bytes}",
                )
                return None
            raw = resp.read(max_bytes + 1)
            if len(raw) > max_bytes:
                log_event(
                    request_id,
                    f"Notion image skipped index={index} reason=download_too_large bytes>{max_bytes}",
                )
                return None
    except urllib.error.HTTPError as exc:
        log_event(request_id, f"Notion image fetch failed index={index} status={exc.code}")
        return None
    except urllib.error.URLError as exc:
        log_event(request_id, f"Notion image fetch network failed index={index}: {exc}")
        return None
    mime_type = infer_image_mime(image["url"], content_type)
    if not mime_type.startswith("image/"):
        log_event(request_id, f"Notion image skipped index={index} reason=unsupported_mime mime={mime_type}")
        return None
    log_event(
        request_id,
        f"Notion image prepared index={index} mime={mime_type} bytes={len(raw)} caption_length={len(image.get('caption') or '')}",
    )
    return {
        "mime_type": mime_type,
        "data": base64.b64encode(raw).decode("ascii"),
        "caption": image.get("caption") or "",
        "source_type": image.get("source_type") or "unknown",
    }


def prepare_gemini_images(images, request_id):
    image_limit = env_int("NOTION_IMAGE_LIMIT", DEFAULT_NOTION_IMAGE_LIMIT, minimum=0)
    if image_limit <= 0 or not images:
        return []
    prepared = []
    for index, image in enumerate(images[:image_limit], start=1):
        prepared_image = fetch_image_for_gemini(image, request_id, index)
        if prepared_image:
            prepared.append(prepared_image)
    if len(images) > image_limit:
        log_event(request_id, f"Notion images limited total={len(images)} sent={len(prepared)} limit={image_limit}")
    return prepared


def fetch_ticket(url, request_id="-"):
    page_id = extract_notion_id(url)
    page = notion_request("GET", f"/pages/{page_id}")
    title = get_page_title(page)
    property_lines = []
    for name, prop in page.get("properties", {}).items():
        text = property_to_text(prop)
        if text:
            property_lines.append(f"{name}: {text}")
    images = []
    block_ids = []
    block_lines = collect_blocks(page_id, images=images, block_ids=block_ids)
    comment_lines, comment_images, comment_warning = collect_comments(page_id, block_ids, request_id)
    content_parts = [*property_lines, *block_lines]
    if comment_lines:
        content_parts.extend(["", "[댓글/논의]", *comment_lines])
    elif comment_warning:
        content_parts.extend(["", f"[댓글/논의 조회 안내] {comment_warning}"])
    images.extend(comment_images)
    combined = "\n".join(content_parts).strip()
    if not combined:
        raise UserFacingError("노션 본문이 비어 있어 분석할 수 없습니다.", 400)
    return {
        "page_id": page_id,
        "title": title,
        "content": combined,
        "images": images,
        "comment_count": len(comment_lines),
        "comment_image_count": len(comment_images),
    }


def build_gemini_payload(prompt, max_tokens, images=None):
    parts = [{"text": prompt}]
    for index, image in enumerate(images or [], start=1):
        caption = image.get("caption") or "캡션 없음"
        parts.append({"text": f"[이미지 {index} 설명]\n{caption}"})
        parts.append(
            {
                "inline_data": {
                    "mime_type": image["mime_type"],
                    "data": image["data"],
                }
            }
        )
    return {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {
            "temperature": 0.2,
            "topP": 0.8,
            "maxOutputTokens": max_tokens,
        },
        "safetySettings": [
            {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_NONE"},
            {"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_NONE"},
            {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "BLOCK_NONE"},
            {"category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "BLOCK_NONE"},
        ],
    }


def gemini_request(prompt, max_tokens=4096, request_id="-", operation="gemini", images=None):
    raise_if_gemini_limited(request_id, operation)
    primary_key = require_env("GEMINI_API_KEY", "GEMINI_API_KEY")
    api_keys = [("GEMINI_API_KEY", primary_key)]
    secondary_key = os.environ.get("GEMINI_API_KEY_2", "").strip()
    if secondary_key:
        api_keys.append(("GEMINI_API_KEY_2", secondary_key))
    primary_model = os.environ.get("GEMINI_MODEL", DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL
    fallback_models = env_csv("GEMINI_FALLBACK_MODELS", DEFAULT_GEMINI_FALLBACK_MODELS)
    models = unique_ordered([primary_model, *fallback_models])
    active_images = list(images or [])
    payload = build_gemini_payload(prompt, max_tokens, active_images)
    payload_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    log_event(
        request_id,
        (
            f"Gemini {operation} payload prompt_length={len(prompt)} payload_bytes={len(payload_bytes)} "
            f"image_count={len(active_images)} max_tokens={max_tokens} models={','.join(models)}"
        ),
    )
    last_user_error = None
    last_429_parsed = None
    last_429_retry_after = None
    total_combos = len(models) * len(api_keys)
    combo_index = 0
    for model in models:
        for key_name, api_key in api_keys:
            combo_index += 1
            is_final_combo = combo_index == total_combos
            url = (
                "https://generativelanguage.googleapis.com/v1beta/models/"
                f"{urllib.parse.quote(model)}:generateContent?key={urllib.parse.quote(api_key)}"
            )
            for attempt in range(3):
                req = urllib.request.Request(
                    url,
                    data=payload_bytes,
                    method="POST",
                    headers={"Content-Type": "application/json"},
                )
                try:
                    log_event(
                        request_id,
                        f"Gemini {operation} request model={model} key_label={key_name} attempt={attempt + 1}",
                    )
                    with urllib.request.urlopen(req, timeout=90) as resp:
                        log_event(
                            request_id,
                            f"Gemini {operation} HTTP status={resp.status} model={model} key_label={key_name}",
                        )
                        data = json.loads(resp.read().decode("utf-8"))
                    candidates = data.get("candidates") or []
                    log_event(
                        request_id,
                        f"Gemini {operation} response candidates={len(candidates)} model={model} key_label={key_name}",
                    )
                    if not candidates:
                        log_event(request_id, f"Gemini {operation} no candidates response_head={json.dumps(data, ensure_ascii=False)[:2000]}")
                        raise UserFacingError("Gemini 응답이 비어 있습니다. 다시 시도해 주세요.", 502)
                    finish_reason = candidates[0].get("finishReason")
                    if finish_reason:
                        log_event(request_id, f"Gemini {operation} finishReason={finish_reason} model={model} key_label={key_name}")
                    if finish_reason == "MAX_TOKENS":
                        raise UserFacingError("Gemini 응답이 길이 제한으로 중단되었습니다. 입력 본문을 줄이거나 다시 시도해 주세요.", 502)
                    if finish_reason in {"SAFETY", "RECITATION"}:
                        raise UserFacingError("Gemini 응답이 안전 정책 또는 인용 제한으로 중단되었습니다. 입력 내용을 조정해 다시 시도해 주세요.", 502)
                    parts = candidates[0].get("content", {}).get("parts", [])
                    text = "\n".join(part.get("text", "") for part in parts).strip()
                    if not text:
                        log_event(request_id, f"Gemini {operation} empty text response_head={json.dumps(data, ensure_ascii=False)[:2000]}")
                        raise UserFacingError("Gemini 응답이 비어 있습니다. 다시 시도해 주세요.", 502)
                    if key_name != "GEMINI_API_KEY" or model != primary_model:
                        log_event(
                            request_id,
                            f"Gemini {operation} request succeeded with fallback model={model} key_label={key_name}",
                        )
                    return text
                except urllib.error.HTTPError as exc:
                    detail = exc.read().decode("utf-8", errors="replace")
                    retry_after = exc.headers.get("Retry-After")
                    log_event(
                        request_id,
                        f"Gemini {operation} HTTP status={exc.code} model={model} key_label={key_name} retry_after={retry_after}",
                    )
                    if exc.code == 429:
                        parsed = parse_gemini_error_body(detail)
                        last_429_parsed = parsed
                        last_429_retry_after = retry_after
                        log_event(request_id, f"Gemini {operation} 429 body={detail}")
                        log_event(request_id, f"Gemini {operation} 429 parsed={json.dumps(parsed, ensure_ascii=False)}")
                        retry_seconds = parse_retry_delay_seconds(retry_after) or parsed.get("retryDelaySeconds") or env_int(
                            "GEMINI_429_COOLDOWN_SECONDS",
                            DEFAULT_GEMINI_429_COOLDOWN_SECONDS,
                        )
                        last_user_error = gemini_limit_error_payload(retry_seconds, summarize_gemini_limit(parsed))
                        if not is_final_combo:
                            log_event(request_id, f"Gemini {operation} 429 failover to next model/key after model={model} key_label={key_name}")
                            break
                        retry_seconds, reason = set_gemini_limit_cooldown(request_id, parsed, retry_after)
                        last_user_error = gemini_limit_error_payload(retry_seconds, reason)
                        raise last_user_error
                    if exc.code == 400:
                        log_event(request_id, f"Gemini {operation} 400 body={detail[:3000]}")
                        parsed = parse_gemini_error_body(detail)
                        if active_images:
                            log_event(
                                request_id,
                                (
                                    f"Gemini {operation} 400 retry without images "
                                    f"model={model} key_label={key_name} image_count={len(active_images)}"
                                ),
                            )
                            active_images = []
                            payload = build_gemini_payload(prompt, max_tokens, active_images)
                            payload_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                            log_event(
                                request_id,
                                (
                                    f"Gemini {operation} text-only payload prompt_length={len(prompt)} "
                                    f"payload_bytes={len(payload_bytes)} image_count=0"
                                ),
                            )
                            continue
                        detail_message = parsed.get("message") or f"실패 모델: {model}"
                        last_user_error = UserFacingError(
                            f"Gemini 요청 형식 또는 모델 설정을 확인해 주세요. {detail_message[:300]}",
                            502,
                        )
                        if not is_final_combo:
                            log_event(request_id, f"Gemini {operation} 400 failover to next model/key after model={model} key_label={key_name}")
                            break
                        raise last_user_error
                    if exc.code in (401, 403):
                        raise UserFacingError(f"{key_name} 권한 또는 Gemini API 설정을 확인해 주세요.", 502)
                    last_user_error = UserFacingError("Gemini API 요청에 실패했습니다. 잠시 후 다시 시도해 주세요.", 502)
                    if exc.code == 503:
                        if attempt < 2:
                            sleep_s = 1.5 * (2 ** attempt)
                            log_event(request_id, f"Gemini {operation} 503 retry model={model} key_label={key_name} sleep={sleep_s}")
                            time.sleep(sleep_s)
                            continue
                        if not is_final_combo:
                            log_event(request_id, f"Gemini {operation} 503 failover to next model/key after model={model} key_label={key_name}")
                            break
                    raise last_user_error
                except (urllib.error.URLError, TimeoutError, socket.timeout) as exc:
                    log_event(request_id, f"Gemini {operation} network/timeout error model={model} key_label={key_name}: {exc}")
                    last_user_error = UserFacingError("Gemini API에 연결할 수 없습니다. 네트워크 상태를 확인해 주세요.", 502)
                    if active_images:
                        log_event(
                            request_id,
                            (
                                f"Gemini {operation} network/timeout retry without images "
                                f"model={model} key_label={key_name} image_count={len(active_images)}"
                            ),
                        )
                        active_images = []
                        payload = build_gemini_payload(prompt, max_tokens, active_images)
                        payload_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                        log_event(
                            request_id,
                            (
                                f"Gemini {operation} text-only payload prompt_length={len(prompt)} "
                                f"payload_bytes={len(payload_bytes)} image_count=0"
                            ),
                        )
                        continue
                    if attempt < 2:
                        sleep_s = 1.5 * (2 ** attempt)
                        log_event(request_id, f"Gemini {operation} network/timeout retry model={model} key_label={key_name} sleep={sleep_s}")
                        time.sleep(sleep_s)
                        continue
                    if not is_final_combo:
                        log_event(request_id, f"Gemini {operation} network/timeout failover to next model/key after model={model} key_label={key_name}")
                        break
                    raise last_user_error
                except UserFacingError:
                    raise
    if last_user_error:
        if last_429_parsed:
            retry_seconds, reason = set_gemini_limit_cooldown(request_id, last_429_parsed, last_429_retry_after)
            raise gemini_limit_error_payload(retry_seconds, reason)
        raise last_user_error
    raise UserFacingError("Gemini 응답 생성에 실패했습니다. 잠시 후 다시 시도해 주세요.", 502)


def build_summary_prompt(title, content, *, pdf=False, retry_pages=()):
    content_limit = env_int("SUMMARY_CONTENT_LIMIT", DEFAULT_SUMMARY_CONTENT_LIMIT)
    limited_content = content[:content_limit]
    rules = (
        PDF_PROMPT_RULES if pdf else
        "본문 하단에 [댓글/논의] 섹션이 있으면 최신 논의와 변경 요청으로 간주해 문서 본문보다 우선해서 반영한다."
    )
    if retry_pages:
        references = ", ".join(f"[PDF · p.{page}]" for page in sorted(retry_pages))
        rules += (
            "\n다섯 섹션의 제목을 그대로 출력한다. 각 항목은 한 줄의 불릿으로 작성한다."
            f" 이번 본문에서 인용할 수 있는 페이지 표기는 {references}뿐이다."
            " 근거 페이지가 있는 항목을 모두 유지한다. 해당 항목이 없는 섹션에만 '- 티켓 내 명시 없음'을 쓴다."
        )
    document = "PDF 문서를" if pdf else "기획서가 부족한 노션 티켓을"
    return f"""
너는 시니어 QA와 서비스 기획 리뷰어다. {document} 읽고 QA가 바로 이해할 수 있게 분석 요약을 작성한다.

반드시 아래 Markdown 형식만 출력한다. 코드블록, 머리말, 부연 설명은 금지한다.

<aside>

**작업 내용 요약**

**목적**

- 해당 작업의 목적을 요약

**현상**

- 현재 발생 중인 문제 또는 기존 동작 요약

**개선 사항**

- 변경/개선되어야 하는 정책, 화면, 기능 요약

**검증 포인트**

- QA 관점에서 반드시 확인해야 할 항목 나열

**배경**

- 해당 작업이 필요한 사유 및 정책적 배경 요약

</aside>

각 섹션은 티켓 근거가 부족하면 "티켓 내 명시 없음"이라고 적고, 추정은 "추정:"으로 표시한다.
{rules}

[티켓 제목]
{title}

[티켓 내용]
{limited_content}
""".strip()


def build_tc_prompt(title, summary, source_content):
    source_limit = env_int("TC_SOURCE_LIMIT", DEFAULT_TC_SOURCE_LIMIT)
    limited_source = source_content[:source_limit]
    return f"""
너는 시니어 QA 리드다. 아래 티켓 요약을 기반으로 실제 실행 가능한 테스트 케이스를 작성한다.

규칙:
- Markdown Table 형식만 출력한다.
- 표 밖의 설명, 코드블록, 인사말은 금지한다.
- 하나의 TC에는 하나의 검증 목적만 포함한다.
- 정책, 예외, 데이터 정합성, 권한, 회귀 영향까지 고려한다.
- AOS / iOS / Comment 컬럼은 제목만 유지하고 각 행의 내용은 공란으로 둔다.
- Priority는 P1, P2, P3 중 하나만 사용한다.
- Type은 Functional, UI, UX, Negative, Boundary, Accessibility, Localization, Responsive 중 하나만 사용한다.

반드시 이 헤더를 사용한다:
| TC-ID | Priority | Type | Screen | Preconditions | Test Case | Description | Expected Result | AOS | iOS | Comment |
|---|---|---|---|---|---|---|---|---|---|---|

[티켓 제목]
{title}

[요약]
{summary}

[원문 참고]
{limited_source}
""".strip()


def clean_markdown_table(text):
    lines = [line.rstrip() for line in text.strip().splitlines() if line.strip()]
    table = [line for line in lines if line.lstrip().startswith("|") and line.rstrip().endswith("|")]
    if len(table) < 2:
        raise UserFacingError("TC 생성 결과가 Markdown Table 형식이 아닙니다. 다시 생성해 주세요.", 502)
    expected = "| TC-ID | Priority | Type | Screen | Preconditions | Test Case | Description | Expected Result | AOS | iOS | Comment |"
    if normalize_table_line(table[0]) != normalize_table_line(expected):
        raise UserFacingError("TC 생성 결과의 컬럼 형식이 올바르지 않습니다. 다시 생성해 주세요.", 502)
    return "\n".join(table)


def markdown_table_to_rows(text):
    clean = clean_markdown_table(text)
    rows = []
    for line in clean.splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if all(re.fullmatch(r":?-{3,}:?", cell.replace(" ", "")) for cell in cells):
            continue
        rows.append(cells)
    if len(rows) < 2:
        raise UserFacingError("TC 표로 변환할 데이터가 부족합니다. 다시 생성해 주세요.", 502)
    width = len(rows[0])
    normalized = []
    for row in rows:
        if len(row) < width:
            row = row + [""] * (width - len(row))
        elif len(row) > width:
            row = row[: width - 1] + [" | ".join(row[width - 1 :])]
        normalized.append(row)
    return normalized


def normalize_table_line(line):
    return re.sub(r"\s+", " ", line.strip())


def ensure_target_database():
    target = os.environ.get("NOTION_TARGET_DATABASE_ID", "").strip()
    if not target:
        target_url = os.environ.get("NOTION_TARGET_DB_URL", TARGET_DB_URL_DEFAULT).strip()
        if target_url == TARGET_DB_URL_DEFAULT:
            target = TARGET_DATABASE_ID_DEFAULT
        else:
            target = extract_notion_database_id(target_url)
    target = normalize_uuid(target)
    try:
        db = notion_request("GET", f"/databases/{target}")
    except UserFacingError as exc:
        if exc.status == 404:
            raise UserFacingError(
                f"대상 노션 DB({target})를 찾을 수 없습니다. 해당 DB를 Notion Integration에 공유했는지 확인해 주세요.",
                404,
            )
        raise
    props = db.get("properties", {})
    title_name = None
    for name, prop in props.items():
        if prop.get("type") == "title":
            title_name = name
            break
    if not title_name:
        raise UserFacingError("대상 노션 DB에 제목 속성이 없습니다.", 502)

    required = {
        "원본 노션 링크": {"url": {}},
        "요약 상태": {"select": {"options": [{"name": "요약 완료", "color": "green"}, {"name": "실패", "color": "red"}]}},
        "생성 일시": {"date": {}},
        "TC 생성 여부": {"checkbox": {}},
    }
    missing = {name: spec for name, spec in required.items() if name not in props}
    if missing:
        notion_request("PATCH", f"/databases/{target}", {"properties": missing})
        db = notion_request("GET", f"/databases/{target}")
    return target, title_name, db


def rt(text, bold=False):
    text = str(text or "")
    if len(text) > 1900:
        text = text[:1897] + "..."
    return [{"type": "text", "text": {"content": text}, "annotations": {"bold": bool(bold)}}]


def paragraph(text):
    return {"object": "block", "type": "paragraph", "paragraph": {"rich_text": rt(text)}} if text else {"object": "block", "type": "paragraph", "paragraph": {"rich_text": []}}


def heading(text, level=2):
    block_type = f"heading_{level}"
    return {"object": "block", "type": block_type, block_type: {"rich_text": rt(text, True)}}


def bullet(text):
    return {"object": "block", "type": "bulleted_list_item", "bulleted_list_item": {"rich_text": rt(text)}}


def code_block(text, language="markdown"):
    chunks = chunk_text(text, 1900)
    if len(chunks) == 1:
        rich = rt(chunks[0])
    else:
        rich = [{"type": "text", "text": {"content": chunk}} for chunk in chunks[:50]]
    return {"object": "block", "type": "code", "code": {"rich_text": rich, "language": language}}


def table_block(rows):
    width = len(rows[0])
    return {
        "object": "block",
        "type": "table",
        "table": {
            "table_width": width,
            "has_column_header": True,
            "has_row_header": False,
            "children": [table_row(row, width, is_header=(index == 0)) for index, row in enumerate(rows)],
        },
    }


def table_row(cells, width, is_header=False):
    normalized = (cells + [""] * width)[:width]
    return {
        "object": "block",
        "type": "table_row",
        "table_row": {"cells": [rt(cell, bold=is_header) for cell in normalized]},
    }


def column(children):
    return {"object": "block", "type": "column", "column": {"children": children}}


def column_list(left_children, right_children):
    return {
        "object": "block",
        "type": "column_list",
        "column_list": {
            "children": [
                column(left_children or [paragraph("")]),
                column(right_children or [paragraph("")]),
            ]
        },
    }


def chunk_text(text, size):
    text = text or ""
    return [text[i : i + size] for i in range(0, len(text), size)] or [""]


def summary_blocks(summary):
    return [
        {
            "object": "block",
            "type": "callout",
            "callout": {
                "icon": {"type": "emoji", "emoji": "📝"},
                "rich_text": rt("작업 내용 요약", True),
                "children": markdown_summary_children(summary),
            },
        }
    ]


def infer_test_type(text):
    compact = text.lower()
    if any(keyword in compact for keyword in ["ui", "화면", "노출", "버튼", "팝업", "문구"]):
        return "UI/기능 검증"
    if any(keyword in compact for keyword in ["정책", "권한", "제한", "상태", "조건"]):
        return "정책/기능 검증"
    if any(keyword in compact for keyword in ["api", "db", "데이터", "저장", "정합성"]):
        return "데이터 정합성/기능 검증"
    return "기능/회귀 검증"


def infer_platform(text):
    compact = text.lower()
    platforms = []
    if any(keyword in compact for keyword in ["aos", "android", "안드로이드"]):
        platforms.append("AOS")
    if any(keyword in compact for keyword in ["ios", "iphone", "아이폰"]):
        platforms.append("iOS")
    if any(keyword in compact for keyword in ["web", "웹", "pc", "admin", "관리자"]):
        platforms.append("Web")
    if any(keyword in compact for keyword in ["app", "앱", "모바일"]):
        for item in ["AOS", "iOS"]:
            if item not in platforms:
                platforms.append(item)
    return " / ".join(platforms) if platforms else "AOS / iOS / Web"


def build_test_info_rows(title="", summary="", source_content=""):
    context = "\n".join([title or "", summary or "", source_content or ""])
    test_name = draft_summary_title(title or "노션 티켓")
    return [
        ["구분", "내용"],
        ["테스트 명칭", test_name],
        ["테스트 유형", infer_test_type(context)],
        ["대상 환경", "개발/스테이징 및 배포 전후 검증 환경"],
        ["플랫폼", infer_platform(context)],
        ["검증 방식", "요약 기반 기능/정책/예외/회귀 검증"],
        ["검증 대상", title or "노션 티켓 변경 범위"],
    ]


def test_info_blocks(title="", summary="", source_content=""):
    return [
        heading("Test info.", 3),
        {
            "object": "block",
            "type": "callout",
            "callout": {
                "icon": {"type": "emoji", "emoji": "🧪"},
                "rich_text": rt("테스트 정보", True),
                "children": [paragraph("요약 내용을 기반으로 자동 정리한 테스트 범위입니다.")],
            },
        },
        table_block(build_test_info_rows(title, summary, source_content)),
    ]


def summary_panel_blocks(summary, title="", source_content=""):
    return [*summary_blocks(summary), *test_info_blocks(title, summary, source_content)]


def summary_tc_layout_blocks(summary, tc_markdown=None, title="", source_content=""):
    right_children = [heading("테스트 케이스 - 초안", 2)]
    if tc_markdown:
        right_children.append(table_block(markdown_table_to_rows(tc_markdown)))
    else:
        right_children.append(paragraph("TC 생성 후 업로드하면 이 영역에 표로 저장됩니다."))
    return [column_list(summary_panel_blocks(summary, title, source_content), right_children)]


def markdown_summary_children(summary):
    children = []
    for raw in summary.splitlines():
        line = raw.strip()
        if not line or line in {"<aside>", "</aside>"}:
            continue
        normalized = line.replace("*", "").strip()
        if normalized == "작업 내용 요약":
            continue
        if line.startswith("**") and line.endswith("**"):
            children.append(heading(line.strip("*"), 3))
        elif line.startswith("- "):
            children.append(bullet(line[2:]))
        else:
            children.append(paragraph(line.replace("**", "")))
    return children or [paragraph(summary)]


def draft_summary_title(title):
    base = (title or "노션 티켓 요약").strip() or "노션 티켓 요약"
    suffix = "(초안 분석)"
    if base.endswith(suffix):
        return base
    return f"{base} {suffix}"


def create_summary_page(source_url, title, summary, tc_generated=False, source_content="", *, pdf_page_count=None):
    db_id, title_name, _ = ensure_target_database()
    page_title = draft_summary_title(title)
    payload = {
        "parent": {"database_id": db_id},
        "properties": {
            title_name: {"title": rt(page_title)},
            "요약 상태": {"select": {"name": "요약 완료"}},
            "생성 일시": {"date": {"start": datetime.now(timezone.utc).isoformat()}},
            "TC 생성 여부": {"checkbox": bool(tc_generated)},
        },
        "children": summary_tc_layout_blocks(summary, title=title, source_content=source_content),
    }
    if pdf_page_count is not None:
        payload["children"].insert(0, paragraph(f"원본 PDF · {title} · {pdf_page_count}페이지"))
    else:
        payload["properties"]["원본 노션 링크"] = {"url": source_url}
    page = notion_request("POST", "/pages", payload)
    return {"page_id": page["id"], "url": page.get("url", "")}


def block_rich_text(block):
    kind = block.get("type")
    if not kind or kind not in block:
        return ""
    return rich_text_plain(block[kind].get("rich_text"))


def list_direct_children(block_id):
    children = []
    cursor = None
    while True:
        qs = "?page_size=100"
        if cursor:
            qs += f"&start_cursor={urllib.parse.quote(cursor)}"
        data = notion_request("GET", f"/blocks/{block_id}/children{qs}")
        children.extend(data.get("results") or [])
        if not data.get("has_more"):
            break
        cursor = data.get("next_cursor")
    return children


def archive_block(block_id):
    notion_request("PATCH", f"/blocks/{normalize_uuid(block_id)}", {"archived": True})


def archive_generated_report_blocks(page_uuid):
    for block in list_direct_children(page_uuid):
        kind = block.get("type")
        text = block_rich_text(block)
        should_archive = False
        if kind == "column_list":
            should_archive = True
        elif kind == "callout" and text == "작업 내용 요약":
            should_archive = True
        elif kind == "callout" and text == "테스트 정보":
            should_archive = True
        elif kind in {"heading_1", "heading_2", "heading_3"} and text == "Test info.":
            should_archive = True
        elif kind in {"heading_1", "heading_2", "heading_3"} and text.startswith("테스트 케이스"):
            should_archive = True
        elif kind == "table":
            should_archive = True
        if should_archive and block.get("id"):
            archive_block(block["id"])


def upload_tc(page_id, tc_markdown, summary="", title="", source_content=""):
    if not page_id:
        raise UserFacingError("TC를 업로드할 노션 페이지 정보가 없습니다. 먼저 노션 등록을 완료해 주세요.", 400)
    page_uuid = normalize_uuid(page_id)
    rows = markdown_table_to_rows(tc_markdown)
    archive_generated_report_blocks(page_uuid)
    if summary:
        children = summary_tc_layout_blocks(summary, tc_markdown, title=title, source_content=source_content)
    else:
        children = [heading("테스트 케이스 - 초안", 2), table_block(rows)]
    notion_request("PATCH", f"/blocks/{page_uuid}/children", {"children": children})
    try:
        notion_request("PATCH", f"/pages/{page_uuid}", {"properties": {"TC 생성 여부": {"checkbox": True}}})
    except UserFacingError:
        print("[Notion API] TC checkbox update skipped", file=sys.stderr)
    page = notion_request("GET", f"/pages/{page_uuid}")
    return {"page_id": page_uuid, "url": page.get("url", "")}


def analyze_ticket(payload):
    request_id = uuid.uuid4().hex[:12]
    source_url = (payload.get("url") or "").strip()
    log_event(request_id, f"/api/analyze start sourceUrl={source_url}")
    extract_notion_id(source_url)
    raise_if_gemini_limited(request_id, "summary")
    analyze_key = hashlib.sha256(source_url.encode("utf-8")).hexdigest()
    with ACTIVE_ANALYZE_LOCK:
        if analyze_key in ACTIVE_ANALYZE_KEYS:
            log_event(request_id, f"/api/analyze duplicate blocked sourceUrl={source_url}")
            raise UserFacingError("이미 동일한 노션 링크 분석이 진행 중입니다. 잠시 후 다시 확인해 주세요.", 409)
        ACTIVE_ANALYZE_KEYS.add(analyze_key)
    try:
        source = normalize_notion(fetch_ticket(source_url, request_id=request_id), source_url)
        return analyze_source(source, request_id)
    finally:
        with ACTIVE_ANALYZE_LOCK:
            ACTIVE_ANALYZE_KEYS.discard(analyze_key)


def summarize_source_chunk(source, content, request_id, images=None, *, retry_pages=()):
    is_pdf = source.source_type == "pdf"
    prompt = build_summary_prompt(source.source_name, content, pdf=is_pdf, retry_pages=retry_pages)
    if not is_pdf:
        metadata = source.metadata
        summary_limit = env_int("SUMMARY_CONTENT_LIMIT", DEFAULT_SUMMARY_CONTENT_LIMIT)
        log_event(
            request_id,
            (
                f"/api/analyze notion sourcePageId={metadata['page_id']} title={source.source_name} "
                f"content_length={len(content)} sent_content_length={min(len(content), summary_limit)} "
                f"prompt_length={len(prompt)} image_blocks={len(metadata.get('images') or [])} "
                f"sent_images={len(images or [])} comments={metadata.get('comment_count', 0)} "
                f"comment_images={metadata.get('comment_image_count', 0)}"
            ),
        )
    summary = gemini_request(prompt, max_tokens=4096, request_id=request_id, operation="summary", images=images)
    if not is_pdf and ("작업 내용 요약" not in summary or "검증 포인트" not in summary):
        log_event(request_id, "summary parse failed: required headings missing")
        raise UserFacingError("요약 결과 파싱에 실패했습니다. 다시 시도해 주세요.", 502)
    return summary


def analyze_source(source, request_id, progress=None):
    metadata = source.metadata
    if source.source_type == "pdf":
        # Keep split fragments within both the existing prompt limit and the PDF budget.
        limit = min(DEFAULT_SUMMARY_CONTENT_LIMIT, env_int("SUMMARY_CONTENT_LIMIT", DEFAULT_SUMMARY_CONTENT_LIMIT))
        if limit < 1000:
            raise UserFacingError("PDF 분석에는 SUMMARY_CONTENT_LIMIT을 1000 이상으로 설정해 주세요.", 500)
        chunks = list(pdf_chunks(source, limit))
        summaries = []
        for index, (content, pages) in enumerate(chunks, 1):
            first, last = min(pages), max(pages)
            page_label = str(first) if first == last else f"{first}~{last}"
            progress(
                f"QA 요구사항 분석 중 · {page_label}페이지 ({index}/{len(chunks)})",
                30 + int(64 * (index - 1) / len(chunks)),
            )
            partial = summarize_source_chunk(source, content, request_id)
            try:
                items = pdf_summary_items(partial, pages)
            except PdfSummaryFormatError as exc:
                log_event(request_id, f"PDF summary retry chunk={index}/{len(chunks)} reason={exc.reason}")
                progress(
                    f"응답 형식과 근거 페이지 재확인 중 · {page_label}페이지 ({index}/{len(chunks)})",
                    30 + int(64 * (index - 1) / len(chunks)),
                )
                partial = summarize_source_chunk(source, content, request_id, retry_pages=pages)
                try:
                    items = pdf_summary_items(partial, pages)
                except PdfSummaryFormatError as retry_exc:
                    log_event(request_id, f"PDF summary failed chunk={index}/{len(chunks)} reason={retry_exc.reason}")
                    raise PdfAnalysisError(
                        f"PDF {page_label}페이지의 분석 응답에서 유효한 형식과 근거 페이지를 확인하지 못했습니다. 다시 시도해 주세요.",
                        502,
                    ) from retry_exc
            summaries.append(items)
        progress("분석 결과를 병합하는 중입니다.", 96)
        summary = merge_pdf_summaries(summaries)
        # Keep the original PDF text out of completed jobs. TC generation uses the cited summary.
        source_content = ""
    else:
        source_content = source.content
        images = prepare_gemini_images(metadata.get("images") or [], request_id)
        summary = summarize_source_chunk(source, source_content, request_id, images)

    log_event(request_id, f"ticket analysis success source={source.source_type} summary_length={len(summary)}")
    result = {
        "requestId": request_id,
        "sourceUrl": metadata.get("url", ""),
        "sourcePageId": metadata.get("page_id", ""),
        "title": source.source_name,
        "sourceContent": source_content,
        "summary": summary,
    }
    if source.source_type == "pdf":
        result.update(
            sourceType="pdf",
            pageCount=metadata["page_count"],
            unreadablePageCount=metadata["unreadable_page_count"],
        )
    return result


def read_pdf_upload(handler):
    mime = (handler.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
    if mime != "application/pdf":
        raise UserFacingError("PDF 파일만 업로드할 수 있습니다. (application/pdf)", 415)
    try:
        name = urllib.parse.unquote(handler.headers.get("X-PDF-Filename", ""), errors="strict")
    except UnicodeError:
        raise UserFacingError("PDF 파일명이 올바르지 않습니다.", 400) from None
    if not name.lower().endswith(".pdf") or len(name) > 255 or not name.isprintable() or re.search(r"[/\\]", name):
        raise UserFacingError("올바른 .pdf 파일을 선택해 주세요.", 400)
    if handler.headers.get("Transfer-Encoding") or len(handler.headers.get_all("Content-Length", [])) > 1:
        raise UserFacingError("PDF 업로드 요청 형식이 올바르지 않습니다.", 400)
    length_header = handler.headers.get("Content-Length", "")
    if not re.fullmatch(r"[0-9]{1,12}", length_header):
        raise UserFacingError("PDF 파일 크기를 확인할 수 없습니다.", 411)
    length = int(length_header)
    if length == 0:
        raise UserFacingError("빈 PDF 파일입니다.", 400)
    if length > MAX_PDF_BYTES:
        raise UserFacingError("PDF는 최대 20 MB까지 업로드할 수 있습니다.", 413)
    timeout = handler.connection.gettimeout()
    try:
        handler.connection.settimeout(30)
        data = handler.rfile.read(length)
    except TimeoutError:
        raise UserFacingError("PDF 업로드 시간이 초과되었습니다. 다시 시도해 주세요.", 408) from None
    finally:
        handler.connection.settimeout(timeout)
    if len(data) != length:
        raise UserFacingError("PDF 업로드가 완료되지 않았습니다. 다시 시도해 주세요.", 400)
    return name, data


def start_pdf_job(name, data, owner):
    request_id = uuid.uuid4().hex
    raise_if_gemini_limited(request_id, "summary")
    with PDF_JOBS_LOCK:
        if sum(job["status"] == "running" for job in PDF_JOBS.values()) >= PDF_JOB_MAX_ACTIVE:
            raise UserFacingError("다른 PDF를 분석 중입니다. 잠시 후 다시 시도해 주세요.", 429)
        if len(PDF_JOBS) >= 20:
            oldest = next(key for key, job in PDF_JOBS.items() if job["status"] != "running")
            PDF_JOBS.pop(oldest)["expiration"].cancel()
        PDF_JOBS[request_id] = {
            "status": "running", "message": "PDF 업로드 완료", "progress": 5, "owner": owner,
        }
    pdf_file = None
    try:
        pdf_file = tempfile.TemporaryFile()
        pdf_file.write(data)
        pdf_file.seek(0)
        threading.Thread(target=run_pdf_job, args=(request_id, name, pdf_file), daemon=True).start()
    except Exception:
        if pdf_file is not None:
            pdf_file.close()
        expire_pdf_job(request_id)
        raise
    return {"jobId": request_id, "status": "running", "message": "PDF 업로드 완료", "progress": 5}


def expire_pdf_job(job_id):
    with PDF_JOBS_LOCK:
        PDF_JOBS.pop(job_id, None)


def run_pdf_job(job_id, name, pdf_file):
    def progress(message, percent, **details):
        with PDF_JOBS_LOCK:
            PDF_JOBS[job_id].update(message=message, progress=percent, **details)

    def extracted(done, total):
        progress(f"PDF 내용 추출 중 · {done}/{total}페이지", 8 + int(22 * done / total), pageCount=total)

    try:
        progress("PDF 내용을 추출하는 중입니다.", 8)
        with pdf_file:
            pages = read_pdf_pages(pdf_file, extracted)
        source = normalize_pdf(name, pages)
        result = analyze_source(source, job_id, progress)
        outcome = {"status": "completed", "message": "PDF 분석 완료", "progress": 100, "result": result}
    except UserFacingError as exc:
        log_event(job_id, f"PDF analysis failed status={exc.status}")
        outcome = {"status": "failed", "message": exc.message, "errorStatus": exc.status, **exc.extra}
    except PdfAnalysisError as exc:
        log_event(job_id, f"PDF analysis failed status={exc.status}")
        outcome = {"status": "failed", "message": str(exc), "errorStatus": exc.status}
    except Exception:
        traceback.print_exc()
        outcome = {"status": "failed", "message": "PDF 분석 중 오류가 발생했습니다. 다시 시도해 주세요.", "errorStatus": 500}
    expiration = threading.Timer(PDF_JOB_TTL_SECONDS, expire_pdf_job, args=(job_id,))
    expiration.daemon = True
    with PDF_JOBS_LOCK:
        PDF_JOBS[job_id].update(outcome, expiration=expiration)
        expiration.start()


def get_pdf_job(job_id, owner):
    with PDF_JOBS_LOCK:
        job = PDF_JOBS.get(job_id)
        if not job or job["owner"] != owner:
            raise UserFacingError("PDF 분석 작업을 찾을 수 없습니다. 파일을 다시 분석해 주세요.", 404)
        return {key: value for key, value in job.items() if key not in {"owner", "expiration"}}


def create_tc(payload):
    request_id = uuid.uuid4().hex[:12]
    title = (payload.get("title") or "노션 티켓").strip()
    summary = (payload.get("summary") or "").strip()
    source_content = (payload.get("sourceContent") or "").strip()
    if not summary:
        raise UserFacingError("먼저 분석 요약을 생성해 주세요.", 400)
    tc_limit = env_int("TC_SOURCE_LIMIT", DEFAULT_TC_SOURCE_LIMIT)
    prompt = build_tc_prompt(title, summary, source_content)
    log_event(
        request_id,
        f"/api/generate-tc title={title} source_content_length={len(source_content)} sent_source_length={min(len(source_content), tc_limit)} prompt_length={len(prompt)}",
    )
    tc = gemini_request(prompt, max_tokens=8192, request_id=request_id, operation="tc")
    return {"tcMarkdown": clean_markdown_table(tc)}


def register_summary(payload, *, pdf=False):
    source_url = (payload.get("sourceUrl") or payload.get("url") or "").strip()
    title = (payload.get("title") or "").strip()
    summary = (payload.get("summary") or "").strip()
    if pdf:
        page_count = payload.get("pageCount")
        if not title.lower().endswith(".pdf") or type(page_count) is not int or not 1 <= page_count <= MAX_PDF_PAGES:
            raise UserFacingError("PDF 파일명 또는 페이지 수가 올바르지 않습니다. PDF를 다시 분석해 주세요.", 400)
    elif not source_url:
        raise UserFacingError("원본 노션 링크가 없습니다. 먼저 분석 요약을 생성해 주세요.", 400)
    if not summary:
        raise UserFacingError("저장할 요약 결과가 없습니다.", 400)
    if pdf:
        return create_summary_page("", title, summary, pdf_page_count=page_count)
    source_content = (payload.get("sourceContent") or "").strip()
    return create_summary_page(source_url, title or "노션 티켓 요약", summary, False, source_content)


def login(payload):
    configured = os.environ.get("APP_LOGIN_PASSWORD", "")
    password = str(payload.get("password") or "")
    if configured and password != configured:
        raise UserFacingError("비밀번호가 올바르지 않습니다.", 401)
    return {"authenticated": True}


def _embed_int(payload, key, default=0):
    raw = payload.get(key, default)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise UserFacingError(f"{key} 값은 숫자여야 합니다.", 400)


def generate_embed_html(payload, status_callback=None):
    request = GenerateRequest(
        template_type=payload.get("templateType") or payload.get("template_type") or "",
        title=payload.get("title") or "",
        version=payload.get("version") or "",
        filename=payload.get("filename") or "",
        notion_url=payload.get("notionUrl") or payload.get("notion_url") or "",
        raw_text=payload.get("rawText") or payload.get("raw_text") or "",
        defect_db_url=payload.get("defectDbUrl") or payload.get("defect_db_url") or "",
        target_version=payload.get("targetVersion") or payload.get("target_version") or "",
        end_total=_embed_int(payload, "endTotal", 82),
        end_fixed=_embed_int(payload, "endFixed", 60),
        end_future=_embed_int(payload, "endFuture", 2),
        end_invalid=_embed_int(payload, "endInvalid", 20),
        end_note=payload.get("endNote") or "※ 차트 수치는 총합 기준으로 집계했습니다.",
        tc_aos_pass=_embed_int(payload, "tcAosPass", 214),
        tc_aos_fail=_embed_int(payload, "tcAosFail", 23),
        tc_aos_na=_embed_int(payload, "tcAosNa", 123),
        tc_ios_pass=_embed_int(payload, "tcIosPass", 177),
        tc_ios_fail=_embed_int(payload, "tcIosFail", 36),
        tc_ios_na=_embed_int(payload, "tcIosNa", 147),
    )
    try:
        result = generate_report(request, status_callback=status_callback)
    except ValueError as exc:
        raise UserFacingError(str(exc), 400) from exc
    return {
        "html": result.html,
        "templateType": result.template_type,
        "title": result.title,
        "version": result.version,
        "filename": result.filename,
        "message": result.message,
    }


def start_embed_job(payload):
    key = hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()
    now = time.monotonic()
    with EMBED_JOBS_LOCK:
        for job_id, job in list(EMBED_JOBS.items()):
            if job["status"] != "running" and now - job["updatedAt"] > EMBED_JOB_TTL_SECONDS:
                del EMBED_JOBS[job_id]
        active = [job for job in EMBED_JOBS.values() if job["status"] == "running"]
        for job in active:
            if job["key"] == key:
                return {"jobId": job["jobId"], "status": "running"}
        if len(active) >= EMBED_JOB_MAX_ACTIVE:
            raise UserFacingError("다른 리포트를 생성 중입니다. 잠시 후 다시 시도해 주세요.", 429)
        if len(EMBED_JOBS) >= 30:
            oldest = min((job for job in EMBED_JOBS.values() if job["status"] != "running"), key=lambda job: job["updatedAt"])
            del EMBED_JOBS[oldest["jobId"]]
        job_id = uuid.uuid4().hex
        EMBED_JOBS[job_id] = {"jobId": job_id, "key": key, "status": "running", "message": "Notion 데이터를 조회하는 중입니다.", "updatedAt": now}
    threading.Thread(target=run_embed_job, args=(job_id, dict(payload)), daemon=True).start()
    return {"jobId": job_id, "status": "running"}


def run_embed_job(job_id, payload):
    def update_status(message):
        with EMBED_JOBS_LOCK:
            EMBED_JOBS[job_id].update(message=message, updatedAt=time.monotonic())

    try:
        result = generate_embed_html(payload, status_callback=update_status)
        outcome = {"status": "completed", "result": result}
    except UserFacingError as exc:
        outcome = {"status": "failed", "message": exc.message, "errorStatus": exc.status}
    except Exception:
        traceback.print_exc()
        outcome = {"status": "failed", "message": "리포트 생성 중 오류가 발생했습니다. 다시 시도해 주세요.", "errorStatus": 500}
    with EMBED_JOBS_LOCK:
        EMBED_JOBS[job_id].update(outcome, updatedAt=time.monotonic())


def get_embed_job(job_id):
    with EMBED_JOBS_LOCK:
        job = EMBED_JOBS.get(job_id)
        if not job or time.monotonic() - job["updatedAt"] > EMBED_JOB_TTL_SECONDS:
            raise UserFacingError("생성 작업이 만료되었거나 서버가 재시작되었습니다. 다시 생성해 주세요.", 404)
        return {key: value for key, value in job.items() if key not in {"key", "updatedAt"}}


def embed_target_versions(payload):
    defect_url = payload.get("defectDbUrl") or payload.get("defect_db_url") or ""
    versions = list_target_versions(defect_url)
    return {"versions": versions}


def parse_figma_url(figma_url):
    raw = (figma_url or "").strip()
    try:
        parsed = urllib.parse.urlparse(raw)
    except ValueError:
        raise UserFacingError("Figma URL 형식이 올바르지 않습니다.", 400)
    if parsed.scheme not in {"http", "https"} or parsed.netloc not in {"figma.com", "www.figma.com"}:
        raise UserFacingError("Figma URL은 https://www.figma.com/design/... 형식이어야 합니다.", 400)
    parts = [part for part in parsed.path.split("/") if part]
    file_key = ""
    frame_name = ""
    for index, part in enumerate(parts):
        if part in {"file", "design"} and index + 1 < len(parts):
            file_key = parts[index + 1]
            if index + 2 < len(parts):
                frame_name = urllib.parse.unquote(parts[index + 2])
            break
    if not file_key:
        raise UserFacingError("Figma file key를 찾지 못했습니다.", 400)
    params = urllib.parse.parse_qs(parsed.query)
    node_id = (params.get("node-id") or [""])[0].replace("-", ":")
    return {"fileKey": file_key, "nodeId": node_id, "frameName": frame_name}


def figma_api_request(path, query=None):
    token = os.environ.get("FIGMA_ACCESS_TOKEN") or os.environ.get("FIGMA_TOKEN") or ""
    if not token.strip():
        raise UserFacingError("FIGMA_ACCESS_TOKEN 환경변수가 설정되어 있지 않습니다.", 500)
    url = "https://api.figma.com/v1" + path
    if query:
        url += "?" + urllib.parse.urlencode(query)
    request = urllib.request.Request(url, headers={"X-Figma-Token": token.strip()})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        message = "Figma API 호출에 실패했습니다."
        extra = {"code": "FIGMA_API_ERROR", "apiStatus": exc.code}
        if exc.code in {401, 403}:
            message = "Figma 접근 권한이 없습니다. 토큰 권한과 파일 공유 상태를 확인해 주세요."
            extra["code"] = "FIGMA_AUTH_ERROR"
        elif exc.code == 404:
            message = "Figma 파일 또는 노드를 찾지 못했습니다."
            extra["code"] = "FIGMA_NOT_FOUND"
        elif exc.code == 429:
            retry_after = exc.headers.get("Retry-After", "")
            retry_after_seconds = int(retry_after) if retry_after.isdigit() else 60
            message = "Figma API 호출 제한에 도달했습니다. 잠시 후 다시 시도하거나 Figma PNG 업로드로 우회해 주세요."
            extra.update({"code": "FIGMA_RATE_LIMIT", "retryAfterSeconds": retry_after_seconds})
        raise UserFacingError(message, exc.code, extra)
    except urllib.error.URLError as exc:
        raise UserFacingError(f"Figma API 연결에 실패했습니다: {exc.reason}", 502)


def walk_figma_nodes(node):
    yield node
    for child in node.get("children") or []:
        yield from walk_figma_nodes(child)


def figma_parse(payload):
    return parse_figma_url(payload.get("figmaUrl") or payload.get("figma_url") or "")


def figma_frames(payload):
    parsed = parse_figma_url(payload.get("figmaUrl") or payload.get("figma_url") or "") if payload.get("figmaUrl") or payload.get("figma_url") else {}
    file_key = payload.get("fileKey") or payload.get("file_key") or parsed.get("fileKey")
    if not file_key:
        raise UserFacingError("Figma file key가 필요합니다.", 400)
    data = figma_api_request(f"/files/{file_key}")
    frames = []
    for node in walk_figma_nodes(data.get("document") or {}):
        if node.get("type") not in {"FRAME", "COMPONENT", "INSTANCE"}:
            continue
        box = node.get("absoluteBoundingBox") or {}
        if not box:
            continue
        frames.append(
            {
                "id": node.get("id", ""),
                "name": node.get("name", ""),
                "width": round(float(box.get("width") or 0)),
                "height": round(float(box.get("height") or 0)),
            }
        )
    return {"frames": frames}


def figma_render_cache_key(file_key, node_id, scale):
    raw = json.dumps({"fileKey": file_key, "nodeId": node_id, "scale": str(scale)}, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def get_figma_render_cache(cache_key, allow_stale=False):
    ttl = env_int("FIGMA_RENDER_CACHE_TTL_SECONDS", DEFAULT_FIGMA_RENDER_CACHE_TTL_SECONDS)
    now = time.time()
    with FIGMA_RENDER_CACHE_LOCK:
        entry = FIGMA_RENDER_CACHE.get(cache_key)
        if not entry:
            return None
        age = now - entry["storedAt"]
        if not allow_stale and age > ttl:
            return None
        result = dict(entry["result"])
        result["cached"] = True
        result["cacheAgeSeconds"] = round(age)
        result["cacheStale"] = age > ttl
        return result


def set_figma_render_cache(cache_key, result):
    max_items = env_int("FIGMA_RENDER_CACHE_MAX_ITEMS", DEFAULT_FIGMA_RENDER_CACHE_MAX_ITEMS)
    with FIGMA_RENDER_CACHE_LOCK:
        FIGMA_RENDER_CACHE[cache_key] = {"storedAt": time.time(), "result": dict(result)}
        if len(FIGMA_RENDER_CACHE) > max_items:
            oldest_key = min(FIGMA_RENDER_CACHE, key=lambda key: FIGMA_RENDER_CACHE[key]["storedAt"])
            FIGMA_RENDER_CACHE.pop(oldest_key, None)


def figma_render(payload):
    parsed = parse_figma_url(payload.get("figmaUrl") or payload.get("figma_url") or "") if payload.get("figmaUrl") or payload.get("figma_url") else {}
    file_key = payload.get("fileKey") or payload.get("file_key") or parsed.get("fileKey")
    node_id = payload.get("nodeId") or payload.get("node_id") or parsed.get("nodeId")
    if not file_key or not node_id:
        raise UserFacingError("Figma file key와 node-id가 필요합니다.", 400)
    scale = str(payload.get("scale") or "1")
    cache_key = figma_render_cache_key(file_key, node_id, scale)
    cached = get_figma_render_cache(cache_key)
    if cached:
        return cached
    try:
        data = figma_api_request(
            f"/images/{file_key}",
            {"ids": node_id, "format": "png", "scale": scale},
        )
    except UserFacingError as exc:
        if exc.status == 429:
            stale = get_figma_render_cache(cache_key, allow_stale=True)
            if stale:
                stale["warning"] = "Figma API 호출 제한으로 최근 캐시 이미지를 사용했습니다."
                return stale
        raise
    image_url = (data.get("images") or {}).get(node_id)
    if not image_url:
        raise UserFacingError("Figma 이미지 생성에 실패했습니다. node-id를 확인해 주세요.", 502)
    try:
        with urllib.request.urlopen(image_url, timeout=60) as response:
            image_bytes = response.read()
    except urllib.error.URLError as exc:
        raise UserFacingError(f"Figma PNG 다운로드에 실패했습니다: {exc.reason}", 502)
    if len(image_bytes) > env_int("FIGMA_IMAGE_MAX_BYTES", 8 * 1024 * 1024):
        raise UserFacingError("Figma 이미지가 허용 크기를 초과했습니다.", 413)
    data_url = "data:image/png;base64," + base64.b64encode(image_bytes).decode("ascii")
    result = {
        "fileKey": file_key,
        "nodeId": node_id,
        "frameName": parsed.get("frameName", ""),
        "imageDataUrl": data_url,
        "byteLength": len(image_bytes),
        "cached": False,
    }
    set_figma_render_cache(cache_key, result)
    return result


def validate_pixel_page_url(raw_url):
    raw = (raw_url or "").strip()
    try:
        parsed = urllib.parse.urlparse(raw)
    except ValueError:
        raise UserFacingError("실제 웹 URL 형식이 올바르지 않습니다.", 400)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise UserFacingError("실제 웹 URL은 http 또는 https 전체 주소여야 합니다.", 400)
    host = (parsed.hostname or "").lower()
    allowed_hosts = env_csv("PIXELAUDIT_ALLOWED_HOSTS")
    if allowed_hosts and host not in {item.lower() for item in allowed_hosts}:
        raise UserFacingError(f"{host} 도메인은 PixelAudit 허용 목록에 없습니다.", 403)
    if host in {"localhost", "0.0.0.0"} or host.endswith(".localhost"):
        raise UserFacingError("localhost URL은 PixelAudit 프록시에서 차단됩니다.", 403)
    try:
        address_infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise UserFacingError("실제 웹 URL의 호스트를 해석하지 못했습니다.", 400)
    for info in address_infos:
        address = info[4][0]
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            raise UserFacingError("실제 웹 URL의 IP 주소를 확인하지 못했습니다.", 400)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved:
            raise UserFacingError("내부망/로컬 IP로 해석되는 URL은 PixelAudit 프록시에서 차단됩니다.", 403)
    return parsed


def pixelaudit_mobile_headers():
    return {
        "User-Agent": PIXELAUDIT_MOBILE_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
        "Sec-CH-UA-Mobile": "?1",
        "Sec-CH-UA-Platform": '"Android"',
    }


def pixelaudit_mobile_bootstrap(final_url):
    parsed = urllib.parse.urlparse(final_url)
    route_path = parsed.path or "/"
    if parsed.query:
        route_path += "?" + parsed.query
    if parsed.fragment:
        route_path += "#" + parsed.fragment
    ua_json = json.dumps(PIXELAUDIT_MOBILE_UA)
    route_json = json.dumps(route_path)
    return (
        "<script>"
        "window.__PIXELAUDIT_MOBILE__=true;"
        f"try{{history.replaceState(null,'',{route_json});}}catch(e){{}}"
        f"try{{Object.defineProperty(navigator,'userAgent',{{get:function(){{return {ua_json};}},configurable:true}});}}catch(e){{}}"
        "try{Object.defineProperty(navigator,'platform',{get:function(){return 'Linux armv8l';},configurable:true});}catch(e){}"
        "try{Object.defineProperty(navigator,'maxTouchPoints',{get:function(){return 5;},configurable:true});}catch(e){}"
        "try{Object.defineProperty(navigator,'userAgentData',{get:function(){return {mobile:true,platform:'Android',brands:[{brand:'Chromium',version:'125'}]};},configurable:true});}catch(e){}"
        "</script>"
    )


def pixel_page_check(payload):
    raw_url = payload.get("url") or payload.get("pageUrl") or payload.get("page_url") or ""
    parsed = validate_pixel_page_url(raw_url)
    request = urllib.request.Request(
        urllib.parse.urlunparse(parsed),
        method="HEAD",
        headers=pixelaudit_mobile_headers(),
    )
    headers = {}
    status = 0
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            status = response.status
            headers = {key.lower(): value for key, value in response.headers.items()}
    except urllib.error.HTTPError as exc:
        status = exc.code
        headers = {key.lower(): value for key, value in exc.headers.items()}
    except urllib.error.URLError:
        request = urllib.request.Request(urllib.parse.urlunparse(parsed), headers=pixelaudit_mobile_headers())
        with urllib.request.urlopen(request, timeout=15) as response:
            status = response.status
            headers = {key.lower(): value for key, value in response.headers.items()}
    x_frame_options = headers.get("x-frame-options", "")
    csp = headers.get("content-security-policy", "")
    blocked = bool(x_frame_options) or "frame-ancestors" in csp.lower()
    return {
        "status": status,
        "embeddable": not blocked,
        "xFrameOptions": x_frame_options,
        "contentSecurityPolicy": csp,
        "proxyUrl": "/api/pixel/proxy?url=" + urllib.parse.quote(urllib.parse.urlunparse(parsed), safe=""),
        "reason": "iframe 차단 헤더가 감지되었습니다." if blocked else "",
    }


def fetch_pixel_proxy(raw_url):
    parsed = validate_pixel_page_url(raw_url)
    request = urllib.request.Request(urllib.parse.urlunparse(parsed), headers=pixelaudit_mobile_headers())
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            content_type = response.headers.get("Content-Type", "text/html; charset=utf-8")
            limit = env_int("PIXEL_PROXY_MAX_BYTES", DEFAULT_PIXEL_PROXY_MAX_BYTES)
            body = response.read(limit + 1)
            final_url = response.geturl()
    except urllib.error.HTTPError as exc:
        raise UserFacingError(f"실제 웹 URL 요청에 실패했습니다. HTTP {exc.code}", exc.code)
    except urllib.error.URLError as exc:
        raise UserFacingError(f"실제 웹 URL 연결에 실패했습니다: {exc.reason}", 502)
    if len(body) > env_int("PIXEL_PROXY_MAX_BYTES", DEFAULT_PIXEL_PROXY_MAX_BYTES):
        raise UserFacingError("프록시 응답 크기가 허용 범위를 초과했습니다.", 413)
    if "text/html" in content_type.lower():
        text = body.decode("utf-8", errors="replace")
        safe_url_chars = ":/?#[]@!$&'()*+,;=%"
        quoted_final_url = urllib.parse.quote(final_url, safe=safe_url_chars)
        base_tag = f'<base href="{quoted_final_url}">'
        head_injection = base_tag + pixelaudit_mobile_bootstrap(final_url)
        if re.search(r"<head[^>]*>", text, flags=re.IGNORECASE):
            text = re.sub(
                r"(<head[^>]*>)",
                lambda match: match.group(1) + head_injection,
                text,
                count=1,
                flags=re.IGNORECASE,
            )
        else:
            text = head_injection + text
        body = text.encode("utf-8")
        content_type = "text/html; charset=utf-8"
    return body, content_type


def landing_redirect_enabled(handler, parsed):
    params = urllib.parse.parse_qs(parsed.query)
    if params.get("app") == ["1"]:
        return False
    if os.environ.get("ENABLE_PUBLIC_LANDING_REDIRECT", "true").strip().lower() in {"0", "false", "no", "off"}:
        return False
    host = (handler.headers.get("Host") or "").lower()
    if host.startswith("127.0.0.1") or host.startswith("localhost"):
        return False
    return True


def is_local_request(handler):
    host = (handler.headers.get("Host") or "").split(":", 1)[0].strip().lower()
    return host in {"127.0.0.1", "localhost", "::1"}


SEARCH_SERVICE = None
SEARCH_SERVICE_LOCK = threading.Lock()
SEARCH_SESSIONS = {}
SEARCH_SESSIONS_LOCK = threading.Lock()


def get_defect_search():
    global SEARCH_SERVICE
    with SEARCH_SERVICE_LOCK:
        if SEARCH_SERVICE is None:
            from search.search_service import SearchService
            SEARCH_SERVICE = SearchService()
        return SEARCH_SERVICE


def search_session_cookie(path="/api/defects"):
    session = secrets.token_urlsafe(32)
    with SEARCH_SESSIONS_LOCK:
        now = time.time()
        for key in list(SEARCH_SESSIONS):
            if SEARCH_SESSIONS[key] < now:
                del SEARCH_SESSIONS[key]
        SEARCH_SESSIONS[session] = now + 43200
    secure = "; Secure" if os.environ.get("RENDER") else ""
    return f"qa_search_session={session}; Path={path}; HttpOnly; SameSite=Strict; Max-Age=43200{secure}"


def get_search_session(handler):
    cookie = SimpleCookie()
    try:
        cookie.load(handler.headers.get("Cookie", ""))
        value = cookie.get("qa_search_session")
        with SEARCH_SESSIONS_LOCK:
            valid = value and SEARCH_SESSIONS.get(value.value, 0) > time.time()
    except Exception:
        valid = False
    return value.value if valid else None


def require_search_session(handler):
    if os.environ.get("APP_LOGIN_PASSWORD") and not get_search_session(handler):
        raise UserFacingError("로그인 후 결함 검색을 사용해 주세요.", 401)


def pdf_session(handler):
    owner = get_search_session(handler)
    if os.environ.get("APP_LOGIN_PASSWORD") and not owner:
        raise UserFacingError("로그인 후 PDF 분석을 사용해 주세요.", 401)
    return owner


class AppHandler(BaseHTTPRequestHandler):
    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path in {"/", "/api/health", "/favicon.ico"}:
            status = 204 if path == "/favicon.ico" else 200
            self.send_response(status)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path == "/logding" or path == "/logding/":
            self.send_file_headers(LOADING_DIR / "index.html", "text/html; charset=utf-8", "public, max-age=300")
            return
        if path.startswith("/logding/"):
            loading_path = (LOADING_DIR / path.removeprefix("/logding/")).resolve()
            if LOADING_DIR in loading_path.parents and loading_path.exists() and loading_path.is_file():
                self.send_file_headers(loading_path, self.content_type_for(loading_path), "public, max-age=300")
                return
        static_path = (STATIC_DIR / path.lstrip("/")).resolve()
        if STATIC_DIR in static_path.parents and static_path.exists() and static_path.is_file():
            self.send_file_headers(static_path, self.content_type_for(static_path), "public, max-age=60")
            return
        self.send_response(404)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path in {"/api/defects/search", "/api/defects/status"}:
            try:
                require_search_session(self)
                service = get_defect_search()
                if path.endswith("/status"):
                    result = service.status()
                else:
                    params = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
                    value = lambda key, default="": params.get(key, [default])[0]
                    result = service.search(value("q"),
                        {k: value(k) for k in ("platform", "severity", "status", "target_version", "date_from", "date_to")},
                        offset=int(value("offset", "0")), limit=int(value("limit", "20")), debug=value("debug") == "1")
                json_response(self, 200, {"ok": True, **result})
            except UserFacingError as exc:
                json_response(self, exc.status, {"ok": False, "message": exc.message})
            except ValueError as exc:
                json_response(self, 400, {"ok": False, "message": str(exc) if not str(exc).startswith("invalid literal") else "결과 범위가 올바르지 않습니다."})
            except Exception:
                json_response(self, 500, {"ok": False, "message": "검색 처리 중 오류가 발생했습니다."})
            return
        if path.startswith(f"{PDF_ANALYSIS_PATH}/"):
            try:
                result = get_pdf_job(path.removeprefix(f"{PDF_ANALYSIS_PATH}/"), pdf_session(self))
                json_response(self, 200, {"ok": True, **result})
            except UserFacingError as exc:
                json_response(self, exc.status, {"ok": False, "message": exc.message})
            return
        if path.startswith("/api/embed-jobs/"):
            try:
                result = get_embed_job(path.removeprefix("/api/embed-jobs/"))
                json_response(self, 200, {"ok": True, **result})
            except UserFacingError as exc:
                json_response(self, exc.status, {"ok": False, "message": exc.message})
            return
        if path == "/api/health":
            json_response(self, 200, {"ok": True, "status": "running", "ready": True})
            return
        if path == "/api/gemini-status":
            state = gemini_limit_state()
            json_response(
                self,
                200,
                {
                    "ok": True,
                    "available": state["available"],
                    "retryAfterSeconds": state["retryAfterSeconds"],
                    "reason": state["reason"],
                },
            )
            return
        if path == "/api/localization-config":
            configured_url = os.environ.get("LOCALIZATION_VALIDATOR_URL", "").strip()
            validator_url = configured_url or (LOCALIZATION_VALIDATOR_URL_DEFAULT if is_local_request(self) else "")
            if not validator_url:
                json_response(
                    self,
                    200,
                    {
                        "ok": False,
                        "message": "배포 환경에서 다국어 검증 앱 URL이 설정되지 않았습니다. Render 환경변수 LOCALIZATION_VALIDATOR_URL에 외부 접속 가능한 검증 앱 URL을 설정해 주세요.",
                        "repoUrl": LOCALIZATION_VALIDATOR_REPO_URL,
                        "requiresConfiguration": True,
                    },
                )
                return
            json_response(
                self,
                200,
                {
                    "ok": True,
                    "url": validator_url,
                    "repoUrl": LOCALIZATION_VALIDATOR_REPO_URL,
                    "localDefault": not configured_url,
                },
            )
            return
        if path == "/api/pixel/proxy":
            self.serve_pixel_proxy(parsed)
            return
        if path == "/favicon.ico":
            self.send_response(204)
            self.send_header("Cache-Control", "public, max-age=86400")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path == "/":
            if landing_redirect_enabled(self, parsed):
                self.redirect_to_public_landing()
                return
            self.serve_file(
                STATIC_DIR / "index.html",
                "text/html; charset=utf-8",
                cache_control="no-store",
            )
            return
        if path == "/logding" or path == "/logding/":
            self.serve_file(
                LOADING_DIR / "index.html",
                "text/html; charset=utf-8",
                cache_control="public, max-age=300",
            )
            return
        if path.startswith("/logding/"):
            loading_path = (LOADING_DIR / path.removeprefix("/logding/")).resolve()
            if LOADING_DIR in loading_path.parents and loading_path.exists() and loading_path.is_file():
                self.serve_file(
                    loading_path,
                    self.content_type_for(loading_path),
                    cache_control="public, max-age=300",
                )
                return
        static_path = (STATIC_DIR / path.lstrip("/")).resolve()
        if STATIC_DIR in static_path.parents and static_path.exists() and static_path.is_file():
            self.serve_file(
                static_path,
                self.content_type_for(static_path),
                cache_control="public, max-age=60",
            )
            return
        json_response(self, 404, {"ok": False, "message": "요청한 페이지를 찾을 수 없습니다."})

    def redirect_to_public_landing(self):
        landing_url = os.environ.get("PUBLIC_LANDING_URL", PUBLIC_LANDING_URL_DEFAULT).strip() or PUBLIC_LANDING_URL_DEFAULT
        self.send_response(302)
        self.send_header("Location", landing_url)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        try:
            if self.path == PDF_ANALYSIS_PATH:
                owner = pdf_session(self)
                if not PDF_UPLOAD_SLOTS.acquire(blocking=False):
                    raise UserFacingError("다른 PDF를 업로드 중입니다. 잠시 후 다시 시도해 주세요.", 429)
                try:
                    name, data = read_pdf_upload(self)
                    result = start_pdf_job(name, data, owner)
                finally:
                    PDF_UPLOAD_SLOTS.release()
                json_response(self, 202, {"ok": True, **result})
                return
            payload = read_json_body(self)
            response_headers = []
            if self.path == "/api/analyze":
                result = analyze_ticket(payload)
            elif self.path == "/api/login":
                result = login(payload)
                response_headers = [
                    ("Set-Cookie", search_session_cookie()),
                    ("Set-Cookie", search_session_cookie(PDF_ANALYSIS_PATH)),
                ]
            elif self.path == "/api/defects/refresh":
                require_search_session(self)
                service = get_defect_search()
                result = {"started": service.start_refresh(), "index": service.status()}
            elif self.path == f"{PDF_ANALYSIS_PATH}/register":
                pdf_session(self)
                result = register_summary(payload, pdf=True)
            elif self.path == "/api/register-summary":
                result = register_summary(payload)
            elif self.path == "/api/generate-tc":
                result = create_tc(payload)
            elif self.path == "/api/upload-tc":
                page_id = payload.get("pageId") or payload.get("notionPageId")
                result = upload_tc(
                    page_id,
                    payload.get("tcMarkdown") or "",
                    payload.get("summary") or "",
                    payload.get("title") or "",
                    payload.get("sourceContent") or "",
                )
            elif self.path == "/api/embed-html":
                result = generate_embed_html(payload)
            elif self.path == "/api/embed-jobs":
                result = start_embed_job(payload)
            elif self.path == "/api/embed-target-versions":
                result = embed_target_versions(payload)
            elif self.path == "/api/pixel/figma-parse":
                result = figma_parse(payload)
            elif self.path == "/api/pixel/figma-frames":
                result = figma_frames(payload)
            elif self.path == "/api/pixel/figma-render":
                result = figma_render(payload)
            elif self.path == "/api/pixel/page-check":
                result = pixel_page_check(payload)
            else:
                raise UserFacingError("지원하지 않는 요청입니다.", 404)
            json_response(self, 200, {"ok": True, **result}, response_headers)
        except UserFacingError as exc:
            json_response(self, exc.status, {"ok": False, "message": exc.message, **exc.extra})
        except Exception:
            traceback.print_exc()
            json_response(self, 500, {"ok": False, "message": "처리 중 오류가 발생했습니다. 서버 로그를 확인해 주세요."})

    def serve_pixel_proxy(self, parsed):
        try:
            params = urllib.parse.parse_qs(parsed.query)
            raw_url = (params.get("url") or [""])[0]
            body, content_type = fetch_pixel_proxy(raw_url)
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except UserFacingError as exc:
            body = f"<html><body><p>{exc.message}</p></body></html>".encode("utf-8")
            self.send_response(exc.status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    def serve_file(self, path, content_type, cache_control="no-store"):
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", cache_control)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_file_headers(self, path, content_type, cache_control="no-store"):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", cache_control)
        self.send_header("Content-Length", str(path.stat().st_size))
        self.end_headers()

    def content_type_for(self, path):
        if path.suffix == ".css":
            return "text/css; charset=utf-8"
        if path.suffix == ".js":
            return "application/javascript; charset=utf-8"
        if path.suffix == ".html":
            return "text/html; charset=utf-8"
        if path.suffix == ".svg":
            return "image/svg+xml"
        return "text/plain; charset=utf-8"

    def log_message(self, fmt, *args):
        if self.path.startswith("/api/defects/search"):
            print(f"[Web] {self.address_string()} {self.command} /api/defects/search", file=sys.stderr)
            return
        print(f"[Web] {self.address_string()} {fmt % args}", file=sys.stderr)


def main():
    port = int(os.environ.get("PORT", "8000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), AppHandler)
    print(f"Automated Report Generation running at http://127.0.0.1:{port}")
    server.serve_forever()


if __name__ == "__main__":
    main()
