"""Bounded, read-only GitHub issue eligibility verifier.

Standalone module (stdlib + requests only; does not import finder).
All external GitHub content (issue bodies, comments, PRs, policy files) is
treated strictly as untrusted data to match against, never as instructions.
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import re
import time
from typing import Any, Callable
from urllib.parse import urlsplit

import requests


API_BASE = "https://api.github.com"
DEFAULT_TIMEOUT = (5, 20)
DEFAULT_MAX_REQUESTS = 300
SEARCH_MIN_INTERVAL_SECONDS = 2.5
MAX_SINGLE_SLEEP_SECONDS = 120.0
MAX_TOTAL_SLEEP_SECONDS = 300.0
MAX_TRANSIENT_RETRIES = 2
MAX_RATE_LIMIT_RETRIES = 2
TIMELINE_MAX_PAGES = 3
MAX_POLICY_BYTES = 100 * 1024
ACTIVE_CLAIM_DAYS = 30

ALL_CHECKS = ("issue", "timeline", "pr_search", "policy")

BLOCKING_REASONS = frozenset({
    "closed",
    "locked",
    "assigned",
    "not_an_issue",
    "competing_pr",
    "active_claim",
    "policy_conflict",
})

POLICY_SCOPE_LIMITATION = (
    "Only CONTRIBUTING and README were inspected; linked or external policies "
    "require a human check."
)
CLAIM_FIRST_LIMITATION = "This project asks you to claim the issue before starting."

_REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
_LINK_ENTRY_RE = re.compile(r"<([^>]+)>\s*;\s*([^,]+)")
_REL_NEXT_RE = re.compile(r'\brel\s*=\s*"?next"?(?:\s*;|\s*$)', re.IGNORECASE)

# ─── Typed client errors ─────────────────────────────────────────────────────


class GitHubClientError(Exception):
    """Base error for all GitHubClient failures (never carries headers/tokens)."""

    def __init__(self, message: str, *, partial_items: tuple[dict[str, Any], ...] = ()) -> None:
        super().__init__(message)
        self.partial_items = partial_items


class InvalidURLError(GitHubClientError):
    """Raised when a URL is not a valid https://api.github.com/ URL."""


class BudgetExhaustedError(GitHubClientError):
    """Raised when max_requests has been reached."""


class ClientStoppedError(GitHubClientError):
    """Raised after the client stops due to excessive rate-limit wait."""


class RateLimitError(GitHubClientError):
    """Raised when rate-limited and retries are exhausted or wait exceeds cap."""


class RedirectError(GitHubClientError):
    """Raised when a 3xx redirect response is received."""


class HTTPStatusError(GitHubClientError):
    """Raised for non-2xx HTTP status codes."""

    def __init__(
        self,
        status_code: int,
        message: str,
        *,
        partial_items: tuple[dict[str, Any], ...] = (),
    ) -> None:
        super().__init__(message, partial_items=partial_items)
        self.status_code = status_code


class NotFoundError(HTTPStatusError):
    """Raised specifically for HTTP 404 responses."""


class NetworkError(GitHubClientError):
    """Raised for connection errors, timeouts, or other request failures."""


class InvalidResponseError(GitHubClientError):
    """Raised when response JSON is invalid or has an unexpected shape."""


# ─── Helpers ─────────────────────────────────────────────────────────────────


def _is_github_api_url(url: str) -> bool:
    if not isinstance(url, str) or not url.startswith("https://api.github.com/"):
        return False
    if any(ch.isspace() for ch in url):
        return False
    parsed = urlsplit(url)
    return (
        parsed.scheme == "https"
        and parsed.hostname == "api.github.com"
        and parsed.port is None
        and parsed.username is None
        and parsed.password is None
        and parsed.path.startswith("/")
    )


def is_github_web_url(url: Any) -> bool:
    if not isinstance(url, str) or not url.startswith("https://github.com/"):
        return False
    if any(ch.isspace() for ch in url):
        return False
    parsed = urlsplit(url)
    return (
        parsed.scheme == "https"
        and parsed.hostname == "github.com"
        and parsed.port is None
        and parsed.username is None
        and parsed.password is None
        and parsed.path.startswith("/")
        and len(parsed.path) > 1
    )


def _get_header(headers: Any, name: str) -> str | None:
    if not headers or not hasattr(headers, "items"):
        return None
    target = name.lower()
    for key, value in headers.items():
        if isinstance(key, str) and key.lower() == target:
            return None if value is None else str(value)
    return None


def _parse_next_link(link_header: str | None) -> str | None:
    if not link_header or not isinstance(link_header, str):
        return None
    for url, params in _LINK_ENTRY_RE.findall(link_header):
        if _REL_NEXT_RE.search(params):
            return url.strip()
    return None


def _to_utc_datetime(value: datetime | int | float) -> datetime:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    raise TypeError(f"now() must return datetime or float timestamp, got {type(value).__name__}")


def _parse_http_date_timestamp(raw: str | None) -> float | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        dt = parsedate_to_datetime(raw.strip())
    except (TypeError, ValueError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _parse_iso_utc(ts: Any) -> datetime | None:
    if not isinstance(ts, str) or not ts.strip():
        return None
    try:
        dt = datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _dedupe(items: list[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return tuple(result)


# ─── GitHubClient ────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class PaginatedResult:
    items: tuple[dict[str, Any], ...]
    complete: bool
    pages_fetched: int


def _rate_limit_resource(url: str) -> str:
    if urlsplit(url).path.startswith("/search/"):
        return "search"
    return "core"


class SearchPacer:
    """Spaces consecutive /search/ requests across one or more GitHubClients."""

    def __init__(
        self,
        min_interval: float = SEARCH_MIN_INTERVAL_SECONDS,
        monotonic: Callable[[], float] | None = None,
    ) -> None:
        self.min_interval: float = float(min_interval)
        self._monotonic: Callable[[], float] = monotonic or time.monotonic
        self._last_start: float | None = None
        self.resource_reset_mono: dict[str, float] = {}

    def wait_before_search(self, sleep: Callable[[float], Any]) -> float:
        now = float(self._monotonic())
        waited = 0.0
        if self._last_start is not None:
            elapsed = now - self._last_start
            if elapsed < self.min_interval:
                waited = self.min_interval - elapsed
                sleep(waited)
                now = float(self._monotonic())
        self._last_start = now
        return waited


class GitHubClient:
    """Serial, budgeted, rate-limit-aware read-only GitHub API client."""

    def __init__(
        self,
        headers: dict[str, str] | None = None,
        max_requests: int = DEFAULT_MAX_REQUESTS,
        http_get: Callable[..., Any] | None = None,
        sleep: Callable[[float], Any] | None = None,
        now: Callable[[], datetime | float] | None = None,
        monotonic: Callable[[], float] | None = None,
        search_pacer: SearchPacer | None = None,
    ) -> None:
        if max_requests < 0:
            raise ValueError("max_requests must be non-negative")
        self._headers: dict[str, str] = dict(headers) if headers else {}
        self.max_requests: int = max_requests
        self._http_get: Callable[..., Any] = http_get or requests.get
        self._sleep: Callable[[float], Any] = sleep or time.sleep
        self._now: Callable[[], datetime | float] = now or (lambda: datetime.now(timezone.utc))
        self._search_pacer: SearchPacer = (
            search_pacer
            if search_pacer is not None
            else SearchPacer(monotonic=monotonic)
        )
        self._monotonic: Callable[[], float] = (
            monotonic if monotonic is not None else self._search_pacer._monotonic
        )

        self.requests_made: int = 0
        self.total_sleep_seconds: float = 0.0
        self.stopped: bool = False
        self.stop_reason: str | None = None
        self._resource_reset_mono: dict[str, float] = {}

    def __repr__(self) -> str:
        return (
            f"GitHubClient(requests_made={self.requests_made}, "
            f"max_requests={self.max_requests}, stopped={self.stopped})"
        )

    def now_utc(self) -> datetime:
        return _to_utc_datetime(self._now())

    def _now_timestamp(self) -> float:
        return self.now_utc().timestamp()

    def _is_rate_limited(self, resp: Any) -> bool:
        status = getattr(resp, "status_code", None)
        if status == 429:
            return True
        if status != 403:
            return False
        headers = getattr(resp, "headers", None)
        if _get_header(headers, "Retry-After") is not None:
            return True
        remaining = _get_header(headers, "x-ratelimit-remaining")
        if remaining is not None and remaining.strip() == "0":
            return True
        message = ""
        try:
            payload = resp.json()
            if isinstance(payload, dict) and isinstance(payload.get("message"), str):
                message = payload["message"]
        except Exception:
            pass
        if not message:
            text = getattr(resp, "text", "")
            if isinstance(text, str):
                message = text
        return "rate limit" in message.lower()

    def _compute_rate_limit_wait(
        self,
        resp: Any,
        fallback_retries: int,
    ) -> tuple[float, bool]:
        """Return (wait_seconds, used_fallback) for a refused rate-limited response."""
        headers = getattr(resp, "headers", None)
        date_ts = _parse_http_date_timestamp(_get_header(headers, "Date"))
        ref_ts = date_ts if date_ts is not None else self._now_timestamp()

        retry_after = _get_header(headers, "Retry-After")
        if retry_after is not None:
            raw = retry_after.strip()
            try:
                return max(0.0, float(raw)), False
            except ValueError:
                retry_ts = _parse_http_date_timestamp(raw)
                if retry_ts is not None:
                    wait = (retry_ts - ref_ts) + 1.0
                    if wait < 1.0:
                        return float(60 * (2 ** fallback_retries)), True
                    return wait, False

        remaining = _get_header(headers, "x-ratelimit-remaining")
        reset_hdr = _get_header(headers, "x-ratelimit-reset")
        if remaining is not None and remaining.strip() == "0" and reset_hdr is not None:
            try:
                reset_ts = float(reset_hdr.strip())
            except ValueError:
                pass
            else:
                wait = (reset_ts - ref_ts) + 1.0
                if wait < 1.0:
                    return float(60 * (2 ** fallback_retries)), True
                return wait, False

        return float(60 * (2 ** fallback_retries)), True

    def _record_resource_reset(self, resp_headers: Any, default_resource: str) -> None:
        remaining = _get_header(resp_headers, "x-ratelimit-remaining")
        if remaining is None or remaining.strip() != "0":
            return
        reset_hdr = _get_header(resp_headers, "x-ratelimit-reset")
        if reset_hdr is None:
            return
        try:
            reset_ts = float(reset_hdr.strip())
        except ValueError:
            return
        date_ts = _parse_http_date_timestamp(_get_header(resp_headers, "Date"))
        ref_ts = date_ts if date_ts is not None else self._now_timestamp()
        wait = (reset_ts - ref_ts) + 1.0
        if wait <= 0:
            return
        deadline_mono = float(self._monotonic()) + wait

        res_hdr = _get_header(resp_headers, "x-ratelimit-resource")
        resource = res_hdr.strip().lower() if res_hdr and res_hdr.strip() else default_resource
        prev = self._resource_reset_mono.get(resource, 0.0)
        if deadline_mono > prev:
            self._resource_reset_mono[resource] = deadline_mono
        if resource == "search":
            pacer_prev = self._search_pacer.resource_reset_mono.get(resource, 0.0)
            if deadline_mono > pacer_prev:
                self._search_pacer.resource_reset_mono[resource] = deadline_mono

    def _wait_for_resource_reset(self, resource: str) -> None:
        deadline_mono = self._resource_reset_mono.get(resource)
        if resource == "search":
            pacer_deadline = self._search_pacer.resource_reset_mono.get(resource)
            if pacer_deadline is not None and (
                deadline_mono is None or pacer_deadline > deadline_mono
            ):
                deadline_mono = pacer_deadline
        if deadline_mono is None:
            return

        wait = deadline_mono - float(self._monotonic())
        if wait <= 0:
            self._resource_reset_mono.pop(resource, None)
            if resource == "search":
                self._search_pacer.resource_reset_mono.pop(resource, None)
            return

        if (
            wait > MAX_SINGLE_SLEEP_SECONDS
            or self.total_sleep_seconds + wait > MAX_TOTAL_SLEEP_SECONDS
        ):
            self.stopped = True
            self.stop_reason = f"rate-limit reset wait ({wait:.1f}s) for {resource} exceeds cap"
            raise RateLimitError(self.stop_reason)

        self._sleep(wait)
        self.total_sleep_seconds += wait
        self._resource_reset_mono.pop(resource, None)
        if resource == "search":
            self._search_pacer.resource_reset_mono.pop(resource, None)

    def _request_json_with_headers(
        self,
        url: str,
        params: dict[str, Any] | None = None,
    ) -> tuple[Any, Any]:
        if not _is_github_api_url(url):
            raise InvalidURLError("refused non-GitHub API URL")

        resource = _rate_limit_resource(url)
        transient_retries = 0
        rate_limit_retries = 0
        fallback_retries = 0

        while True:
            if self.stopped:
                raise ClientStoppedError(self.stop_reason or "client stopped")
            if self.requests_made >= self.max_requests:
                raise BudgetExhaustedError(
                    f"request budget exhausted ({self.max_requests})"
                )

            self._wait_for_resource_reset(resource)
            if resource == "search":
                self._search_pacer.wait_before_search(self._sleep)

            self.requests_made += 1
            try:
                resp = self._http_get(
                    url,
                    headers=dict(self._headers),
                    params=params,
                    timeout=DEFAULT_TIMEOUT,
                    allow_redirects=False,
                )
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
                if transient_retries < MAX_TRANSIENT_RETRIES:
                    wait = float(2 * (2 ** transient_retries))
                    if self.requests_made >= self.max_requests:
                        raise BudgetExhaustedError(
                            f"request budget exhausted ({self.max_requests})"
                        ) from exc
                    if self.total_sleep_seconds + wait > MAX_TOTAL_SLEEP_SECONDS:
                        self.stopped = True
                        self.stop_reason = "total wait limit exceeded"
                        raise ClientStoppedError(self.stop_reason) from exc
                    self._sleep(wait)
                    self.total_sleep_seconds += wait
                    transient_retries += 1
                    continue
                raise NetworkError(
                    f"transient network failure after retries ({type(exc).__name__})"
                ) from exc
            except requests.exceptions.RequestException as exc:
                raise NetworkError(
                    f"network request failed ({type(exc).__name__})"
                ) from exc

            status = getattr(resp, "status_code", None)
            if not isinstance(status, int):
                raise InvalidResponseError("missing HTTP status code")

            if 300 <= status < 400:
                raise RedirectError(f"unexpected redirect status {status}")

            if status in (500, 502, 503, 504):
                if transient_retries < MAX_TRANSIENT_RETRIES:
                    wait = float(2 * (2 ** transient_retries))
                    if self.requests_made >= self.max_requests:
                        raise BudgetExhaustedError(
                            f"request budget exhausted ({self.max_requests})"
                        )
                    if self.total_sleep_seconds + wait > MAX_TOTAL_SLEEP_SECONDS:
                        self.stopped = True
                        self.stop_reason = "total wait limit exceeded"
                        raise ClientStoppedError(self.stop_reason)
                    self._sleep(wait)
                    self.total_sleep_seconds += wait
                    transient_retries += 1
                    continue
                raise HTTPStatusError(status, f"server error {status} after retries")

            if self._is_rate_limited(resp):
                if rate_limit_retries >= MAX_RATE_LIMIT_RETRIES:
                    self.stopped = True
                    self.stop_reason = f"rate-limit retries exhausted (status {status})"
                    raise RateLimitError(self.stop_reason)
                wait, used_fallback = self._compute_rate_limit_wait(
                    resp, fallback_retries
                )
                if (
                    wait > MAX_SINGLE_SLEEP_SECONDS
                    or self.total_sleep_seconds + wait > MAX_TOTAL_SLEEP_SECONDS
                ):
                    self.stopped = True
                    self.stop_reason = f"rate-limit wait ({wait:.1f}s) exceeds cap"
                    raise RateLimitError(self.stop_reason)
                if self.requests_made >= self.max_requests:
                    raise BudgetExhaustedError(
                        f"request budget exhausted ({self.max_requests})"
                    )
                self._sleep(wait)
                self.total_sleep_seconds += wait
                rate_limit_retries += 1
                if used_fallback:
                    fallback_retries += 1
                continue

            if status == 404:
                raise NotFoundError(404, "resource not found")

            if 400 <= status < 500:
                raise HTTPStatusError(status, f"client error {status}")

            if status < 200 or status >= 300:
                raise HTTPStatusError(status, f"unexpected status {status}")

            try:
                data = resp.json()
            except ValueError as exc:
                raise InvalidResponseError("invalid JSON response") from exc

            resp_headers = getattr(resp, "headers", None)
            self._record_resource_reset(resp_headers, resource)
            return data, resp_headers

    def get_json(
        self,
        url: str,
        params: dict[str, Any] | None = None,
    ) -> Any:
        data, _ = self._request_json_with_headers(url, params=params)
        return data

    def get_paginated(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        max_pages: int = TIMELINE_MAX_PAGES,
    ) -> PaginatedResult:
        if max_pages < 1:
            raise ValueError("max_pages must be >= 1")

        collected: list[dict[str, Any]] = []
        next_url: str | None = url
        next_params: dict[str, Any] | None = {**(params or {}), "per_page": 100}
        pages_fetched = 0

        while next_url is not None and pages_fetched < max_pages:
            try:
                data, headers = self._request_json_with_headers(
                    next_url, params=next_params
                )
            except GitHubClientError as exc:
                if collected and not exc.partial_items:
                    exc.partial_items = tuple(collected)
                raise

            if not isinstance(data, list):
                raise InvalidResponseError(
                    "expected list JSON for paginated endpoint",
                    partial_items=tuple(collected),
                )

            collected.extend(item for item in data if isinstance(item, dict))
            pages_fetched += 1
            next_params = None
            next_url = _parse_next_link(_get_header(headers, "Link"))
            if next_url is not None and not _is_github_api_url(next_url):
                raise InvalidURLError(
                    "refused non-GitHub API pagination link",
                    partial_items=tuple(collected),
                )

        complete = next_url is None
        return PaginatedResult(
            items=tuple(collected),
            complete=complete,
            pages_fetched=pages_fetched,
        )


# ─── Result dataclass ────────────────────────────────────────────────────────


@dataclass(frozen=True)
class VerificationResult:
    status: str
    reasons: tuple[str, ...]
    evidence_urls: tuple[str, ...]
    checks_completed: tuple[str, ...]
    limitations: tuple[str, ...]
    checked_at: datetime


# ─── Text sanitization & signal matchers ─────────────────────────────────────

_FENCED_CODE_RE = re.compile(r"(```|~~~).*?(?:\1|\Z)", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]{1,500}`")
_UNCHECKED_BOX_RE = re.compile(r"(?m)^[ \t]{0,16}[-*+][ \t]{0,16}\[[ \t]\][^\n]*$")
_MAX_MARK_SPAN = 500


def _is_word_char(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


def _unwrap_markdown_delim(
    text: str,
    delim: str,
    *,
    allow_space_edges: bool = False,
    max_span: int = _MAX_MARK_SPAN,
) -> str:
    """Linear-time removal of balanced single-line Markdown delimiters, keeping inner text."""
    if delim not in text:
        return text
    dlen = len(delim)
    dchar = delim[0]
    max_run = 3 if dlen == 2 else 1
    n = len(text)
    out: list[str] = []
    pos = 0
    next_delim = -2

    while pos < n:
        if next_delim < pos:
            next_delim = text.find(delim, pos)
        if next_delim == -1:
            out.append(text[pos:])
            break
        start = next_delim

        # Measure the full consecutive run of dchar starting at start
        run_end = start + dlen
        while run_end < n and text[run_end] == dchar:
            run_end += 1
        run_len = run_end - start

        # Skip runs longer than valid emphasis/code marks in one jump (O(n) on repeated marks)
        if run_len > max_run or (start > 0 and text[start - 1] == dchar):
            out.append(text[pos:run_end])
            pos = run_end
            continue

        content_start = start + dlen
        if content_start >= n:
            out.append(text[pos:])
            break

        # Validate opening boundary
        valid_open = True
        if allow_space_edges:
            if text[content_start] == "\n":
                valid_open = False
        else:
            if start > 0 and _is_word_char(text[start - 1]):
                valid_open = False
            elif run_len == 3:
                # For ***bold italic*** during the ** pass, content begins with * followed by non-space
                if start + 3 >= n or text[start + 3].isspace() or text[start + 3] == dchar:
                    valid_open = False
            elif text[content_start].isspace() or text[content_start] == dchar:
                valid_open = False

        if not valid_open:
            out.append(text[pos:run_end])
            pos = run_end
            continue

        # Look only at the next occurrence of delim so total work is strictly linear
        search_from = start + 3 if run_len == 3 else content_start
        close = text.find(delim, search_from)
        if close == -1:
            out.append(text[pos:])
            break

        next_delim = close
        close_end = close + dlen
        span_len = close - content_start

        valid_close = (
            span_len > 0
            and span_len <= max_span
            and "\n" not in text[content_start:close]
        )
        if valid_close:
            if allow_space_edges:
                if close_end < n and text[close_end] == dchar:
                    valid_close = False
            else:
                if text[close - 1].isspace() or (text[close - 1] == dchar and run_len != 3):
                    valid_close = False
                else:
                    # For ***bold italic*** during ** pass, one trailing * may remain after close_end
                    after_close = close_end
                    if run_len == 3 and after_close < n and text[after_close] == dchar:
                        after_close += 1
                    if after_close < n and (
                        _is_word_char(text[after_close]) or text[after_close] == dchar
                    ):
                        valid_close = False

        if valid_close:
            out.append(text[pos:start])
            out.append(text[content_start:close])
            pos = close_end
            continue

        out.append(text[pos:content_start])
        pos = content_start

    return "".join(out)


def _strip_markdown_emphasis(text: str, *, unwrap_inline_code: bool = False) -> str:
    """Linear-time removal of **, *, __, _ (and optionally single `) marks, keeping words."""
    if not text:
        return ""
    cleaned = text
    if "**" in cleaned:
        cleaned = _unwrap_markdown_delim(cleaned, "**")
    if "__" in cleaned:
        cleaned = _unwrap_markdown_delim(cleaned, "__")
    if "*" in cleaned:
        cleaned = _unwrap_markdown_delim(cleaned, "*")
    if "_" in cleaned:
        cleaned = _unwrap_markdown_delim(cleaned, "_")
    if unwrap_inline_code and "`" in cleaned:
        cleaned = _unwrap_markdown_delim(cleaned, "`", allow_space_edges=True)
    return cleaned


def _strip_html_comments(text: str) -> str:
    """Linear-time removal of closed <!-- ... --> HTML comments."""
    if "<!--" not in text:
        return text
    out: list[str] = []
    pos = 0
    while True:
        start = text.find("<!--", pos)
        if start == -1:
            out.append(text[pos:])
            break
        end = text.find("-->", start + 4)
        if end == -1:
            out.append(text[pos:])
            break
        out.append(text[pos:start])
        out.append(" ")
        pos = end + 3
    return "".join(out)


def _strip_quote_lines(text: str) -> str:
    """Linear-time removal of Markdown blockquote lines."""
    if ">" not in text:
        return text
    return "\n".join(
        " " if line.lstrip(" \t").startswith(">") else line
        for line in text.splitlines()
    )


def _strip_quotes_and_code(text: str, *, unwrap_inline_code: bool = False) -> str:
    if not text:
        return ""
    cleaned = _strip_html_comments(text)
    if "```" in cleaned or "~~~" in cleaned:
        cleaned = _FENCED_CODE_RE.sub(" ", cleaned)
    cleaned = _strip_quote_lines(cleaned)
    if not unwrap_inline_code and "`" in cleaned:
        cleaned = _INLINE_CODE_RE.sub(" ", cleaned)
    cleaned = _strip_markdown_emphasis(cleaned, unwrap_inline_code=unwrap_inline_code)
    return cleaned


def _normalize_label(name: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[-_:]", " ", name.lower())).strip()


# Issue signals
_TRIAGE_LABEL_RE = re.compile(
    r"\b(?:needs triage|needs design|needs decision|needs discussion|rfc|blocked)\b",
    re.IGNORECASE,
)
_TRIAGE_TITLE_RE = re.compile(
    r"\b(?:redesign|rfc|architecture)\b",
    re.IGNORECASE,
)
_TRIAGE_BODY_RE = re.compile(
    r"(?:\b(?:needs discussion|needs design|design decision)\b"
    r"|\bnot\s+(?:yet\s+)?ready\s+(?:for\s+(?:contributions?|development|implementation|prs?|pull\s+requests?)|to\s+be\s+worked\s+on)\b"
    r"|\b(?:this\s+(?:issue|task|ticket)|issue)\s+(?:is\s+)?not\s+(?:yet\s+)?ready\s+for\s+work\b"
    r"|\bhold\s+off\s+on\s+(?:starting|working\s+on\s+(?:this(?:\s+issue)?|it|the\s+issue)|implementing|opening\s+a\s+(?:pr|pull\s+request)|submitting\s+a\s+(?:pr|pull\s+request))\b"
    r"|\b(?:do\s+not|don['’]t)\s+(?:"
    r"start\s+(?:yet\b|until\b)"
    r"|(?:(?:start|begin)\s+(?:working|implementing|work|on\s+(?:this(?:\s+issue)?|it))"
    r"|work\s+on\s+(?:this(?:\s+issue)?|it)"
    r"|(?:open|submit)\s+a\s+(?:pr|pull\s+request))\b[^.!?\n]{0,60}\b(?:yet|until)\b))",
    re.IGNORECASE,
)
_TRIAGE_WAIT_BEFORE_RE = re.compile(
    r"\bwait\s+(?:(?:for|until|on)\b[^.!?\n]{0,80}\s+)?before\s+"
    r"(?:starting(?:\s+(?:work|working|to\s+work|on\s+(?:this(?:\s+issue)?|it)|this\s+issue|implementation|development))?(?=$|[.!?,;:])"
    r"|starting\s+(?:work|working|to\s+work|on\s+(?:this(?:\s+issue)?|it)|this\s+issue|implementation|development)\b"
    r"|working\s+on\s+(?:this(?:\s+(?:issue|task|bug|feature))?|it|the\s+issue|a\s+(?:fix|pr|pull\s+request))\b"
    r"|implementing(?=$|[.!?,;:]|\s+(?:this|it|the\s+(?:feature|fix|change)|a\s+fix)\b)"
    r"|opening\s+a\s+(?:pr|pull\s+request)\b"
    r"|submitting\s+a\s+(?:pr|pull\s+request)\b)",
    re.IGNORECASE,
)
_WAIT_NEGATION_RE = re.compile(
    r"\b(?:no\s+need\s+to|don['’]t\s+(?:need|have)\s+to|do\s+not\s+(?:need|have)\s+to|"
    r"not\s+(?:necessary|required)\s+to|we|they|it|server|worker|client|thread|process)\s+$",
    re.IGNORECASE,
)

_UMBRELLA_TERM_RE = re.compile(
    r"\b(?:umbrella|meta[\s_-]+issue|tracking[\s_-]+issue)\b",
    re.IGNORECASE,
)
_ANY_ISSUE_REF_RE = re.compile(
    r"(?:(?:[A-Za-z0-9._-]+/[A-Za-z0-9._-]+)?#\d+"
    r"|(?<![A-Za-z0-9_./-])GH-\d+"
    r"|https://github\.com/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+/issues/\d+)",
    re.IGNORECASE,
)

_CHECKED_BOX_PREFIX_RE = re.compile(r"^\s*[-*+]\s*\[[xX]\]\s*")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")


def _split_comment_sentences(cleaned: str) -> list[str]:
    sentences: list[str] = []
    for raw_line in cleaned.splitlines():
        line = _CHECKED_BOX_PREFIX_RE.sub("", raw_line).strip()
        if not line:
            continue
        for part in _SENTENCE_SPLIT_RE.split(line):
            s = part.strip()
            if s:
                sentences.append(s)
    return sentences


# Issue reference & closing keyword matching
def _build_issue_ref_patterns(repo: str, number: int) -> tuple[re.Pattern[str], re.Pattern[str]]:
    escaped_repo = re.escape(repo)
    ref_expr = (
        rf"(?:https://github\.com/{escaped_repo}/issues/{number}(?![0-9])"
        rf"|(?<![A-Za-z0-9_./-]){escaped_repo}#{number}(?![0-9])"
        rf"|(?<![A-Za-z0-9_./-])(?:GH-|#){number}(?![0-9]))"
    )
    ref_re = re.compile(ref_expr, re.IGNORECASE)
    closing_re = re.compile(
        rf"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)(?:\s*:\s*|\s+){ref_expr}",
        re.IGNORECASE,
    )
    return ref_re, closing_re


# Claim matchers (used sentence-by-sentence on comments and issue bodies)
_STRONG_CLAIM_PATTERNS = (
    re.compile(
        r"\b(?:i['’]m|i\s+am|i['’]ve\s+started|i\s+have\s+started)\s+"
        r"(?:currently\s+|actively\s+)?working\s+on\s+"
        r"(?:this|it|(?:a|the)\s+fix|fixing\s+(?:this|it)|a\s+pr|a\s+pull\s+request|a\s+patch)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:i['’]ll|i\s+will)\s+(?:be\s+)?(?:submit(?:ting)?|open(?:ing)?|creat(?:e|ing)|send(?:ing)?|put(?:ting)?\s+up)\s+"
        r"(?:a\s+)?(?:pr|pull\s+request|fix|patch)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:i['’]ll|i\s+will)\s+(?:take\s+(?:this|it)|work\s+on\s+(?:this|it|(?:a|the)\s+fix))\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:i\s+have|i['’]ve)\s+(?:opened|submitted|created)\s+"
        r"(?:a\s+)?(?:pr|pull\s+request|fix|patch)\b",
        re.IGNORECASE,
    ),
    re.compile(r"^\s*/(?:take|assign|claim)\b", re.IGNORECASE),
)

_FIRST_PERSON_RE = re.compile(r"\b(?:i|i['’]m|i['’]d|i['’]ll|i['’]ve|me|myself)\b", re.IGNORECASE)

_BROAD_CLAIM_WORDING_PATTERNS = (
    re.compile(r"\bwork(?:ing)?\s+on\b", re.IGNORECASE),
    re.compile(r"\btake\s+(?:this|it|over)\b", re.IGNORECASE),
    re.compile(r"\btake\s+care\s+of\s+(?:this|it)\b", re.IGNORECASE),
    re.compile(r"\bcontribut(?:e|ing)\s+to\s+(?:this(?:\s+issue)?|it|the\s+issue)\b", re.IGNORECASE),
    re.compile(r"\b(?:opened|submitted|created)\s+(?:#|GH-)\d+\b", re.IGNORECASE),
    re.compile(r"\bpick\s+(?:this|it)\s+up\b|\bpick\s+up\s+(?:this|it)\b", re.IGNORECASE),
    re.compile(r"\bclaim(?:ing|ed)?\s+(?:this(?:\s+issue)?|it|the\s+issue)\b", re.IGNORECASE),
    re.compile(
        r"\b(?:be\s+assigned(?:\s+to\s+(?:this(?:\s+issue)?|it|the\s+issue))?"
        r"|assign\s+(?:me|this(?:\s+issue)?\s+to\s+me|it\s+to\s+me|the\s+issue\s+to\s+me)"
        r"|assigned\s+to\s+me)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bgive\s+(?:this|it)\s+a\s+(?:try|shot|go)\b", re.IGNORECASE),
    re.compile(r"\bi\s+can\s+help\b", re.IGNORECASE),
    re.compile(r"\b(?:i\s+have|i['’]ve\s+got|i\s+have\s+got)\s+(?:a\s+)?(?:fix|patch)\b", re.IGNORECASE),
    re.compile(r"\blet\s+me\s+(?:handle|take|fix|work\s+on)\s+(?:this|it)\b", re.IGNORECASE),
    re.compile(
        r"\b(?:i['’]m|i\s+am)\s+(?:currently\s+|just\s+)?"
        r"(?:on\s+it|claiming\s+this|taking\s+this|looking\s+into\s+(?:this|it)"
        r"|going\s+to\s+(?:tackle|handle|fix)\s+(?:this|it|the\s+issue|a\s+fix))\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bi\s+started\s+working\s+on\b", re.IGNORECASE),
)

_BROAD_PR_SUBMISSION_RE = re.compile(
    r"\b(?:submit|open|send|create|put\s+up)\s+(?:a\s+)?(?:pr|pull\s+request|fix|patch)\b",
    re.IGNORECASE,
)

_CONDITIONAL_FIRST_PERSON_RE = re.compile(
    r"\b(?:when|whenever|if|before|after|once|while|every\s+time)\s+i\b",
    re.IGNORECASE,
)

_IMPLICIT_FIRST_PERSON_CLAIM_PATTERNS = (
    re.compile(r"^\s*working\s+on\s+(?:this|it|(?:a|the)\s+fix)\b", re.IGNORECASE),
    re.compile(
        r"^\s*(?:willing|happy)\s+to\s+(?:submit|open|send|create|work\s+on)\s+"
        r"(?:a\s+)?(?:pr|pull\s+request|fix|patch|this)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"^\s*(?:on\s+it|claiming\s+this|taking\s+this|started\s+working\s+on"
        r"|looking\s+into\s+(?:this|it)"
        r"|going\s+to\s+(?:tackle|handle|fix)\s+(?:this|it|the\s+issue|a\s+fix)"
        r"|pr\s+incoming"
        r"|let\s+me\s+(?:handle|take|fix|work\s+on)\s+(?:this|it)"
        r"|interested\s+in\s+(?:contributing\s+to|working\s+on|taking|fixing)\s+(?:this|it)"
        r"|(?:opened|submitted|created)\s+(?:#|GH-)\d+)\b",
        re.IGNORECASE,
    ),
)

_CLAUSE_SPLIT_RE = re.compile(r"[,;]")

_WITHDRAWAL_PATTERNS = (
    re.compile(r"\bno\s+longer\s+working\s+on\b", re.IGNORECASE),
    re.compile(
        r"\b(?:i\s+)?(?:can['’]t|cannot|won['’]t\s+be\s+able\s+to|unable\s+to)\s+"
        r"(?:continue|work\s+on|finish|take)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bfeel\s+free\s+to\s+take\s+(?:this|it|over)\b", re.IGNORECASE),
    re.compile(r"\b(?:i['’]m\s+|i\s+am\s+)?not\s+working\s+on\s+(?:this|it|(?:a|the)\s+fix)\b", re.IGNORECASE),
    re.compile(r"^\s*/(?:unassign|unclaim)\b", re.IGNORECASE),
)

_CLAUSE_NEGATION_RE = re.compile(
    r"\b(?:not|never|no\s+longer|don['’]t|do\s+not|won['’]t|will\s+not|cannot|can['’]t|unable\s+to|unassign|unclaim)\b",
    re.IGNORECASE,
)


def _is_negated_in_clause(sentence: str, match_start: int) -> bool:
    clause_prefix = sentence[:match_start]
    # Look only back to the start of the current clause
    last_sep = max(clause_prefix.rfind(","), clause_prefix.rfind(";"), clause_prefix.rfind("."))
    if last_sep != -1:
        clause_prefix = clause_prefix[last_sep + 1:]
    clause_prefix = clause_prefix[-40:]
    return _CLAUSE_NEGATION_RE.search(clause_prefix) is not None


def _is_bot_user(user: Any) -> bool:
    if not isinstance(user, dict):
        return False
    user_type = str(user.get("type") or "").lower()
    if user_type == "bot":
        return True
    login = str(user.get("login") or "").lower()
    return login.endswith("[bot]")


def _classify_sentence_claim(sentence: str) -> tuple[str | None, bool]:
    """Return (claim_kind: 'strong'|'weak'|None, has_withdrawal) for one sentence."""
    has_withdrawal = any(pat.search(sentence) is not None for pat in _WITHDRAWAL_PATTERNS)

    claim_kind: str | None = None

    for pat in _STRONG_CLAIM_PATTERNS:
        match = pat.search(sentence)
        if match is not None and not _is_negated_in_clause(sentence, match.start()):
            if sentence.rstrip().endswith("?") and not sentence.lstrip().startswith("/"):
                claim_kind = "weak"
            else:
                claim_kind = "strong"
            break

    if claim_kind is None:
        if any(pat.search(sentence) is not None for pat in _IMPLICIT_FIRST_PERSON_CLAIM_PATTERNS):
            claim_kind = "weak"
        else:
            for clause in _CLAUSE_SPLIT_RE.split(sentence):
                if _FIRST_PERSON_RE.search(clause) is None:
                    continue
                for pat in _BROAD_CLAIM_WORDING_PATTERNS:
                    for match in pat.finditer(clause):
                        if not _is_negated_in_clause(clause, match.start()):
                            claim_kind = "weak"
                            break
                    if claim_kind is not None:
                        break
                if claim_kind is None:
                    for match in _BROAD_PR_SUBMISSION_RE.finditer(clause):
                        prefix = clause[:match.start()]
                        if _CONDITIONAL_FIRST_PERSON_RE.search(prefix) is not None:
                            continue
                        if not _is_negated_in_clause(clause, match.start()):
                            claim_kind = "weak"
                            break
                if claim_kind is not None:
                    break

    if has_withdrawal and claim_kind is not None:
        # Sentence has both a claim and a withdrawal -> conservative possible_claim
        return "weak", True

    return claim_kind, has_withdrawal


def _classify_comment_claim(body: str, *, strip_unchecked_boxes: bool = False) -> str | None:
    """Return 'withdraw', 'strong', 'weak', or None for a comment or issue body."""
    cleaned = _strip_quotes_and_code(body)
    if strip_unchecked_boxes:
        cleaned = _UNCHECKED_BOX_RE.sub(" ", cleaned)
    stripped = cleaned.strip()
    if not stripped:
        return None

    # A comment consisting only of "take" is a strong claim
    if re.fullmatch(r"take[.!]?", stripped, re.IGNORECASE):
        return "strong"

    has_strong = False
    has_weak = False
    has_withdrawal = False

    for sentence in _split_comment_sentences(stripped):
        kind, withdrew = _classify_sentence_claim(sentence)
        if withdrew:
            has_withdrawal = True
        if kind == "strong":
            has_strong = True
        elif kind == "weak":
            has_weak = True

    if has_strong or has_weak:
        # A comment containing any claim never cancels an earlier claim
        if has_strong and not has_withdrawal:
            return "strong"
        return "weak"

    if has_withdrawal:
        return "withdraw"

    return None


def _has_reporter_may_own(body: str) -> bool:
    if not body:
        return False
    kind = _classify_comment_claim(body, strip_unchecked_boxes=True)
    return kind in ("strong", "weak")


# Policy text matchers (purely data-driven regexes; never execute instructions)
_MD_HEADING_RE = re.compile(r"^#{1,6}[ \t]+(.+)$")
_MD_LIST_ITEM_RE = re.compile(r"^(?:[-*+]|\d{1,6}[.)])[ \t]+(.+)$")
_MD_REF_LINK_DEF_RE = re.compile(r"(?m)^[ \t]{0,16}\[[^\]\n]{1,200}\]:[ \t]{0,16}\S[^\n]*$")
_HTML_TAG_CANDIDATE_RE = re.compile(
    r"^<(?:/?[A-Za-z][A-Za-z0-9:-]{0,63}(?:\s[^<>]{0,1000})?/?|https?://[^<>\s]{1,1000})>$",
    re.DOTALL,
)

_MAX_LINK_LABEL_LEN = 512
_MAX_LINK_TARGET_LEN = 1024
_MAX_HTML_TAG_LEN = 1024

_BEFORE_WORK = (
    r"\bbefore\s+(?:you\s+)?(?:start(?:ing)?|begin(?:ning)?|work(?:ing)?|implement(?:ing)?|"
    r"open(?:ing)?\s+a\s+(?:pr|pull\s+request)|submit(?:ting)?\s+a\s+(?:pr|pull\s+request))\b"
)
_CLAIM_FIRST_NEGATION_RE = re.compile(
    r"\b(?:no\s+need\s+to|don['’]t\s+(?:need|have)\s+to|do\s+not\s+(?:need|have)\s+to|"
    r"not\s+(?:necessary|required)\s+to|need\s+not|"
    r"without\s+(?:needing\s+to\s+)?(?:claiming|being\s+assigned|waiting\s+(?:for|on)\s+(?:an?\s+)?assignment)|"
    r"(?:do\s+not|don['’]t)\s+ask\s+to\s+be\s+assigned|"
    r"we\s+(?:do\s+not|don['’]t)\s+assign)\b",
    re.IGNORECASE,
)
_CLAIM_FIRST_PATTERNS = (
    re.compile(
        r"\b(?:comment|post|reply|type|write|use)\b[^.!?\n]{0,40}/(?:claim|take|assign)\b",
        re.IGNORECASE,
    ),
    re.compile(
        rf"(?:\bcomment\b[^.!?\n]{{0,50}}\bto\s+(?:claim|take|be\s+assigned)\b"
        rf"|\b(?:leave\s+a\s+comment|post\s+a\s+comment|comment)\s+"
        rf"(?:on\s+(?:this|the|an?)\s+issue|here|below)\b[^.!?\n]{{0,30}}{_BEFORE_WORK}"
        rf"|\bcomment\s+{_BEFORE_WORK})",
        re.IGNORECASE,
    ),
    re.compile(
        rf"\bclaim(?:\s+(?:the|an?|this)\s+issue|\s+it)?\b[^.!?\n]{{0,40}}{_BEFORE_WORK}",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bonly\s+(?:the\s+)?(?:person|contributor|user|developer|one)s?\s+"
        r"(?:who\s+(?:claimed|is\s+assigned|has\s+claimed)|assigned)\b[^.!?\n]{0,60}"
        r"\b(?:open|submit|create|send|work\s+on)\b",
        re.IGNORECASE,
    ),
    re.compile(
        rf"\b(?:(?:be|get|are)\s+assigned|(?:for|on)\s+(?:an?\s+)?assignment)\b[^.!?\n]{{0,50}}{_BEFORE_WORK}",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:wait\s+(?:until\s+you\s+are\s+assigned|to\s+be\s+assigned|for\s+(?:an?\s+)?assignment)"
        r"|(?:please\s+|must\s+)?(?:ask|request)\s+to\s+be\s+assigned)\b",
        re.IGNORECASE,
    ),
)


def _strip_markdown_links(text: str) -> str:
    """Linear-time removal of Markdown link/image targets while keeping visible labels."""
    if "[" not in text:
        return text
    out: list[str] = []
    n = len(text)
    pos = 0
    next_rb = -2
    next_rp = -2
    next_lb = -2

    while pos < n:
        if next_lb < pos:
            next_lb = text.find("[", pos)
        if next_lb == -1:
            out.append(text[pos:])
            break
        lb = next_lb

        if next_rb <= lb:
            next_rb = text.find("]", lb + 1)
        if next_rb == -1:
            out.append(text[pos:])
            break

        # If another '[' comes before ']', advance directly to it so we never rescan.
        inner_lb = text.find("[", lb + 1, min(next_rb, lb + 1 + _MAX_LINK_LABEL_LEN))
        if inner_lb != -1:
            out.append(text[pos:inner_lb])
            pos = inner_lb
            next_lb = inner_lb
            continue

        rb = next_rb
        label_len = rb - lb - 1
        if label_len > _MAX_LINK_LABEL_LEN or "\n" in text[lb + 1 : rb]:
            out.append(text[pos : lb + 1])
            pos = lb + 1
            continue

        # Handle optional leading '!' for Markdown images
        emit_end = lb - 1 if (lb > pos and text[lb - 1] == "!") else lb

        if rb + 1 < n and text[rb + 1] == "(":
            open_p = rb + 1
            if next_rp != -1 and next_rp <= open_p:
                next_rp = text.find(")", open_p + 1)
            if next_rp == -1:
                out.append(text[pos : rb + 1])
                pos = rb + 1
                continue

            close_p = next_rp
            if close_p - open_p <= _MAX_LINK_TARGET_LEN and "\n" not in text[open_p + 1 : close_p]:
                inner_lp = text.find("(", open_p + 1, close_p)
                if inner_lp == -1:
                    out.append(text[pos:emit_end])
                    out.append(text[lb + 1 : rb])
                    pos = close_p + 1
                    continue
                # Support one balanced (...) pair inside URL (e.g. Wikipedia links)
                if text.find("(", inner_lp + 1, close_p) == -1:
                    limit = min(n, open_p + _MAX_LINK_TARGET_LEN + 1)
                    close_p2 = text.find(")", close_p + 1, limit)
                    if (
                        close_p2 != -1
                        and "\n" not in text[close_p + 1 : close_p2]
                        and "(" not in text[close_p + 1 : close_p2]
                    ):
                        out.append(text[pos:emit_end])
                        out.append(text[lb + 1 : rb])
                        pos = close_p2 + 1
                        continue

            out.append(text[pos : rb + 1])
            pos = rb + 1
            continue

        if rb + 1 < n and text[rb + 1] == "[":
            ref_open = rb + 1
            ref_close = text.find("]", ref_open + 1, min(n, ref_open + 1 + _MAX_LINK_LABEL_LEN))
            if (
                ref_close != -1
                and "\n" not in text[ref_open + 1 : ref_close]
                and "[" not in text[ref_open + 1 : ref_close]
            ):
                out.append(text[pos:emit_end])
                out.append(text[lb + 1 : rb])
                pos = ref_close + 1
                continue

        out.append(text[pos : rb + 1])
        pos = rb + 1

    return "".join(out)


def _strip_html_and_autolinks(text: str) -> str:
    """Linear-time removal of HTML tags and <http(s)://...> autolinks."""
    if "<" not in text:
        return text
    out: list[str] = []
    n = len(text)
    pos = 0
    next_lt = -2
    next_gt = -2

    while pos < n:
        if next_lt < pos:
            next_lt = text.find("<", pos)
        if next_lt == -1:
            out.append(text[pos:])
            break
        lt = next_lt

        if next_gt <= lt:
            next_gt = text.find(">", lt + 1)
        if next_gt == -1:
            out.append(text[pos:])
            break

        # Advance past any nested '<' before next_gt in O(1) amortized time
        after_lt = text.find("<", lt + 1)
        if after_lt != -1 and after_lt < next_gt:
            out.append(text[pos:after_lt])
            pos = after_lt
            next_lt = after_lt
            continue

        next_lt = after_lt
        if next_gt - lt <= _MAX_HTML_TAG_LEN:
            candidate = text[lt : next_gt + 1]
            if _HTML_TAG_CANDIDATE_RE.match(candidate) is not None:
                out.append(text[pos:lt])
                out.append(" ")
                pos = next_gt + 1
                continue

        out.append(text[pos : lt + 1])
        pos = lt + 1

    return "".join(out)


def _strip_markdown_links_and_html(text: str) -> str:
    cleaned = _MD_REF_LINK_DEF_RE.sub(" ", text) if "]:" in text else text
    cleaned = _strip_markdown_links(cleaned)
    cleaned = _strip_html_and_autolinks(cleaned)
    return cleaned


def _asks_to_claim_before_starting(text: str) -> bool:
    if not text:
        return False
    cleaned = _strip_html_comments(text)
    if "```" in cleaned or "~~~" in cleaned:
        cleaned = _FENCED_CODE_RE.sub(" ", cleaned)
    cleaned = _strip_quote_lines(cleaned)
    cleaned = _strip_markdown_links_and_html(cleaned)
    for sentence, _ in _split_policy_sentences(cleaned, already_sanitized=True):
        if _CLAIM_FIRST_NEGATION_RE.search(sentence) is not None:
            continue
        if any(pat.search(sentence) is not None for pat in _CLAIM_FIRST_PATTERNS):
            return True
    return False


def _has_triage_body_signal(body_clean: str) -> bool:
    if not body_clean:
        return False
    normalized = _strip_markdown_emphasis(body_clean, unwrap_inline_code=True)
    if _TRIAGE_BODY_RE.search(normalized) is not None:
        return True
    for sentence in _split_comment_sentences(normalized):
        match = _TRIAGE_WAIT_BEFORE_RE.search(sentence)
        if match is None:
            continue
        prefix = sentence[max(0, match.start() - 60) : match.start()]
        if _WAIT_NEGATION_RE.search(prefix) is not None:
            continue
        if _asks_to_claim_before_starting(sentence):
            continue
        return True
    return False

_AI_TERM_RE = re.compile(
    r"\b(?:ai|a\.i\.|llm|llms|large\s+language\s+models?|generative\s+ai|gen\s*ai|"
    r"ai[- ]generated|ai[- ]assisted|ai[- ]written|llm[- ]generated|chatgpt|copilot|claude|"
    r"coding\s+agents?|ai\s+tools?|ai\s+agents?)\b",
    re.IGNORECASE,
)
_CONTRIB_TERM_RE = re.compile(
    r"\b(?:contributions?|pull\s+requests?|prs?|patches?|code|submissions?|commits?|issues?|content|changes|work)\b",
    re.IGNORECASE,
)
_EXPLICIT_BAN_RE = re.compile(
    r"(?:\b(?:do\s+not|don['’]t|must\s+not|cannot|can['’]t|will\s+not|won['’]t|may\s+not|never)\s+"
    r"(?:accept|allow|permit|merge|submit|open|use|post|send|contain|include|"
    r"be\s+(?:written|generated|created|authored|produced|submitted|opened|merged|accepted))\b"
    r"|\b(?:not\s+accepted|not\s+allowed|not\s+permitted|not\s+welcome|"
    r"strictly\s+prohibited|prohibited|banned|forbidden|disallowed|rejected|"
    r"automatically\s+closed|will\s+be\s+closed)\b"
    r"|\bno\s+(?:ai|a\.i\.|llm|llms|large\s+language\s+models?|generative\s+ai|gen\s*ai|"
    r"ai[- ]generated|ai[- ]assisted|ai[- ]written|llm[- ]generated|chatgpt|copilot|claude|"
    r"coding\s+agents?|ai\s+tools?|ai\s+agents?)"
    r"(?:\s+\w+){0,3}\s+(?:(?:is|are)\s+)?(?:allowed|permitted|accepted|welcome)\b"
    r"|\b(?:ban|bans|banning|forbid|forbids|prohibit|prohibits|reject|rejects)\b)",
    re.IGNORECASE,
)
_BARE_NO_AI_RE = re.compile(
    r"\bno\s+(?:ai|a\.i\.|llm|llms|generative\s+ai|ai[- ]generated|ai[- ]assisted|ai[- ]written|llm[- ]generated)\b",
    re.IGNORECASE,
)
_NEGATED_BAN_RE = re.compile(
    r"\b(?:do\s+not|don['’]t|not|never)\s+(?:ban|forbid|prohibit|reject)\b",
    re.IGNORECASE,
)
_CONDITION_RE = re.compile(
    r"\b(?:unless|without|except|only\s+if|provided\s+that|as\s+long\s+as|"
    r"if\s+you|when\s+using|entirely|fully|solely|purely|exclusively|wholly|"
    r"unreviewed|untested|unverified|undisclosed|low[- ]quality|slop|spam|"
    r"drive[- ]by|blindly|verbatim|copy[- ]pasted|disclose|disclosure)\b",
    re.IGNORECASE,
)
_DISCLOSURE_EXPLICIT_RE = re.compile(
    r"\b(?:disclos(?:e|ed|ing|ure)|declar(?:e|ed|ing|ation))\b",
    re.IGNORECASE,
)
_DISCLOSURE_REQUIREMENT_RE = re.compile(
    r"(?:^\s*(?:disclose|declare)\b"
    r"|\b(?:please|must|should|need\s+to|needs\s+to|required|require[sd]?|requiring|"
    r"expected\s+to|remember\s+to|be\s+sure\s+to|make\s+sure\s+to|ask\s+that)\b)",
    re.IGNORECASE,
)
_DISCLOSURE_OBLIGATION_RE = re.compile(
    r"\b(?:must|should|please|required\s+to)\s+(?:indicate|mention|state|note|label|tag)\b",
    re.IGNORECASE,
)
_DISCLOSURE_AI_USAGE_RE = re.compile(
    r"\b(?:ai[- ](?:generated|assisted|written|created|authored|produced)|"
    r"llm[- ](?:generated|assisted|written)|use|used|using|usage|assistance|assisted|generated)\b",
    re.IGNORECASE,
)
_DISCLOSURE_CONTRIB_NOUN_RE = re.compile(
    r"\b(?:contributions?|pull\s+requests?|prs?|patches?|commits?|submissions?|code)\b",
    re.IGNORECASE,
)
_DISCOURAGE_RE = re.compile(
    r"\b(?:discourage[sd]?|discouraging|refrain\s+from"
    r"|avoid\s+(?:submitting|opening|sending|posting|contributing))\b",
    re.IGNORECASE,
)
_NEGATED_DISCOURAGE_RE = re.compile(
    r"\b(?:do\s+not|don['’]t|not|never)\s+discourage\b",
    re.IGNORECASE,
)

# Direct bans on AI-made contributions (policy_conflict when unconditional;
# policy_restriction when conditioned in both README and CONTRIBUTING)
_OPT_QUAL = (
    r"(?:(?:entirely|fully|solely|purely|exclusively|wholly|"
    r"unreviewed|untested|unverified|undisclosed|low[- ]quality|"
    r"slop|spam|drive[- ]by|blindly|verbatim|copy[- ]pasted)\s+){0,4}"
)
_AI_MADE_ADJ = r"(?:ai|a\.i\.|llm|llms|generative\s+ai)[- ](?:generated|assisted|written|created|authored|produced)"
_AI_NOUN = r"(?:ai|a\.i\.|llm|llms|large\s+language\s+models?|generative\s+ai|gen\s*ai|chatgpt|copilot|claude|coding\s+agents?|ai\s+tools?|ai\s+agents?)"
_WORK_NOUN = r"(?:contributions?|pull\s+requests?|prs?|patches?|code|submissions?|commits?|issues?|work|changes|content)"
_DISCOURAGE_AI_USE_RE = re.compile(
    rf"\bavoid\s+using\s+(?:an?\s+)?{_AI_NOUN}\s+"
    rf"(?:to\s+(?:write|generate|create|author|produce|submit|open)"
    rf"|for\s+(?:{_WORK_NOUN}|writing|generating)"
    rf"|in\s+{_WORK_NOUN})\b",
    re.IGNORECASE,
)
_GENERATED_BY_AI = (
    rf"(?:that\s+(?:are|were)\s+)?{_OPT_QUAL}"
    rf"(?:generated|written|created|authored|produced|made)\s+{_OPT_QUAL}"
    rf"(?:by|with|using)\s+(?:an?\s+)?{_AI_NOUN}"
)

_DIRECT_AI_CONTRIB_BAN_PATTERNS = (
    # "We do not accept/allow/merge/submit [low-quality] AI-generated/AI-assisted work"
    # or "We do not accept pull requests that are [fully] generated by AI"
    re.compile(
        rf"\b(?:do\s+not|don['’]t|must\s+not|cannot|can['’]t|will\s+not|won['’]t|may\s+not|never)\s+"
        rf"(?:accept|allow|permit|merge|submit|open|contain|include)\s+"
        rf"(?:any\s+)?{_OPT_QUAL}(?:{_AI_MADE_ADJ}(?:\s+or\s+{_AI_MADE_ADJ})?\s+{_WORK_NOUN}"
        rf"|{_WORK_NOUN}\s+{_GENERATED_BY_AI})\b",
        re.IGNORECASE,
    ),
    # "We ban/forbid/prohibit/reject [low-quality] AI-generated contributions"
    re.compile(
        rf"\b(?:ban|bans|forbid|forbids|prohibit|prohibits|reject|rejects)\s+"
        rf"(?:any\s+)?{_OPT_QUAL}(?:{_AI_MADE_ADJ}(?:\s+or\s+{_AI_MADE_ADJ})?\s+{_WORK_NOUN}"
        rf"|{_WORK_NOUN}\s+{_GENERATED_BY_AI})\b",
        re.IGNORECASE,
    ),
    # "[Low-quality] AI-generated contributions / PRs [written entirely] by AI are prohibited / not accepted / closed"
    re.compile(
        rf"\b{_OPT_QUAL}(?:{_AI_MADE_ADJ}(?:\s+or\s+{_AI_MADE_ADJ})?\s+{_WORK_NOUN}"
        rf"|{_WORK_NOUN}\s+{_GENERATED_BY_AI})\s+"
        rf"(?:(?:are|is)\s+(?:strictly\s+)?(?:not\s+accepted|not\s+allowed|not\s+permitted|not\s+welcome|prohibited|banned|forbidden|disallowed|rejected|automatically\s+closed)"
        rf"|will\s+be\s+(?:closed|rejected))\b",
        re.IGNORECASE,
    ),
    # "Code/PRs must not be [fully] generated/written [entirely] by AI"
    re.compile(
        rf"\b{_WORK_NOUN}\s+(?:must\s+not|cannot|can['’]t|may\s+not|should\s+not)\s+"
        rf"be\s+{_OPT_QUAL}(?:generated|written|created|authored|produced)\s+{_OPT_QUAL}"
        rf"(?:by|with|using)\s+(?:an?\s+)?{_AI_NOUN}\b",
        re.IGNORECASE,
    ),
    # "No [low-quality] AI-generated ..." or "No AI contributions/PRs/code"
    re.compile(
        rf"\bno\s+{_OPT_QUAL}(?:{_AI_MADE_ADJ}|{_AI_NOUN}\s+{_WORK_NOUN})\b",
        re.IGNORECASE,
    ),
    # "Don't / Do not / Must not use AI/LLMs to write/generate ..."
    re.compile(
        rf"\b(?:do\s+not|don['’]t|must\s+not|cannot|can['’]t|never)\s+use\s+"
        rf"(?:an?\s+)?{_AI_NOUN}\s+to\s+(?:write|generate|create|author|produce|submit|open)\b",
        re.IGNORECASE,
    ),
)


def _split_policy_sentences(
    text: str,
    *,
    already_sanitized: bool = False,
) -> list[tuple[str, bool]]:
    """Join wrapped lines within paragraphs/list items, then split into sentences.

    Returns (sentence, is_short_heading_or_list_item) pairs.
    """
    if already_sanitized:
        cleaned = text
    else:
        cleaned = _strip_html_comments(text)
        if "```" in cleaned or "~~~" in cleaned:
            cleaned = _FENCED_CODE_RE.sub(" ", cleaned)
        cleaned = _strip_markdown_links_and_html(cleaned)

    blocks: list[tuple[str, bool]] = []
    current: list[str] = []
    current_is_list = False

    def _flush() -> None:
        nonlocal current_is_list
        if current:
            blocks.append((" ".join(current), current_is_list))
            current.clear()
        current_is_list = False

    for raw_line in cleaned.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            _flush()
            continue

        if stripped[0] == "#":
            heading_m = _MD_HEADING_RE.match(stripped)
            if heading_m is not None:
                _flush()
                blocks.append((heading_m.group(1).strip(), True))
                continue

        if stripped[0] in "-*+" or stripped[0].isdigit():
            list_m = _MD_LIST_ITEM_RE.match(stripped)
            if list_m is not None:
                _flush()
                current_is_list = True
                current.append(list_m.group(1).strip())
                continue

        current.append(stripped)

    _flush()

    sentences: list[tuple[str, bool]] = []
    for block_text, is_heading_or_list in blocks:
        unmarked = _strip_markdown_emphasis(block_text, unwrap_inline_code=True)
        for part in _SENTENCE_SPLIT_RE.split(unmarked):
            s = re.sub(r"\s+", " ", part).strip()
            if s:
                is_short_item = is_heading_or_list and len(s.split()) <= 6
                sentences.append((s, is_short_item))
    return sentences


def _is_ai_disclosure_sentence(sentence: str) -> bool:
    if _DISCLOSURE_CONTRIB_NOUN_RE.search(sentence) is None:
        return False
    if (
        _DISCLOSURE_EXPLICIT_RE.search(sentence) is not None
        and _DISCLOSURE_REQUIREMENT_RE.search(sentence) is not None
    ):
        return True
    if (
        _DISCLOSURE_OBLIGATION_RE.search(sentence) is not None
        and _DISCLOSURE_AI_USAGE_RE.search(sentence) is not None
    ):
        return True
    return False


def _analyze_policy_text(
    text: str,
    *,
    file_kind: str = "contributing",
) -> tuple[bool, bool, bool]:
    """Return (has_conflict, has_restriction, has_disclosure_only)."""
    has_conflict = False
    has_restriction = False
    has_disclosure = False
    is_contributing = file_kind.lower() == "contributing"

    for sentence, is_short_heading_or_list in _split_policy_sentences(text):
        if not _AI_TERM_RE.search(sentence):
            continue

        has_explicit_ban = (
            _EXPLICIT_BAN_RE.search(sentence) is not None
            and _NEGATED_BAN_RE.search(sentence) is None
        )
        has_bare_no_ai = _BARE_NO_AI_RE.search(sentence) is not None
        has_ban = has_explicit_ban or has_bare_no_ai
        is_direct_ban = any(
            pat.search(sentence) is not None for pat in _DIRECT_AI_CONTRIB_BAN_PATTERNS
        )
        has_condition = _CONDITION_RE.search(sentence) is not None

        if has_ban and is_direct_ban:
            if has_condition:
                has_restriction = True
            else:
                has_conflict = True
        elif (
            _CONTRIB_TERM_RE.search(sentence)
            and (
                _DISCOURAGE_RE.search(sentence) is not None
                or _DISCOURAGE_AI_USE_RE.search(sentence) is not None
            )
            and not _NEGATED_DISCOURAGE_RE.search(sentence)
        ):
            has_restriction = True
        elif is_contributing and (
            has_explicit_ban
            or (
                has_bare_no_ai
                and (_CONTRIB_TERM_RE.search(sentence) is not None or is_short_heading_or_list)
            )
        ):
            has_restriction = True
        elif not has_ban and _is_ai_disclosure_sentence(sentence):
            has_disclosure = True

    return has_conflict, has_restriction, has_disclosure


def _decode_policy_file(file_data: Any) -> tuple[str | None, bool]:
    """Decode base64 GitHub contents payload. Returns (text, ok).

    ok is False if file exceeds 100 KB or payload is invalid/unsupported.
    """
    if not isinstance(file_data, dict):
        return None, False

    size = file_data.get("size")
    if isinstance(size, int) and size > MAX_POLICY_BYTES:
        return None, False

    encoding = file_data.get("encoding")
    content = file_data.get("content")
    if encoding != "base64" or not isinstance(content, str):
        return None, False

    compact = "".join(content.split())
    # Quick upper-bound check before allocating decoded bytes
    if (len(compact) * 3) // 4 > MAX_POLICY_BYTES + 4:
        return None, False

    try:
        raw_bytes = base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError):
        return None, False

    if len(raw_bytes) > MAX_POLICY_BYTES:
        return None, False

    return raw_bytes.decode("utf-8", errors="replace"), True


# ─── Verifier ────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _PolicyOutcome:
    reasons: tuple[str, ...]
    evidence_urls: tuple[str, ...]
    limitations: tuple[str, ...]
    completed: bool


class Verifier:
    """Runs bounded, conservative eligibility checks for a GitHub issue."""

    def __init__(self, client: GitHubClient) -> None:
        self._client = client
        self._policy_cache: dict[str, _PolicyOutcome] = {}

    @property
    def client(self) -> GitHubClient:
        return self._client

    def verify_issue(self, repo: str, number: int) -> VerificationResult:
        if not isinstance(repo, str) or not _REPO_RE.match(repo.strip()):
            raise ValueError(f"invalid repo format: {repo!r}")
        if not isinstance(number, int) or isinstance(number, bool) or number <= 0:
            raise ValueError(f"invalid issue number: {number!r}")

        repo_clean = repo.strip()
        reasons: list[str] = []
        evidence_urls: list[str] = []
        checks_completed: list[str] = []
        limitations: list[str] = []

        def _add_url(url: Any) -> None:
            if is_github_web_url(url):
                evidence_urls.append(url)

        def _has_blocker() -> bool:
            return any(r in BLOCKING_REASONS for r in reasons)

        def _build_result() -> VerificationResult:
            deduped_reasons = _dedupe(reasons)
            deduped_urls = _dedupe(evidence_urls)
            deduped_checks = _dedupe(checks_completed)
            deduped_limitations = _dedupe(limitations)

            if any(r in BLOCKING_REASONS for r in deduped_reasons):
                status = "blocked"
            elif deduped_reasons or set(deduped_checks) != set(ALL_CHECKS):
                status = "uncertain"
            else:
                status = "eligible"

            return VerificationResult(
                status=status,
                reasons=deduped_reasons,
                evidence_urls=deduped_urls,
                checks_completed=deduped_checks,
                limitations=deduped_limitations,
                checked_at=self._client.now_utc(),
            )

        # ── Check 1: issue ───────────────────────────────────────────────────
        issue_comments_count: int | None = None
        try:
            issue_data = self._client.get_json(
                f"{API_BASE}/repos/{repo_clean}/issues/{number}"
            )
            if not isinstance(issue_data, dict):
                raise InvalidResponseError("issue response is not a mapping")
        except GitHubClientError:
            reasons.append("incomplete_issue")
        else:
            issue_html_url = issue_data.get("html_url")
            raw_comments = issue_data.get("comments")
            if isinstance(raw_comments, int) and not isinstance(raw_comments, bool) and raw_comments >= 0:
                issue_comments_count = raw_comments

            issue_valid = self._issue_has_required_fields(issue_data)
            if issue_valid:
                checks_completed.append("issue")
            else:
                reasons.append("incomplete_issue")

            issue_reasons = self._evaluate_issue(issue_data)
            if issue_reasons:
                reasons.extend(issue_reasons)
                _add_url(issue_html_url)
            if _asks_to_claim_before_starting(str(issue_data.get("body") or "")):
                limitations.append(CLAIM_FIRST_LIMITATION)

            if _has_blocker():
                return _build_result()

        ref_re, closing_re = _build_issue_ref_patterns(repo_clean, number)

        # ── Check 2: timeline ────────────────────────────────────────────────
        timeline_events: tuple[dict[str, Any], ...] = ()
        timeline_complete = False
        try:
            page_result = self._client.get_paginated(
                f"{API_BASE}/repos/{repo_clean}/issues/{number}/timeline",
                max_pages=TIMELINE_MAX_PAGES,
            )
            timeline_events = page_result.items
            timeline_complete = page_result.complete
        except GitHubClientError as exc:
            timeline_events = exc.partial_items
            timeline_complete = False

        commented_count = sum(
            1 for ev in timeline_events if ev.get("event") == "commented"
        )
        if issue_comments_count is not None and issue_comments_count > commented_count:
            timeline_complete = False

        tl_reasons, tl_urls, tl_data_complete, tl_limitations = self._evaluate_timeline(
            timeline_events,
            repo_clean,
            number,
            closing_re,
        )
        if not tl_data_complete:
            timeline_complete = False
        reasons.extend(tl_reasons)
        for u in tl_urls:
            _add_url(u)
        limitations.extend(tl_limitations)

        if timeline_complete:
            checks_completed.append("timeline")
        else:
            reasons.append("incomplete_timeline")

        if _has_blocker():
            return _build_result()

        # ── Check 3: pr_search ───────────────────────────────────────────────
        search_complete = False
        search_items: list[dict[str, Any]] = []
        try:
            search_data, search_headers = self._client._request_json_with_headers(
                f"{API_BASE}/search/issues",
                params={"q": f'repo:{repo_clean} is:pr "{number}"', "per_page": 100},
            )
            if not isinstance(search_data, dict) or not isinstance(
                search_data.get("items"), list
            ):
                raise InvalidResponseError("invalid search response shape")
            search_items = [
                item for item in search_data["items"] if isinstance(item, dict)
            ]
            incomplete_flag = bool(search_data.get("incomplete_results"))
            total_count = search_data.get("total_count")
            has_more_pages = (
                (isinstance(total_count, int) and total_count > len(search_items))
                or _parse_next_link(_get_header(search_headers, "Link")) is not None
            )
            search_complete = not incomplete_flag and not has_more_pages
        except GitHubClientError:
            search_complete = False

        pr_reasons, pr_urls = self._evaluate_pr_search(
            search_items,
            ref_re,
            closing_re,
        )
        reasons.extend(pr_reasons)
        for u in pr_urls:
            _add_url(u)

        if search_complete:
            checks_completed.append("pr_search")
        else:
            reasons.append("incomplete_pr_search")

        if _has_blocker():
            return _build_result()

        # ── Check 4: policy (cached per repo) ────────────────────────────────
        policy_outcome = self._check_policy(repo_clean)
        reasons.extend(policy_outcome.reasons)
        for u in policy_outcome.evidence_urls:
            _add_url(u)
        limitations.extend(policy_outcome.limitations)
        if policy_outcome.completed:
            checks_completed.append("policy")
        else:
            reasons.append("incomplete_policy")

        return _build_result()

    # ── Per-check evaluators ─────────────────────────────────────────────────

    def _issue_has_required_fields(self, issue_data: dict[str, Any]) -> bool:
        state = issue_data.get("state")
        if not isinstance(state, str) or not state.strip():
            return False
        if not isinstance(issue_data.get("locked"), bool):
            return False
        if not isinstance(issue_data.get("assignees"), list):
            return False
        comments = issue_data.get("comments")
        if not isinstance(comments, int) or isinstance(comments, bool) or comments < 0:
            return False
        if not isinstance(issue_data.get("title"), str):
            return False
        return True

    def _evaluate_issue(self, issue_data: dict[str, Any]) -> list[str]:
        reasons: list[str] = []

        # Blocking checks
        if issue_data.get("pull_request") is not None:
            reasons.append("not_an_issue")
        state = issue_data.get("state")
        if isinstance(state, str) and state.strip() and state.strip().lower() != "open":
            reasons.append("closed")
        if isinstance(issue_data.get("locked"), bool) and issue_data["locked"]:
            reasons.append("locked")
        assignees = issue_data.get("assignees")
        if isinstance(assignees, list) and len(assignees) > 0:
            reasons.append("assigned")

        if reasons:
            return reasons

        # Uncertain checks
        title = str(issue_data.get("title") or "")
        body = str(issue_data.get("body") or "")
        body_clean = _strip_quotes_and_code(body)
        body_for_triage = _strip_quotes_and_code(body, unwrap_inline_code=True)
        raw_labels = issue_data.get("labels") or []
        norm_labels = [
            _normalize_label(lbl["name"])
            for lbl in raw_labels
            if isinstance(lbl, dict) and isinstance(lbl.get("name"), str)
        ]

        # needs_triage_or_design
        if (
            any(_TRIAGE_LABEL_RE.search(lbl) for lbl in norm_labels)
            or _TRIAGE_TITLE_RE.search(title) is not None
            or _has_triage_body_signal(body_for_triage)
        ):
            reasons.append("needs_triage_or_design")

        # umbrella_issue
        sub_issues = issue_data.get("sub_issues_summary")
        has_sub_issues = (
            isinstance(sub_issues, dict)
            and isinstance(sub_issues.get("total"), int)
            and sub_issues["total"] > 0
        )
        umbrella_in_title_or_labels = (
            _UMBRELLA_TERM_RE.search(title) is not None
            or any(_UMBRELLA_TERM_RE.search(lbl) for lbl in norm_labels)
        )
        umbrella_in_body_line = any(
            _UMBRELLA_TERM_RE.search(line) and _ANY_ISSUE_REF_RE.search(line)
            for line in body_clean.splitlines()
        )
        if has_sub_issues or umbrella_in_title_or_labels or umbrella_in_body_line:
            reasons.append("umbrella_issue")

        # reporter_may_own
        if _has_reporter_may_own(body):
            reasons.append("reporter_may_own")

        return reasons

    def _extract_source_repo(self, src_issue: dict[str, Any]) -> str | None:
        repo_obj = src_issue.get("repository")
        if isinstance(repo_obj, dict) and isinstance(repo_obj.get("full_name"), str):
            return repo_obj["full_name"]

        repo_url = src_issue.get("repository_url")
        if isinstance(repo_url, str) and "/repos/" in repo_url:
            tail = repo_url.split("/repos/", 1)[1].strip("/")
            parts = tail.split("/")
            if len(parts) >= 2:
                return f"{parts[0]}/{parts[1]}"

        html_url = src_issue.get("html_url")
        if is_github_web_url(html_url):
            parts = urlsplit(html_url).path.strip("/").split("/")
            if len(parts) >= 2:
                return f"{parts[0]}/{parts[1]}"

        return None

    def _classify_pr(
        self,
        pr_obj: dict[str, Any],
        closing_re: re.Pattern[str],
    ) -> str | None:
        state = str(pr_obj.get("state") or "").lower()
        title = str(pr_obj.get("title") or "")
        body = str(pr_obj.get("body") or "")
        has_closing = (
            closing_re.search(title) is not None
            or closing_re.search(body) is not None
        )

        if state == "open":
            return "competing_pr" if has_closing else "possible_competing_pr"
        # Closed or merged
        return "closed_pr" if has_closing else None

    def _evaluate_timeline(
        self,
        events: tuple[dict[str, Any], ...],
        repo: str,
        number: int,
        closing_re: re.Pattern[str],
    ) -> tuple[list[str], list[str], bool, list[str]]:
        reasons: list[str] = []
        urls: list[str] = []
        tl_limitations: list[str] = []
        data_complete = True
        human_comment_count = 0
        repo_lower = repo.lower()

        connected_counts: dict[Any, int] = {}
        # Per-user latest claim: login -> (kind: "strong"|"weak", created_at, html_url)
        user_claims: dict[str, tuple[str, datetime | None, str | None]] = {}

        for idx, ev in enumerate(events):
            ev_type = ev.get("event")

            if ev_type == "cross-referenced":
                source = ev.get("source")
                src_issue = source.get("issue") if isinstance(source, dict) else None
                if not isinstance(src_issue, dict):
                    data_complete = False
                    continue
                src_repo = self._extract_source_repo(src_issue)
                if not src_repo:
                    data_complete = False
                    continue
                if src_repo.lower() != repo_lower:
                    continue

                is_pr = src_issue.get("pull_request") is not None
                if is_pr:
                    pr_reason = self._classify_pr(src_issue, closing_re)
                    if pr_reason is not None:
                        reasons.append(pr_reason)
                        if is_github_web_url(src_issue.get("html_url")):
                            urls.append(src_issue["html_url"])
                else:
                    if src_issue.get("number") == number:
                        continue
                    if str(src_issue.get("state") or "").lower() == "open":
                        reasons.append("related_issue")
                        if is_github_web_url(src_issue.get("html_url")):
                            urls.append(src_issue["html_url"])

            elif ev_type == "connected":
                key = self._connection_key(ev)
                connected_counts[key] = connected_counts.get(key, 0) + 1

            elif ev_type == "disconnected":
                key = self._connection_key(ev)
                connected_counts[key] = max(0, connected_counts.get(key, 0) - 1)

            elif ev_type == "parent_issue_added":
                reasons.append("related_issue")
                parent_issue = ev.get("parent_issue")
                if isinstance(parent_issue, dict) and is_github_web_url(
                    parent_issue.get("html_url")
                ):
                    urls.append(parent_issue["html_url"])
                elif is_github_web_url(ev.get("html_url")):
                    urls.append(ev["html_url"])

            elif ev_type == "commented":
                user = ev.get("user") or ev.get("actor")
                if _is_bot_user(user):
                    continue
                human_comment_count += 1
                login = (
                    str(user.get("login")).lower()
                    if isinstance(user, dict) and user.get("login")
                    else f"__anon_{idx}"
                )
                body = str(ev.get("body") or "")
                kind = _classify_comment_claim(body)
                if kind == "withdraw":
                    user_claims.pop(login, None)
                elif kind == "strong":
                    created_dt = _parse_iso_utc(ev.get("created_at"))
                    html_url = ev.get("html_url") if is_github_web_url(ev.get("html_url")) else None
                    user_claims[login] = ("strong", created_dt, html_url)
                elif kind == "weak":
                    existing = user_claims.get(login)
                    # Do not downgrade an existing strong claim to weak
                    if existing is None or existing[0] != "strong":
                        created_dt = _parse_iso_utc(ev.get("created_at"))
                        html_url = (
                            ev.get("html_url")
                            if is_github_web_url(ev.get("html_url"))
                            else None
                        )
                        user_claims[login] = ("weak", created_dt, html_url)

        if any(count > 0 for count in connected_counts.values()):
            reasons.append("possible_competing_pr")

        now_utc = self._client.now_utc()
        for kind, created_dt, html_url in user_claims.values():
            if kind == "strong":
                if created_dt is not None and (now_utc - created_dt) <= timedelta(
                    days=ACTIVE_CLAIM_DAYS
                ):
                    reasons.append("active_claim")
                else:
                    reasons.append("possible_claim")
            else:
                reasons.append("possible_claim")
            if html_url:
                urls.append(html_url)

        if human_comment_count > 0 and not user_claims:
            tl_limitations.append(
                f"{human_comment_count} comment(s) by people; no claim detected, read them before starting."
            )

        return reasons, urls, data_complete, tl_limitations

    def _connection_key(self, ev: dict[str, Any]) -> Any:
        for field in ("subject", "source"):
            obj = ev.get(field)
            if isinstance(obj, dict):
                if "id" in obj:
                    return (field, obj["id"])
                if "url" in obj:
                    return (field, obj["url"])
        return None

    def _evaluate_pr_search(
        self,
        items: list[dict[str, Any]],
        ref_re: re.Pattern[str],
        closing_re: re.Pattern[str],
    ) -> tuple[list[str], list[str]]:
        reasons: list[str] = []
        urls: list[str] = []

        for item in items:
            title = str(item.get("title") or "")
            body = str(item.get("body") or "")
            if ref_re.search(title) is None and ref_re.search(body) is None:
                continue

            pr_reason = self._classify_pr(item, closing_re)
            if pr_reason is not None:
                reasons.append(pr_reason)
                if is_github_web_url(item.get("html_url")):
                    urls.append(item["html_url"])

        return reasons, urls

    def _check_policy(self, repo: str) -> _PolicyOutcome:
        cache_key = repo.lower()
        cached = self._policy_cache.get(cache_key)
        if cached is not None:
            return cached

        reasons: list[str] = []
        evidence_urls: list[str] = []
        limitations: list[str] = [POLICY_SCOPE_LIMITATION]
        completed = True

        try:
            profile = self._client.get_json(
                f"{API_BASE}/repos/{repo}/community/profile"
            )
            if not isinstance(profile, dict) or not isinstance(
                profile.get("files"), dict
            ):
                raise InvalidResponseError("invalid community profile shape")
        except GitHubClientError:
            outcome = _PolicyOutcome(
                reasons=(),
                evidence_urls=(),
                limitations=tuple(limitations),
                completed=False,
            )
            self._policy_cache[cache_key] = outcome
            return outcome

        files = profile["files"]
        for file_key in ("contributing", "readme"):
            entry = files.get(file_key)
            if entry is None:
                limitations.append(
                    f"No {file_key.upper()} file reported in community profile."
                )
                continue
            if not isinstance(entry, dict) or not isinstance(entry.get("url"), str):
                completed = False
                continue

            file_api_url = entry["url"]
            entry_html_url = entry.get("html_url")

            try:
                file_data = self._client.get_json(file_api_url)
            except NotFoundError:
                limitations.append(f"{file_key.upper()} file returned 404.")
                continue
            except GitHubClientError:
                completed = False
                continue

            text, ok = _decode_policy_file(file_data)
            if not ok or text is None:
                limitations.append(
                    f"{file_key.upper()} exceeded 100 KB or could not be decoded."
                )
                completed = False
                continue

            has_conflict, has_restriction, has_disclosure = _analyze_policy_text(
                text, file_kind=file_key
            )
            file_html_url = (
                file_data.get("html_url")
                if isinstance(file_data, dict) and is_github_web_url(file_data.get("html_url"))
                else (entry_html_url if is_github_web_url(entry_html_url) else None)
            )
            if has_conflict:
                reasons.append("policy_conflict")
                if file_html_url:
                    evidence_urls.append(file_html_url)
            if has_restriction:
                reasons.append("policy_restriction")
                if file_html_url:
                    evidence_urls.append(file_html_url)
            if has_disclosure and not has_conflict and not has_restriction:
                limitations.append(
                    f"{file_key.upper()} mentions AI disclosure requirements; review before submitting."
                )
            if file_key == "contributing" and _asks_to_claim_before_starting(text):
                limitations.append(CLAIM_FIRST_LIMITATION)

        outcome = _PolicyOutcome(
            reasons=_dedupe(reasons),
            evidence_urls=_dedupe(evidence_urls),
            limitations=_dedupe(limitations),
            completed=completed,
        )
        self._policy_cache[cache_key] = outcome
        return outcome
