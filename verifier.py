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


def _is_github_web_url(url: Any) -> bool:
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


class GitHubClient:
    """Serial, budgeted, rate-limit-aware read-only GitHub API client."""

    def __init__(
        self,
        headers: dict[str, str] | None = None,
        max_requests: int = 150,
        http_get: Callable[..., Any] | None = None,
        sleep: Callable[[float], Any] | None = None,
        now: Callable[[], datetime | float] | None = None,
    ) -> None:
        if max_requests < 0:
            raise ValueError("max_requests must be non-negative")
        self._headers: dict[str, str] = dict(headers) if headers else {}
        self.max_requests: int = max_requests
        self._http_get: Callable[..., Any] = http_get or requests.get
        self._sleep: Callable[[float], Any] = sleep or time.sleep
        self._now: Callable[[], datetime | float] = now or (lambda: datetime.now(timezone.utc))

        self.requests_made: int = 0
        self.total_sleep_seconds: float = 0.0
        self.stopped: bool = False
        self.stop_reason: str | None = None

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

    def _compute_rate_limit_wait(self, resp: Any, rate_limit_retries: int) -> float:
        headers = getattr(resp, "headers", None)
        retry_after = _get_header(headers, "Retry-After")
        if retry_after is not None:
            raw = retry_after.strip()
            try:
                return max(0.0, float(raw))
            except ValueError:
                try:
                    dt = parsedate_to_datetime(raw)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    return max(0.0, dt.timestamp() - self._now_timestamp())
                except (TypeError, ValueError):
                    pass

        remaining = _get_header(headers, "x-ratelimit-remaining")
        reset_hdr = _get_header(headers, "x-ratelimit-reset")
        if remaining is not None and remaining.strip() == "0" and reset_hdr is not None:
            try:
                reset_ts = float(reset_hdr.strip())
                return max(0.0, reset_ts - self._now_timestamp())
            except ValueError:
                pass

        return float(60 * (2 ** rate_limit_retries))

    def _request_json_with_headers(
        self,
        url: str,
        params: dict[str, Any] | None = None,
    ) -> tuple[Any, Any]:
        if not _is_github_api_url(url):
            raise InvalidURLError("refused non-GitHub API URL")

        transient_retries = 0
        rate_limit_retries = 0

        while True:
            if self.stopped:
                raise ClientStoppedError(self.stop_reason or "client stopped")
            if self.requests_made >= self.max_requests:
                raise BudgetExhaustedError(
                    f"request budget exhausted ({self.max_requests})"
                )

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
                wait = self._compute_rate_limit_wait(resp, rate_limit_retries)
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

            return data, getattr(resp, "headers", None)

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
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_QUOTE_LINE_RE = re.compile(r"(?m)^[ \t]*>.*$")
_UNCHECKED_BOX_RE = re.compile(r"(?m)^[ \t]*[-*+][ \t]*\[[ \t]\].*$")


def _strip_quotes_and_code(text: str) -> str:
    if not text:
        return ""
    cleaned = _HTML_COMMENT_RE.sub(" ", text)
    cleaned = _FENCED_CODE_RE.sub(" ", cleaned)
    cleaned = _QUOTE_LINE_RE.sub(" ", cleaned)
    cleaned = _INLINE_CODE_RE.sub(" ", cleaned)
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
    r"\b(?:needs discussion|needs design|design decision)\b",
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
    re.compile(r"^\s*/(?:take|assign)\b", re.IGNORECASE),
)

_FIRST_PERSON_RE = re.compile(r"\b(?:i|i['’]m|i['’]d|i['’]ll|i['’]ve|me|myself)\b", re.IGNORECASE)

_BROAD_CLAIM_WORDING_PATTERNS = (
    re.compile(r"\bwork(?:ing)?\s+on\b", re.IGNORECASE),
    re.compile(r"\btake\s+(?:this|it|over)\b", re.IGNORECASE),
    re.compile(r"\bpick\s+(?:this|it)\s+up\b|\bpick\s+up\s+(?:this|it)\b", re.IGNORECASE),
    re.compile(r"\bclaim(?:ing|ed)?\b", re.IGNORECASE),
    re.compile(r"\bassign(?:ed|ing)?\b", re.IGNORECASE),
    re.compile(r"\bgive\s+(?:this|it)\s+a\s+(?:try|shot|go)\b", re.IGNORECASE),
    re.compile(
        r"\b(?:submit|open|send|create|put\s+up)\s+(?:a\s+)?(?:pr|pull\s+request|fix|patch)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bi\s+can\s+help\b", re.IGNORECASE),
)

_IMPLICIT_FIRST_PERSON_CLAIM_PATTERNS = (
    re.compile(r"^\s*working\s+on\s+(?:this|it|(?:a|the)\s+fix)\b", re.IGNORECASE),
    re.compile(
        r"^\s*(?:willing|happy)\s+to\s+(?:submit|open|send|create|work\s+on)\s+"
        r"(?:a\s+)?(?:pr|pull\s+request|fix|patch|this)\b",
        re.IGNORECASE,
    ),
)

_WITHDRAWAL_PATTERNS = (
    re.compile(r"\bno\s+longer\s+working\s+on\b", re.IGNORECASE),
    re.compile(
        r"\b(?:i\s+)?(?:can['’]t|cannot|won['’]t\s+be\s+able\s+to|unable\s+to)\s+"
        r"(?:continue|work\s+on|finish|take)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bfeel\s+free\s+to\s+take\s+(?:this|it|over)\b", re.IGNORECASE),
    re.compile(r"\b(?:i['’]m\s+|i\s+am\s+)?not\s+working\s+on\s+(?:this|it|(?:a|the)\s+fix)\b", re.IGNORECASE),
    re.compile(r"^\s*/unassign\b", re.IGNORECASE),
)

_CLAUSE_NEGATION_RE = re.compile(
    r"\b(?:not|never|no\s+longer|don['’]t|do\s+not|won['’]t|will\s+not|cannot|can['’]t|unable\s+to|unassign)\b",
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
        elif _FIRST_PERSON_RE.search(sentence) is not None:
            for pat in _BROAD_CLAIM_WORDING_PATTERNS:
                for match in pat.finditer(sentence):
                    if not _is_negated_in_clause(sentence, match.start()):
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
_MD_HEADING_RE = re.compile(r"^\s*#{1,6}\s+(.*)$")
_MD_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.*)$")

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
_BAN_RE = re.compile(
    r"(?:\b(?:do\s+not|don['’]t|must\s+not|cannot|can['’]t|will\s+not|won['’]t|may\s+not|never)\s+"
    r"(?:accept|allow|permit|merge|submit|open|use|post|send|contain|include|"
    r"be\s+(?:written|generated|created|authored|produced|submitted|opened|merged|accepted))\b"
    r"|\b(?:not\s+accepted|not\s+allowed|not\s+permitted|not\s+welcome|"
    r"strictly\s+prohibited|prohibited|banned|forbidden|disallowed|rejected|"
    r"automatically\s+closed|will\s+be\s+closed)\b"
    r"|\bno\s+(?:ai|a\.i\.|llm|llms|generative\s+ai|ai[- ]generated|ai[- ]assisted|ai[- ]written|llm[- ]generated)\b"
    r"|\b(?:ban|bans|banning|forbid|forbids|prohibit|prohibits|reject|rejects)\b)",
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
_DISCLOSURE_RE = re.compile(
    r"\b(?:disclose|disclosed|disclosure|declare|declared|declaration|indicate|mention|state|note|label|tag)\b",
    re.IGNORECASE,
)

# Direct bans on AI-made contributions (eligible for policy_conflict when unconditional)
_AI_MADE_ADJ = r"(?:ai|a\.i\.|llm|llms|generative\s+ai)[- ](?:generated|assisted|written|created|authored|produced)"
_AI_NOUN = r"(?:ai|a\.i\.|llm|llms|large\s+language\s+models?|generative\s+ai|gen\s*ai|chatgpt|copilot|claude|coding\s+agents?|ai\s+tools?|ai\s+agents?)"
_WORK_NOUN = r"(?:contributions?|pull\s+requests?|prs?|patches?|code|submissions?|commits?|issues?|work|changes|content)"
_GENERATED_BY_AI = rf"(?:that\s+(?:are|were)\s+)?(?:generated|written|created|authored|produced|made)\s+(?:by|with|using)\s+(?:an?\s+)?{_AI_NOUN}"

_DIRECT_AI_CONTRIB_BAN_PATTERNS = (
    # "We do not accept/allow/merge/submit AI-generated/AI-assisted work"
    # or "We do not accept pull requests that are generated by AI"
    re.compile(
        rf"\b(?:do\s+not|don['’]t|must\s+not|cannot|can['’]t|will\s+not|won['’]t|may\s+not|never)\s+"
        rf"(?:accept|allow|permit|merge|submit|open|contain|include)\s+"
        rf"(?:any\s+)?(?:{_AI_MADE_ADJ}(?:\s+or\s+{_AI_MADE_ADJ})?\s+{_WORK_NOUN}"
        rf"|{_WORK_NOUN}\s+{_GENERATED_BY_AI})\b",
        re.IGNORECASE,
    ),
    # "We ban/forbid/prohibit/reject AI-generated contributions"
    re.compile(
        rf"\b(?:ban|bans|forbid|forbids|prohibit|prohibits|reject|rejects)\s+"
        rf"(?:any\s+)?(?:{_AI_MADE_ADJ}(?:\s+or\s+{_AI_MADE_ADJ})?\s+{_WORK_NOUN}"
        rf"|{_WORK_NOUN}\s+{_GENERATED_BY_AI})\b",
        re.IGNORECASE,
    ),
    # "AI-generated contributions / PRs generated by AI are prohibited / not accepted / closed"
    re.compile(
        rf"\b(?:{_AI_MADE_ADJ}(?:\s+or\s+{_AI_MADE_ADJ})?\s+{_WORK_NOUN}"
        rf"|{_WORK_NOUN}\s+{_GENERATED_BY_AI})\s+"
        rf"(?:(?:are|is)\s+(?:strictly\s+)?(?:not\s+accepted|not\s+allowed|not\s+permitted|not\s+welcome|prohibited|banned|forbidden|disallowed|rejected|automatically\s+closed)"
        rf"|will\s+be\s+(?:closed|rejected))\b",
        re.IGNORECASE,
    ),
    # "Code/PRs must not be generated/written by AI"
    re.compile(
        rf"\b{_WORK_NOUN}\s+(?:must\s+not|cannot|can['’]t|may\s+not|should\s+not)\s+"
        rf"be\s+(?:generated|written|created|authored|produced)\s+(?:by|with|using)\s+(?:an?\s+)?{_AI_NOUN}\b",
        re.IGNORECASE,
    ),
    # "No AI-generated ..." or "No AI contributions/PRs/code"
    re.compile(
        rf"\bno\s+(?:{_AI_MADE_ADJ}|{_AI_NOUN}\s+{_WORK_NOUN})\b",
        re.IGNORECASE,
    ),
    # "Don't / Do not / Must not use AI/LLMs to write/generate ..."
    re.compile(
        rf"\b(?:do\s+not|don['’]t|must\s+not|cannot|can['’]t|never)\s+use\s+"
        rf"(?:an?\s+)?{_AI_NOUN}\s+to\s+(?:write|generate|create|author|produce|submit|open)\b",
        re.IGNORECASE,
    ),
)


def _split_policy_sentences(text: str) -> list[str]:
    """Join wrapped lines within paragraphs/list items, then split into sentences."""
    cleaned = _HTML_COMMENT_RE.sub(" ", text)
    cleaned = _FENCED_CODE_RE.sub(" ", cleaned)

    blocks: list[str] = []
    current: list[str] = []

    def _flush() -> None:
        if current:
            blocks.append(" ".join(current))
            current.clear()

    for raw_line in cleaned.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            _flush()
            continue

        heading_m = _MD_HEADING_RE.match(raw_line)
        if heading_m is not None:
            _flush()
            blocks.append(heading_m.group(1).strip())
            continue

        list_m = _MD_LIST_ITEM_RE.match(raw_line)
        if list_m is not None:
            _flush()
            current.append(list_m.group(1).strip())
            continue

        current.append(stripped)

    _flush()

    sentences: list[str] = []
    for block in blocks:
        for part in _SENTENCE_SPLIT_RE.split(block):
            s = re.sub(r"\s+", " ", part).strip()
            if s:
                sentences.append(s)
    return sentences


def _analyze_policy_text(text: str) -> tuple[bool, bool, bool]:
    """Return (has_conflict, has_restriction, has_disclosure_only)."""
    has_conflict = False
    has_restriction = False
    has_disclosure = False

    for sentence in _split_policy_sentences(text):
        if not _AI_TERM_RE.search(sentence):
            continue

        if _BAN_RE.search(sentence) and not _NEGATED_BAN_RE.search(sentence):
            if _CONDITION_RE.search(sentence):
                has_restriction = True
            elif any(pat.search(sentence) is not None for pat in _DIRECT_AI_CONTRIB_BAN_PATTERNS):
                has_conflict = True
            else:
                has_restriction = True
        elif _CONTRIB_TERM_RE.search(sentence) and _DISCLOSURE_RE.search(sentence):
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
            if _is_github_web_url(url):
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

        tl_reasons, tl_urls, tl_data_complete = self._evaluate_timeline(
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
            or _TRIAGE_BODY_RE.search(body_clean) is not None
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
        if _is_github_web_url(html_url):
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
    ) -> tuple[list[str], list[str], bool]:
        reasons: list[str] = []
        urls: list[str] = []
        data_complete = True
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
                        if _is_github_web_url(src_issue.get("html_url")):
                            urls.append(src_issue["html_url"])
                else:
                    if src_issue.get("number") == number:
                        continue
                    if str(src_issue.get("state") or "").lower() == "open":
                        reasons.append("related_issue")
                        if _is_github_web_url(src_issue.get("html_url")):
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
                if isinstance(parent_issue, dict) and _is_github_web_url(
                    parent_issue.get("html_url")
                ):
                    urls.append(parent_issue["html_url"])
                elif _is_github_web_url(ev.get("html_url")):
                    urls.append(ev["html_url"])

            elif ev_type == "commented":
                user = ev.get("user") or ev.get("actor")
                if _is_bot_user(user):
                    continue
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
                    html_url = ev.get("html_url") if _is_github_web_url(ev.get("html_url")) else None
                    user_claims[login] = ("strong", created_dt, html_url)
                elif kind == "weak":
                    existing = user_claims.get(login)
                    # Do not downgrade an existing strong claim to weak
                    if existing is None or existing[0] != "strong":
                        created_dt = _parse_iso_utc(ev.get("created_at"))
                        html_url = (
                            ev.get("html_url")
                            if _is_github_web_url(ev.get("html_url"))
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

        return reasons, urls, data_complete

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
                if _is_github_web_url(item.get("html_url")):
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

            has_conflict, has_restriction, has_disclosure = _analyze_policy_text(text)
            file_html_url = (
                file_data.get("html_url")
                if isinstance(file_data, dict) and _is_github_web_url(file_data.get("html_url"))
                else (entry_html_url if _is_github_web_url(entry_html_url) else None)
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

        outcome = _PolicyOutcome(
            reasons=_dedupe(reasons),
            evidence_urls=_dedupe(evidence_urls),
            limitations=_dedupe(limitations),
            completed=completed,
        )
        self._policy_cache[cache_key] = outcome
        return outcome
