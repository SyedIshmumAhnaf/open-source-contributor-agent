"""
OSS Issue Finder
Runs every Thursday at 10pm BDT via GitHub Actions.
Searches GitHub for beginner-friendly issues matched to your stack,
scores them by complexity, and emails a digest via Resend.
"""

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import html as html_lib
import os
import re
import sys
import time
import requests
import yaml

from verifier import (
    BudgetExhaustedError,
    ClientStoppedError,
    GitHubClient,
    GitHubClientError,
    InvalidResponseError,
    SearchPacer,
    VerificationResult,
    Verifier,
    is_github_web_url,
)

# ─── Config ──────────────────────────────────────────────────────────────────

def require_env(names: list[str]) -> None:
    """Exit non-zero if any required environment variables are missing or empty."""
    missing = [name for name in names if not (os.environ.get(name) or "").strip()]
    if missing:
        print(
            f"Missing required environment variable(s): {', '.join(missing)}",
            file=sys.stderr,
        )
        sys.exit(1)

# Fallback used if skills.yaml is missing, malformed, or disables every
# language — the scheduled run must never crash because of a config problem.
DEFAULT_LANGUAGES = ["python", "javascript"]

DEFAULT_VERIFICATION = {
    "enabled": True,
    "max_candidates": 40,
    "max_requests": 300,
    "shortlist_size": 5,
    "max_per_repo": 3,
    "include_uncertain": False,
}

VALID_LEVELS = ("beginner", "intermediate", "advanced")


def _invalid(path: str, reason: str) -> dict:
    print(f"  ⚠ skills.yaml: {reason}, falling back to {DEFAULT_LANGUAGES}", flush=True)
    return {
        "languages": DEFAULT_LANGUAGES,
        "language_weights": {},
        "language_levels": {},
        "keywords_positive": [],
        "keywords_negative": [],
        "avoid_docs_only": False,
        "verification": dict(DEFAULT_VERIFICATION),
    }


def _parse_verification(raw_verification) -> dict:
    cfg = dict(DEFAULT_VERIFICATION)
    if raw_verification is None:
        return cfg
    if not isinstance(raw_verification, dict):
        print(
            "  ⚠ skills.yaml: 'verification' must be a mapping, using defaults",
            flush=True,
        )
        return cfg

    for bool_key in ("enabled", "include_uncertain"):
        if bool_key in raw_verification:
            val = raw_verification[bool_key]
            if isinstance(val, bool):
                cfg[bool_key] = val
            else:
                print(
                    f"  ⚠ skills.yaml: verification.{bool_key} must be a boolean, "
                    f"using default {DEFAULT_VERIFICATION[bool_key]}",
                    flush=True,
                )

    int_bounds = {
        "max_candidates": (1, 40),
        "max_requests": (1, 300),
        "shortlist_size": (1, 5),
        "max_per_repo": (1, 5),
    }
    for int_key, (lo, hi) in int_bounds.items():
        if int_key in raw_verification:
            val = raw_verification[int_key]
            if isinstance(val, int) and not isinstance(val, bool) and lo <= val <= hi:
                cfg[int_key] = val
            else:
                print(
                    f"  ⚠ skills.yaml: verification.{int_key} must be an integer "
                    f"between {lo} and {hi}, using default {DEFAULT_VERIFICATION[int_key]}",
                    flush=True,
                )

    return cfg


def _is_str_list(value) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


def load_skills(path: str = "skills.yaml") -> dict:
    """
    Load language selection + scoring preferences from skills.yaml.

    Returns a dict with:
      languages:         list of language keys to search
      language_weights:  {lang: weight}, default 1.0 (neutral)
      language_levels:   {lang: level}, default "intermediate"
      keywords_positive: list of str, default []
      keywords_negative: list of str, default []
      avoid_docs_only:   bool, default False
      verification:      dict of validated verification settings (enabled by default)

    Falls back to DEFAULT_LANGUAGES with neutral/empty everything else on
    any parse error, missing file, invalid field type/shape, or empty
    language list. The scheduled run must never crash because of a config
    mistake — invalid shapes are rejected, not coerced.
    """
    try:
        with open(path, "r") as f:
            raw = yaml.safe_load(f)
    except Exception as e:
        return _invalid(path, f"failed to read/parse file ({e})")

    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        return _invalid(path, "root config must be a mapping")

    languages_cfg = raw.get("languages")
    if languages_cfg is None:
        languages_cfg = {}
    if not isinstance(languages_cfg, dict):
        return _invalid(path, "'languages' must be a mapping")

    languages, weights, levels = [], {}, {}
    for lang, cfg in languages_cfg.items():
        if cfg is None:
            cfg = {}
        if not isinstance(cfg, dict):
            return _invalid(path, f"languages.{lang} must be a mapping")

        if "search" in cfg:
            if not isinstance(cfg["search"], bool):
                return _invalid(path, f"languages.{lang}.search must be a boolean")
            search = cfg["search"]
        else:
            search = True
        if search:
            languages.append(lang)

        if "weight" in cfg:
            weight = cfg["weight"]
            if isinstance(weight, bool) or not isinstance(weight, (int, float)):
                return _invalid(path, f"languages.{lang}.weight must be a number")
            weights[lang] = float(weight)

        if "level" in cfg:
            if cfg["level"] not in VALID_LEVELS:
                return _invalid(
                    path, f"languages.{lang}.level must be one of {VALID_LEVELS}"
                )
            levels[lang] = cfg["level"]
        else:
            levels[lang] = "intermediate"

    if not languages:
        return _invalid(path, "no languages enabled for search")

    keywords_cfg = raw.get("keywords")
    if keywords_cfg is None:
        keywords_cfg = {}
    if not isinstance(keywords_cfg, dict):
        return _invalid(path, "'keywords' must be a mapping")

    positive = keywords_cfg.get("positive")
    if positive is None:
        positive = []
    elif not _is_str_list(positive):
        return _invalid(path, "keywords.positive must be a list of strings")

    negative = keywords_cfg.get("negative")
    if negative is None:
        negative = []
    elif not _is_str_list(negative):
        return _invalid(path, "keywords.negative must be a list of strings")

    preferences_cfg = raw.get("preferences")
    if preferences_cfg is None:
        preferences_cfg = {}
    if not isinstance(preferences_cfg, dict):
        return _invalid(path, "'preferences' must be a mapping")

    avoid_docs_only = preferences_cfg.get("avoid_docs_only", False)
    if not isinstance(avoid_docs_only, bool):
        return _invalid(path, "preferences.avoid_docs_only must be a boolean")

    verification = _parse_verification(raw.get("verification"))

    return {
        "languages": languages,
        "language_weights": weights,
        "language_levels": levels,
        "keywords_positive": positive,
        "keywords_negative": negative,
        "avoid_docs_only": avoid_docs_only,
        "verification": verification,
    }


_skills = load_skills()

# Your languages — driven by skills.yaml (languages.<lang>.search)
LANGUAGES         = _skills["languages"]
LANGUAGE_WEIGHTS  = _skills["language_weights"]
LANGUAGE_LEVELS   = _skills["language_levels"]
KEYWORDS_POSITIVE = [k.lower() for k in _skills["keywords_positive"]]
KEYWORDS_NEGATIVE = [k.lower() for k in _skills["keywords_negative"]]
AVOID_DOCS_ONLY   = _skills["avoid_docs_only"]
VERIFICATION      = _skills["verification"]

# Label tiers — used for SCORING only (tier inference from returned issue labels)
#
# BEGINNER_LABELS: strong intent signal → score boosted
# GENERAL_LABELS:  weaker signal → score penalized
BEGINNER_LABELS = [
    "good first issue",
    "good-first-issue",
    "beginner",
    "easy",
    "starter",
    "first-timers-only",
]
GENERAL_LABELS = [
    "help wanted",
]

# Fast lookup set for tier inference — derived from BEGINNER_LABELS, not hand-maintained
BEGINNER_LABELS_SET = {l.lower() for l in BEGINNER_LABELS}

# SEARCH_LABELS — used for QUERYING only (one query per language per label)
#
# Deliberately kept to 2 high-signal labels:
#   "good first issue" covers ~90% of repos using beginner labels
#   "help wanted"      catches repos that skip the beginner label entirely
#
# Why not OR-combine all labels into one query?
# GitHub's Search API does NOT support parenthesized OR grouping for label:
# filters. The syntax (label:"x" OR label:"y") silently returns 0 results
# because GitHub treats the parentheses as literal search characters.
# Separate queries per label is the only reliable approach.
#
# One query per (language, label) pair (len(LANGUAGES) × len(SEARCH_LABELS)).
SEARCH_LABELS = [
    "good first issue",
    "help wanted",
]

# Only surface issues created within this window (reduces stale results)
RECENCY_DAYS = 90

# Repo quality floor
MIN_STARS = 200

# Issues with more than this many comments are usually contested/complex
MAX_COMMENTS = 15

# Discovery client request cap
DISCOVERY_MAX_REQUESTS = 400

# Resend HTTP timeout (connect, read)
EMAIL_TIMEOUT = (5, 20)


def github_headers() -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = (os.environ.get("GITHUB_TOKEN") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


# ─── GitHub API ───────────────────────────────────────────────────────────────


def _make_discovery_client(search_pacer: SearchPacer | None = None) -> GitHubClient:
    return GitHubClient(
        headers=github_headers(),
        max_requests=DISCOVERY_MAX_REQUESTS,
        http_get=requests.get,
        sleep=time.sleep,
        search_pacer=search_pacer,
    )


def _search_issues_page(
    language: str,
    label: str,
    since_date: str,
    client: GitHubClient | None = None,
) -> tuple[list[dict], bool]:
    api_client = client if client is not None else _make_discovery_client()
    query = (
        f'label:"{label}" language:{language} '
        f'state:open is:issue no:assignee '
        f'created:>{since_date}'
    )
    params = {"q": query, "sort": "created", "order": "desc", "per_page": 100}
    data = api_client.get_json("https://api.github.com/search/issues", params=params)
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise InvalidResponseError("invalid search response shape")
    return data["items"], bool(data.get("incomplete_results"))


def search_issues(
    language: str,
    label: str,
    since_date: str,
    client: GitHubClient | None = None,
) -> list[dict]:
    """
    Search GitHub for open, unassigned issues for one language + one label.

    Deliberately one label per call — GitHub's Search API does NOT support
    parenthesized OR grouping for label: filters. The syntax
    (label:"x" OR label:"y") silently returns 0 results because GitHub treats
    the parentheses as literal search characters, not grouping operators.
    """
    items, _ = _search_issues_page(language, label, since_date, client=client)
    return items


def get_repo(
    full_name: str,
    cache: dict,
    client: GitHubClient | None = None,
) -> dict:
    """
    Fetch repo metadata (stars, archived status, language).

    cache is a dict passed in by the caller and mutated here so multiple
    issues from the same repository reuse one lookup.
    """
    if full_name in cache:
        return cache[full_name]
    api_client = client if client is not None else _make_discovery_client()
    data = api_client.get_json(f"https://api.github.com/repos/{full_name}")
    if not isinstance(data, dict):
        raise InvalidResponseError("invalid repo response shape")
    cache[full_name] = data
    return cache[full_name]


# ─── Scoring ─────────────────────────────────────────────────────────────────

_KEYWORD_PATTERN_CACHE: dict = {}


def contains_keyword(text: str, keyword: str) -> bool:
    """
    Boundary-safe keyword/phrase match — avoids false positives from plain
    substring matching (e.g. "cli" matching "client", "api" matching
    "capitalization", "test" matching "latest", "ios" matching "scenarios").

    Single-word keywords match on word boundaries (\\b). Multi-word phrases
    match on phrase boundaries the same way, since \\b already anchors at
    both ends of the phrase.
    """
    pattern = _KEYWORD_PATTERN_CACHE.get(keyword)
    if pattern is None:
        pattern = re.compile(r"\b" + re.escape(keyword) + r"\b")
        _KEYWORD_PATTERN_CACHE[keyword] = pattern
    return pattern.search(text) is not None

def score_body_quality(body: str) -> int:
    """
    Lightweight NLP signal — no external libraries, pure keyword matching.
    Returns a bonus score (0–20) based on how actionable the issue body is.

    Actionable issues tend to include:
      - Reproduction steps ("steps to reproduce", "to reproduce")
      - Expected vs actual behaviour ("expected", "actual", "instead")
      - A clear ask ("fix", "should", "error", "bug", "crash", "fail")
      - Structure markers ("##", "- [ ]") suggesting a well-formatted report
    """
    if not body:
        return 0

    text = body.lower()
    score = 0

    # Reproduction / expected-behaviour markers — strong actionability signal
    repro_keywords = [
        "steps to reproduce", "to reproduce", "how to reproduce",
        "expected behavior", "expected behaviour", "expected result",
        "actual behavior", "actual behaviour", "actual result",
        "reproduce",
    ]
    if any(kw in text for kw in repro_keywords):
        score += 10

    # Fix-oriented keywords — confirms there's a concrete task
    fix_keywords = ["fix", "error", "bug", "crash", "fail", "broken", "issue", "incorrect"]
    if sum(1 for kw in fix_keywords if kw in text) >= 2:
        score += 5

    # Structural formatting — suggests effort went into the report
    if "##" in body or "- [ ]" in body or "```" in body:
        score += 5

    return min(score, 20)  # cap at 20


# Doc-related signal words in a title/label — used only for the conservative
# avoid_docs_only preference below.
DOC_KEYWORDS = ("docs", "documentation", "readme", "typo")

# Technical signal words that exempt an issue from the docs-only penalty even
# if it also mentions docs/readme — e.g. "update API docs with migration
# example and add tests" is real work, not a quick typo fix.
TECHNICAL_SIGNAL_KEYWORDS = (
    "api", "cli", "command line", "migration", "example", "reproducible",
    "steps to reproduce", "validation", "test", "tests", "workflow",
)


def score_issue(issue: dict, repo: dict, label_tier: str, language: str) -> int:
    """
    Score an issue based on complexity + repo health signals.
    Higher = better match for the configured stack and preferences.

    Signals used:
      - label_tier:    "beginner" → +15 bonus, "general" → -10 penalty
      - Body quality:  keyword-based actionability score (+0 to +20)
      - Comment count: 0 is a strong positive (unowned), rising counts taper off
      - Body length:   200–1500 chars (clear enough, not overwhelming)
      - Stars:         signals an active, maintained repo
      - Assignee:      confirmed absent by query, double-checked here
      - Type labels:   bug/enhancement add clarity
      - Language:      skills.yaml weight + comfort level (small nudges)
      - Keywords:      skills.yaml keywords.positive/negative (soft nudges)
      - Docs-only:     conservative penalty, see avoid_docs_only below
    """
    score = 0

    comments    = issue.get("comments", 0)
    body        = (issue.get("body") or "")
    body_len    = len(body)
    stars       = repo.get("stargazers_count", 0)
    label_names = [l["name"].lower() for l in issue.get("labels", [])]
    title       = issue.get("title", "")

    # ── Label tier ───────────────────────────────────────────────────────────
    # Labels are now a scoring modifier, not a hard gate.
    if label_tier == "beginner":
        score += 15
    elif label_tier == "general":
        score -= 10   # help wanted often = complex, unowned work

    # ── Body quality (NLP signals) ────────────────────────────────────────────
    score += score_body_quality(body)

    # ── Comment count ─────────────────────────────────────────────────────────
    # 0 comments is a strong positive signal — usually means no assignment
    # ownership yet. Score tapers off as comment count (and likely
    # contention/complexity) rises.
    if comments == 0:
        score += 18   # unowned, no assignment risk
    elif comments <= 2:
        score += 15   # still acceptable
    elif comments <= 5:
        score += 5    # mixed
    elif comments <= MAX_COMMENTS:
        score -= 5    # increasingly deprioritized
    else:
        score -= 15   # heavily debated = likely underspecified

    # ── Body length ───────────────────────────────────────────────────────────
    if 200 <= body_len <= 1500:
        score += 20
    elif body_len > 1500:
        score += 8
    else:
        score -= 10   # too vague to scope

    # ── Repo star tiers ───────────────────────────────────────────────────────
    if stars >= 2000:
        score += 20
    elif stars >= 1000:
        score += 16
    elif stars >= 500:
        score += 12
    elif stars >= MIN_STARS:
        score += 6
    else:
        score -= 10

    # ── Assignee check ────────────────────────────────────────────────────────
    if issue.get("assignee") is None:
        score += 8

    # ── Type label context ────────────────────────────────────────────────────
    if "bug" in label_names or "enhancement" in label_names:
        score += 5

    # ── Language weight + comfort level (skills.yaml) ─────────────────────────
    # weight is relative to 1.0 = neutral, so it nudges rather than dominates.
    score += round((LANGUAGE_WEIGHTS.get(language, 1.0) - 1.0) * 10)
    score += {"advanced": 4, "intermediate": 2, "beginner": 0}.get(
        LANGUAGE_LEVELS.get(language, "intermediate"), 0
    )

    # ── Keyword scoring (skills.yaml keywords.positive/negative) ─────────────
    # Soft ranking modifiers only — matches never exclude an issue.
    text = f"{title} {body}".lower()
    if any(contains_keyword(text, kw) for kw in KEYWORDS_POSITIVE):
        score += 8
    if any(contains_keyword(text, kw) for kw in KEYWORDS_NEGATIVE):
        score -= 12

    # ── Docs-only preference (skills.yaml preferences.avoid_docs_only) ───────
    # Conservative: only penalizes when there's no code-signal label AND no
    # technical workflow signal (CLI/API/example/migration/test/validation/
    # reproduce/workflow) alongside the docs-related signal. Never excludes.
    if AVOID_DOCS_ONLY:
        title_lower = title.lower()
        has_code_signal_label = "bug" in label_names or "enhancement" in label_names
        looks_doc_related = (
            any(l in ("documentation", "docs") for l in label_names)
            or any(contains_keyword(title_lower, kw) for kw in DOC_KEYWORDS)
        )
        has_technical_signal = any(
            contains_keyword(text, kw) for kw in TECHNICAL_SIGNAL_KEYWORDS
        )
        if looks_doc_related and not has_code_signal_label and not has_technical_signal:
            score -= 20   # soft demotion only — never excluded from the digest

    return score


# ─── Collection & Selection ──────────────────────────────────────────────────


@dataclass(frozen=True)
class DiscoveryResult:
    candidates: list[dict]
    searches_planned: int
    searches_failed: int
    repos_failed: int
    stopped_early: bool = False
    searches_succeeded: int = 0
    searches_incomplete: int = 0
    items_failed: int = 0

    @property
    def scan_state(self) -> str:
        if self.searches_planned > 0 and self.searches_succeeded == 0:
            return "failed"
        if (
            self.searches_failed > 0
            or self.searches_incomplete > 0
            or self.repos_failed > 0
            or self.items_failed > 0
            or self.stopped_early
        ):
            return "partial"
        return "complete"


@dataclass(frozen=True)
class SelectionResult:
    eligible: list[dict]
    uncertain: list[dict]
    checked: int
    eligible_count: int
    uncertain_count: int
    blocked_count: int
    requests_used: int
    stopped_early: bool
    incomplete_count: int = 0
    skipped_count: int = 0
    errors_count: int = 0
    verification_enabled: bool = True
    unverified: list[dict] = field(default_factory=list)


def collect_issues(
    client: GitHubClient | None = None,
    search_pacer: SearchPacer | None = None,
) -> DiscoveryResult:
    """
    Search across LANGUAGES × SEARCH_LABELS in config order, deduplicate,
    filter, and return all scored candidates sorted by descending score.
    """
    api_client = (
        client if client is not None else _make_discovery_client(search_pacer=search_pacer)
    )
    seen: set = set()
    repo_cache: dict = {}
    failed_repos: set[str] = set()
    candidates: list[dict] = []
    searches_failed = 0
    searches_succeeded = 0
    searches_incomplete = 0
    repos_failed = 0
    items_failed = 0
    stopped_early = False

    since_date = (
        datetime.now(timezone.utc) - timedelta(days=RECENCY_DAYS)
    ).strftime("%Y-%m-%d")

    pairs = [(lang, label) for lang in LANGUAGES for label in SEARCH_LABELS]

    print(f"  Recency filter: issues created after {since_date}", flush=True)
    print(f"  Search plan: {len(pairs)} queries", flush=True)

    for lang, label in pairs:
        if api_client.stopped or api_client.requests_made >= api_client.max_requests:
            stopped_early = True
            break

        print(f"  Searching: language={lang}, label='{label}'", flush=True)

        try:
            items, is_incomplete = _search_issues_page(
                lang, label, since_date, client=api_client
            )
        except GitHubClientError as e:
            searches_failed += 1
            print(f"  ⚠ Search failed ({e}), skipping.", flush=True)
            if api_client.stopped or isinstance(e, (ClientStoppedError, BudgetExhaustedError)):
                stopped_early = True
                break
            continue

        searches_succeeded += 1
        if is_incomplete:
            searches_incomplete += 1
        print(f"    → {len(items)} raw results", flush=True)

        for issue in items:
            try:
                if not isinstance(issue, dict):
                    raise ValueError("search item is not a mapping")
                issue_id = issue["id"]
                issue_number = issue["number"]
                if not isinstance(issue_number, int) or isinstance(issue_number, bool) or issue_number <= 0:
                    raise ValueError("invalid issue number")
                repo_url = issue["repository_url"]
                if not isinstance(repo_url, str) or "repos/" not in repo_url:
                    raise ValueError("invalid repository_url")
                title = issue["title"]
                html_url = issue["html_url"]
                created_at = issue["created_at"]
                if not isinstance(title, str) or not isinstance(html_url, str) or not isinstance(created_at, str):
                    raise ValueError("invalid issue string fields")
                raw_labels = issue.get("labels", [])
                if not isinstance(raw_labels, list) or not all(
                    isinstance(l, dict) and isinstance(l.get("name"), str) for l in raw_labels
                ):
                    raise ValueError("invalid issue labels")
            except Exception as e:
                items_failed += 1
                print(f"  ⚠ Skipping malformed search item ({e}).", flush=True)
                continue

            if issue_id in seen:
                continue
            seen.add(issue_id)

            # Secondary Python-side assignee check
            if issue.get("assignee") is not None or bool(issue.get("assignees")):
                continue

            repo_full = repo_url.split("repos/")[-1]
            if repo_full in failed_repos:
                continue

            if repo_full not in repo_cache:
                if api_client.stopped or api_client.requests_made >= api_client.max_requests:
                    stopped_early = True
                    break
                try:
                    repo = get_repo(repo_full, repo_cache, client=api_client)
                except GitHubClientError as e:
                    repos_failed += 1
                    failed_repos.add(repo_full)
                    if api_client.stopped or isinstance(
                        e, (ClientStoppedError, BudgetExhaustedError)
                    ):
                        stopped_early = True
                        break
                    continue
            else:
                repo = repo_cache[repo_full]

            try:
                if repo.get("archived"):
                    continue
                if repo.get("stargazers_count", 0) < MIN_STARS:
                    continue

                issue_label_set = {l["name"].lower() for l in raw_labels}
                tier = "beginner" if issue_label_set & BEGINNER_LABELS_SET else "general"

                s = score_issue(issue, repo, tier, lang)
                candidates.append({
                    "score":        s,
                    "label_tier":   tier,
                    "number":       issue_number,
                    "title":        title,
                    "url":          html_url,
                    "repo":         repo_full,
                    "stars":        repo.get("stargazers_count", 0),
                    "language":     repo.get("language") or lang.capitalize(),
                    "comments":     issue.get("comments", 0),
                    "labels":       [l["name"] for l in raw_labels],
                    "body_preview": (issue.get("body") or "").strip()[:220],
                    "created_at":   created_at,
                })
            except Exception as e:
                items_failed += 1
                print(f"  ⚠ Skipping malformed issue during scoring ({e}).", flush=True)
                continue

        if stopped_early:
            break

    print(f"  Repo cache: {len(repo_cache)} unique repos fetched.", flush=True)
    candidates.sort(key=lambda x: x["score"], reverse=True)
    return DiscoveryResult(
        candidates=candidates,
        searches_planned=len(pairs),
        searches_failed=searches_failed,
        repos_failed=repos_failed,
        stopped_early=stopped_early,
        searches_succeeded=searches_succeeded,
        searches_incomplete=searches_incomplete,
        items_failed=items_failed,
    )


def _cap_per_repo(items: list[dict], limit: int, max_per_repo: int) -> tuple[list[dict], int]:
    kept: list[dict] = []
    per_repo: dict[str, int] = {}
    skipped = 0
    for item in items:
        if len(kept) >= limit:
            break
        key = str(item.get("repo", "")).lower()
        if per_repo.get(key, 0) >= max_per_repo:
            skipped += 1
            continue
        per_repo[key] = per_repo.get(key, 0) + 1
        kept.append(item)
    return kept, skipped


def select_issues(
    candidates: list[dict],
    verifier: Verifier | None,
    settings: dict,
) -> SelectionResult:
    """
    Verify ranked candidates in score order and return eligible/uncertain sets
    plus stats. Stops at shortlist_size eligible, max_candidates checked, or
    when the verification client stops or exhausts its request budget. Never pads.
    Skips remaining candidates from repos that already reached max_per_repo
    eligible issues or have a policy_conflict / policy_restriction.
    """
    enabled = bool(settings.get("enabled", True))
    shortlist_size = settings["shortlist_size"]
    max_candidates = settings["max_candidates"]
    max_per_repo = settings.get("max_per_repo", DEFAULT_VERIFICATION["max_per_repo"])

    if not enabled:
        unverified, skipped = _cap_per_repo(candidates, shortlist_size, max_per_repo)
        return SelectionResult(
            eligible=[],
            uncertain=[],
            checked=0,
            eligible_count=0,
            uncertain_count=0,
            blocked_count=0,
            requests_used=0,
            stopped_early=False,
            skipped_count=skipped,
            verification_enabled=False,
            unverified=unverified,
        )

    if verifier is None:
        raise ValueError("verifier is required when verification is enabled")

    client = verifier.client
    eligible: list[dict] = []
    uncertain: list[dict] = []
    eligible_per_repo: dict[str, int] = {}
    policy_skipped_repos: set[str] = set()
    checked = 0
    blocked_count = 0
    incomplete_count = 0
    skipped_count = 0
    errors_count = 0
    stopped_early = False

    for candidate in candidates:
        if len(eligible) >= shortlist_size:
            break
        if checked >= max_candidates:
            break

        repo_key = str(candidate.get("repo", "")).lower()
        if (
            eligible_per_repo.get(repo_key, 0) >= max_per_repo
            or repo_key in policy_skipped_repos
        ):
            skipped_count += 1
            continue

        if client.stopped or client.requests_made >= client.max_requests:
            stopped_early = True
            break

        try:
            result = verifier.verify_issue(candidate["repo"], candidate["number"])
        except Exception as e:
            errors_count += 1
            print(
                f"  ⚠ Unexpected error verifying {candidate.get('repo')}#"
                f"{candidate.get('number')} ({type(e).__name__}: {e}); skipping.",
                flush=True,
            )
            continue

        checked += 1
        has_incomplete = any(r.startswith("incomplete_") for r in result.reasons)
        if has_incomplete:
            incomplete_count += 1

        if (
            "policy_conflict" in result.reasons
            or "policy_restriction" in result.reasons
        ):
            policy_skipped_repos.add(repo_key)

        entry = {**candidate, "verification": result}

        if result.status == "eligible":
            eligible.append(entry)
            eligible_per_repo[repo_key] = eligible_per_repo.get(repo_key, 0) + 1
        elif result.status == "uncertain":
            uncertain.append(entry)
        else:
            blocked_count += 1

        if client.stopped:
            stopped_early = True
            break
        if client.requests_made >= client.max_requests and has_incomplete:
            stopped_early = True
            break

    return SelectionResult(
        eligible=eligible,
        uncertain=uncertain,
        checked=checked,
        eligible_count=len(eligible),
        uncertain_count=len(uncertain),
        blocked_count=blocked_count,
        requests_used=client.requests_made,
        stopped_early=stopped_early,
        incomplete_count=incomplete_count,
        skipped_count=skipped_count,
        errors_count=errors_count,
        verification_enabled=True,
    )


# ─── Output & Email ──────────────────────────────────────────────────────────


def _esc(value) -> str:
    return html_lib.escape(str(value), quote=True)


def _safe_html_link(url: str, text: str, style: str = "") -> str:
    escaped_text = _esc(text)
    style_attr = f' style="{style}"' if style else ""
    if is_github_web_url(url):
        escaped_url = _esc(url)
        return f'<a href="{escaped_url}"{style_attr}>{escaped_text}</a>'
    return f"<span{style_attr}>{escaped_text}</span>"


def _format_checked_at(res: VerificationResult) -> str:
    return res.checked_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def build_text_digest(
    discovery: DiscoveryResult,
    selection: SelectionResult,
    scan_state: str,
    settings: dict,
) -> str:
    """Build a plain-text digest for console output and --dry-run."""
    lines: list[str] = []
    if not selection.verification_enabled:
        lines.append("=== Weekly OSS Digest (Unverified — verification disabled) ===")
    else:
        lines.append("=== Weekly OSS Digest ===")

    total_errors = discovery.items_failed + selection.errors_count
    lines.append(
        f"Stats: found={len(discovery.candidates)}, checked={selection.checked}, "
        f"eligible={selection.eligible_count}, uncertain={selection.uncertain_count}, "
        f"blocked={selection.blocked_count}, skipped={selection.skipped_count}, "
        f"incomplete={selection.incomplete_count}, errors={total_errors}, "
        f"scan_state={scan_state}, requests_used={selection.requests_used}"
    )

    if scan_state == "partial":
        lines.append(
            "WARNING: Partial scan — some searches, repo lookups, or verification "
            "checks did not complete."
        )

    if not selection.verification_enabled:
        if not selection.unverified:
            lines.append("No issues found.")
        else:
            lines.append("")
            lines.append("Unverified issues:")
            for idx, iss in enumerate(selection.unverified, 1):
                lines.append(
                    f"  {idx}. [Unverified] {iss['title']} ({iss['repo']}) "
                    f"[{iss['language']}, {iss['stars']:,} stars, {iss['comments']} comments]"
                )
                lines.append(f"     {iss['url']}")
        return "\n".join(lines)

    if not selection.eligible:
        lines.append("")
        lines.append("No eligible issues found in this run.")
    else:
        lines.append("")
        lines.append("Recommended issues (No blockers found):")
        for idx, iss in enumerate(selection.eligible, 1):
            ver: VerificationResult = iss["verification"]
            lines.append(
                f"  {idx}. {iss['title']} ({iss['repo']}) "
                f"[{iss['language']}, {iss['stars']:,} stars, {iss['comments']} comments]"
            )
            lines.append(f"     {iss['url']}")
            lines.append(
                f"     Status: No blockers found (checked {_format_checked_at(ver)})"
            )
            for lim in ver.limitations:
                lines.append(f"     Note: {lim}")

    if settings.get("include_uncertain") and selection.uncertain:
        max_per_repo = settings.get("max_per_repo", DEFAULT_VERIFICATION["max_per_repo"])
        uncertain_items, _ = _cap_per_repo(
            selection.uncertain, settings["shortlist_size"], max_per_repo
        )
        lines.append("")
        lines.append("Needs your check:")
        for idx, iss in enumerate(uncertain_items, 1):
            ver = iss["verification"]
            reasons_str = ", ".join(ver.reasons) if ver.reasons else "uncertain"
            lines.append(
                f"  {idx}. {iss['title']} ({iss['repo']}) — reasons: {reasons_str}"
            )
            lines.append(f"     {iss['url']}")
            for ev_url in ver.evidence_urls:
                lines.append(f"     Evidence: {ev_url}")

    return "\n".join(lines)


def build_html(
    discovery: DiscoveryResult,
    selection: SelectionResult,
    scan_state: str,
    settings: dict,
) -> str:
    today = datetime.now(timezone.utc).strftime("%B %d, %Y")

    def label_pill(text: str) -> str:
        return (
            '<span style="display:inline-block;background:#f0f4ff;color:#3b5bdb;'
            'padding:2px 9px;border-radius:20px;font-size:11px;font-weight:500;'
            f'margin:2px 3px 2px 0;">{_esc(text)}</span>'
        )

    def render_card(idx: int, iss: dict, mode: str) -> str:
        pills = "".join(label_pill(lbl) for lbl in iss["labels"])
        preview_raw = iss["body_preview"]
        ellipsis = "…" if len(preview_raw) == 220 else ""
        preview_html = _esc(preview_raw) + ellipsis
        title_link = _safe_html_link(
            iss["url"],
            iss["title"],
            style=(
                "font-size:15px;font-weight:600;color:#111;text-decoration:none;"
                "line-height:1.4;display:block;margin-bottom:3px;"
            ),
        )

        status_block = ""
        if mode == "unverified":
            status_block = (
                '<div style="font-size:12px;color:#8a6d00;background:#fff8db;'
                'padding:6px 10px;border-radius:6px;margin-top:10px;">'
                "<strong>Unverified</strong> — eligibility verification is disabled."
                "</div>"
            )
        elif mode == "eligible":
            ver: VerificationResult = iss["verification"]
            lim_items = "".join(
                f'<li style="margin:2px 0;">{_esc(lim)}</li>' for lim in ver.limitations
            )
            lim_html = (
                f'<ul style="margin:6px 0 0 18px;padding:0;color:#555;">{lim_items}</ul>'
                if lim_items
                else ""
            )
            status_block = (
                '<div style="font-size:12px;color:#2b6cb0;background:#f0f7ff;'
                'padding:8px 10px;border-radius:6px;margin-top:10px;">'
                f"<strong>No blockers found</strong> · Checked {_esc(_format_checked_at(ver))}"
                f"{lim_html}</div>"
            )
        elif mode == "uncertain":
            ver = iss["verification"]
            reasons_html = _esc(", ".join(ver.reasons)) if ver.reasons else "uncertain"
            ev_links = "".join(
                f'<li style="margin:2px 0;">{_safe_html_link(u, u, style="color:#3b5bdb;")}</li>'
                for u in ver.evidence_urls
            )
            ev_html = (
                f'<ul style="margin:6px 0 0 18px;padding:0;">{ev_links}</ul>'
                if ev_links
                else ""
            )
            status_block = (
                '<div style="font-size:12px;color:#7c4a03;background:#fff4e5;'
                'padding:8px 10px;border-radius:6px;margin-top:10px;">'
                f"<strong>Needs your check</strong> · Reasons: {reasons_html}"
                f"{ev_html}</div>"
            )

        return f"""
        <div style="border:1px solid #e8e8e8;border-radius:10px;padding:18px 20px;
                    margin-bottom:14px;background:#fff;">
          <div style="font-size:11px;color:#999;margin-bottom:6px;">
            #{idx} &nbsp;·&nbsp; {_esc(iss['language'])}
            &nbsp;·&nbsp; ⭐ {iss['stars']:,}
            &nbsp;·&nbsp; 💬 {iss['comments']} comments
          </div>
          {title_link}
          <div style="font-size:12px;color:#888;margin-bottom:8px;">{_esc(iss['repo'])}</div>
          <div style="margin-bottom:10px;">{pills}</div>
          <div style="font-size:13px;color:#555;line-height:1.6;
                      border-left:3px solid #e8e8e8;padding-left:12px;">
            {preview_html}
          </div>
          {status_block}
        </div>
        """

    warning_banner = ""
    if scan_state == "partial":
        warning_banner = (
            '<div style="background:#fff4e5;border:1px solid #f5c26b;color:#7c4a03;'
            'border-radius:8px;padding:12px 16px;margin-bottom:16px;font-size:13px;">'
            "<strong>Partial scan warning:</strong> some GitHub searches, repository "
            "lookups, or verification checks did not complete."
            "</div>"
        )

    total_errors = discovery.items_failed + selection.errors_count
    stats_bar = (
        '<div style="background:#fff;border:1px solid #e8e8e8;border-radius:8px;'
        'padding:10px 14px;margin-bottom:16px;font-size:12px;color:#444;">'
        f"<strong>Scan state:</strong> {_esc(scan_state)} &nbsp;·&nbsp; "
        f"Found: {len(discovery.candidates)} &nbsp;·&nbsp; "
        f"Checked: {selection.checked} &nbsp;·&nbsp; "
        f"Eligible: {selection.eligible_count} &nbsp;·&nbsp; "
        f"Uncertain: {selection.uncertain_count} &nbsp;·&nbsp; "
        f"Blocked: {selection.blocked_count} &nbsp;·&nbsp; "
        f"Skipped: {selection.skipped_count} &nbsp;·&nbsp; "
        f"Incomplete: {selection.incomplete_count} &nbsp;·&nbsp; "
        f"Errors: {total_errors}"
        "</div>"
    )

    if not selection.verification_enabled:
        heading = "Your open source picks (Unverified)"
        subtitle = "Verification is disabled — review each issue before starting."
        if selection.unverified:
            cards = "".join(
                render_card(i, iss, "unverified")
                for i, iss in enumerate(selection.unverified, 1)
            )
        else:
            cards = (
                '<div style="background:#fff;border:1px solid #e8e8e8;border-radius:10px;'
                'padding:18px 20px;font-size:13px;color:#555;">'
                "No issues found in this scan."
                "</div>"
            )
        uncertain_section = ""
    else:
        heading = "Your open source picks"
        subtitle = "Top issues matched to your stack, screened for availability signals."
        if selection.eligible:
            cards = "".join(
                render_card(i, iss, "eligible")
                for i, iss in enumerate(selection.eligible, 1)
            )
        else:
            cards = (
                '<div style="background:#fff;border:1px solid #e8e8e8;border-radius:10px;'
                'padding:18px 20px;font-size:13px;color:#555;">'
                "No eligible issues found in this run."
                "</div>"
            )

        uncertain_section = ""
        if settings.get("include_uncertain") and selection.uncertain:
            max_per_repo = settings.get("max_per_repo", DEFAULT_VERIFICATION["max_per_repo"])
            uncertain_capped, _ = _cap_per_repo(
                selection.uncertain, settings["shortlist_size"], max_per_repo
            )
            uncertain_cards = "".join(
                render_card(i, iss, "uncertain")
                for i, iss in enumerate(uncertain_capped, 1)
            )
            uncertain_section = (
                '<h3 style="font-size:15px;color:#333;margin:24px 0 12px 0;">'
                "Needs your check</h3>"
                f"{uncertain_cards}"
            )

    return f"""<!DOCTYPE html>
<html>
<body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,sans-serif;
             max-width:620px;margin:0 auto;padding:32px 20px;background:#f9f9f9;color:#111;">

  <div style="background:#111;color:#fff;border-radius:10px;padding:24px 28px;margin-bottom:20px;">
    <div style="font-size:11px;color:#888;margin-bottom:6px;letter-spacing:.5px;
                text-transform:uppercase;">Weekly OSS Digest · {_esc(today)}</div>
    <div style="font-size:22px;font-weight:700;margin-bottom:6px;">
      {_esc(heading)}
    </div>
    <div style="font-size:13px;color:#aaa;">
      {_esc(subtitle)}
    </div>
  </div>

  {warning_banner}
  {stats_bar}
  {cards}
  {uncertain_section}

  <div style="margin-top:24px;font-size:11px;color:#bbb;text-align:center;
              border-top:1px solid #e8e8e8;padding-top:16px;">
    Generated every Thursday at 10pm BDT · Powered by GitHub Search API
  </div>

</body>
</html>"""


def send_email(html: str) -> None:
    resend_api_key = os.environ.get("RESEND_API_KEY", "")
    to_email = os.environ.get("TO_EMAIL", "")
    subject = f"Your weekly OSS picks — {datetime.now(timezone.utc).strftime('%b %d')}"
    resp = requests.post(
        "https://api.resend.com/emails",
        headers={
            "Authorization": f"Bearer {resend_api_key}",
            "Content-Type": "application/json",
        },
        json={
            "from": "OSS Finder <onboarding@resend.dev>",
            "to":   [to_email],
            "subject": subject,
            "html": html,
        },
        timeout=EMAIL_TIMEOUT,
    )
    resp.raise_for_status()
    print(f"✓ Email sent → {resp.json().get('id')}", flush=True)


# ─── Entry point ─────────────────────────────────────────────────────────────


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="OSS Issue Finder")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run discovery and verification without sending email.",
    )
    args = parser.parse_args(argv)

    if args.dry_run:
        require_env(["GITHUB_TOKEN"])
    else:
        require_env(["GITHUB_TOKEN", "RESEND_API_KEY", "TO_EMAIL"])

    print("── OSS Issue Finder ──────────────────────────", flush=True)
    print("Searching GitHub for issues...", flush=True)

    pacer = SearchPacer()
    discovery_client = _make_discovery_client(search_pacer=pacer)
    discovery = collect_issues(client=discovery_client)

    if discovery.scan_state == "failed":
        print(
            "Scan failed: all GitHub search queries failed "
            f"(found=0, checked=0, eligible=0, uncertain=0, blocked=0, "
            f"skipped=0, incomplete=0, errors={discovery.items_failed}, "
            f"scan_state=failed, searches_failed={discovery.searches_failed}/"
            f"{discovery.searches_planned}).",
            file=sys.stderr,
        )
        sys.exit(1)

    settings = VERIFICATION
    verification_client = GitHubClient(
        headers=github_headers(),
        max_requests=settings["max_requests"],
        http_get=requests.get,
        sleep=time.sleep,
        search_pacer=pacer,
    )
    verifier = Verifier(verification_client)
    selection = select_issues(discovery.candidates, verifier, settings)

    scan_state = (
        "partial"
        if (
            discovery.scan_state == "partial"
            or selection.stopped_early
            or selection.incomplete_count > 0
            or selection.errors_count > 0
        )
        else "complete"
    )

    print(build_text_digest(discovery, selection, scan_state, settings), flush=True)

    if args.dry_run:
        return

    html_body = build_html(discovery, selection, scan_state, settings)
    print("Sending digest email...", flush=True)
    send_email(html_body)
    print("Done.", flush=True)


if __name__ == "__main__":
    main()
