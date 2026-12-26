"""Unit tests for verifier.py (stdlib unittest, synthetic fixtures, no live calls)."""

from __future__ import annotations

import base64
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import time
import unittest

import requests

import verifier
from verifier import (
    ALL_CHECKS,
    BudgetExhaustedError,
    ClientStoppedError,
    GitHubClient,
    HTTPStatusError,
    InvalidURLError,
    NetworkError,
    NotFoundError,
    RateLimitError,
    RedirectError,
    SearchPacer,
    VerificationResult,
    Verifier,
)


NOW = datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc)


class FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        json_data=None,
        headers: dict | None = None,
        text: str = "",
        invalid_json: bool = False,
    ) -> None:
        self.status_code = status_code
        self._json_data = json_data
        self.headers = headers or {}
        self.text = text
        self._invalid_json = invalid_json

    def json(self):
        if self._invalid_json:
            raise ValueError("invalid json")
        return self._json_data


def _b64_payload(text: str, html_url: str = "https://github.com/org/repo/blob/main/CONTRIBUTING.md") -> dict:
    raw = text.encode("utf-8")
    encoded = base64.b64encode(raw).decode("ascii")
    return {
        "encoding": "base64",
        "size": len(raw),
        "content": encoded,
        "html_url": html_url,
    }


def _issue_payload(
    *,
    repo: str = "org/repo",
    number: int = 42,
    state: str = "open",
    locked: bool = False,
    assignees: list | None = None,
    labels: list[str] | None = None,
    title: str = "Fix parser edge case",
    body: str = "Detailed reproduction steps for parser bug.",
    comments: int = 0,
    pull_request: dict | None = None,
    sub_issues_summary: dict | None = None,
    html_url: str | None = None,
) -> dict:
    payload = {
        "number": number,
        "state": state,
        "locked": locked,
        "assignees": assignees if assignees is not None else [],
        "labels": [{"name": name} for name in (labels or [])],
        "title": title,
        "body": body,
        "comments": comments,
        "html_url": html_url or f"https://github.com/{repo}/issues/{number}",
    }
    if pull_request is not None:
        payload["pull_request"] = pull_request
    if sub_issues_summary is not None:
        payload["sub_issues_summary"] = sub_issues_summary
    return payload


def _pr_item(
    *,
    repo: str = "org/repo",
    number: int = 100,
    state: str = "open",
    draft: bool = False,
    title: str = "Work on parser",
    body: str = "Fixes #42",
    html_url: str | None = None,
) -> dict:
    return {
        "number": number,
        "state": state,
        "draft": draft,
        "title": title,
        "body": body,
        "pull_request": {"url": f"https://api.github.com/repos/{repo}/pulls/{number}"},
        "repository": {"full_name": repo},
        "html_url": html_url or f"https://github.com/{repo}/pull/{number}",
    }


def _comment_event(
    *,
    login: str = "alice",
    user_type: str = "User",
    body: str = "Looks interesting.",
    days_ago: int = 2,
    html_url: str = "https://github.com/org/repo/issues/42#issuecomment-1",
) -> dict:
    created = (NOW - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "event": "commented",
        "user": {"login": login, "type": user_type},
        "body": body,
        "created_at": created,
        "html_url": html_url,
    }


def _profile_payload(
    *,
    repo: str = "org/repo",
    contributing: bool = True,
    readme: bool = True,
) -> dict:
    return {
        "files": {
            "contributing": (
                {
                    "url": f"https://api.github.com/repos/{repo}/contents/CONTRIBUTING.md",
                    "html_url": f"https://github.com/{repo}/blob/main/CONTRIBUTING.md",
                }
                if contributing
                else None
            ),
            "readme": (
                {
                    "url": f"https://api.github.com/repos/{repo}/contents/README.md",
                    "html_url": f"https://github.com/{repo}/blob/main/README.md",
                }
                if readme
                else None
            ),
        }
    }


class StubGitHub:
    """Routes synthetic GitHub API responses and records calls and sleeps."""

    def __init__(
        self,
        *,
        repo: str = "org/repo",
        number: int = 42,
        issue: FakeResponse | dict | None = None,
        timeline_pages: list[FakeResponse] | list[dict] | None = None,
        pr_search: FakeResponse | dict | None = None,
        profile: FakeResponse | dict | None = None,
        contributing: FakeResponse | dict | str | None = "Contributions are welcome.",
        readme: FakeResponse | dict | str | None = "Project overview.",
        extra_routes: dict[str, FakeResponse | Exception] | None = None,
    ) -> None:
        self.repo = repo
        self.number = number
        self.calls: list[dict] = []
        self.sleeps: list[float] = []
        self.routes: dict[str, FakeResponse | Exception] = {}

        issue_url = f"https://api.github.com/repos/{repo}/issues/{number}"
        self.routes[issue_url] = (
            issue
            if isinstance(issue, (FakeResponse, Exception))
            else FakeResponse(json_data=issue or _issue_payload(repo=repo, number=number))
        )

        tl_url = f"https://api.github.com/repos/{repo}/issues/{number}/timeline"
        if timeline_pages is None:
            self.routes[tl_url] = FakeResponse(json_data=[])
        elif timeline_pages and isinstance(timeline_pages[0], FakeResponse):
            for idx, page_resp in enumerate(timeline_pages, start=1):
                key = tl_url if idx == 1 else f"{tl_url}?per_page=100&page={idx}"
                self.routes[key] = page_resp
        else:
            self.routes[tl_url] = FakeResponse(json_data=timeline_pages)

        search_url = "https://api.github.com/search/issues"
        self.routes[search_url] = (
            pr_search
            if isinstance(pr_search, (FakeResponse, Exception))
            else FakeResponse(
                json_data=pr_search
                if pr_search is not None
                else {"total_count": 0, "incomplete_results": False, "items": []}
            )
        )

        profile_url = f"https://api.github.com/repos/{repo}/community/profile"
        self.routes[profile_url] = (
            profile
            if isinstance(profile, (FakeResponse, Exception))
            else FakeResponse(json_data=profile or _profile_payload(repo=repo))
        )

        contrib_url = f"https://api.github.com/repos/{repo}/contents/CONTRIBUTING.md"
        if isinstance(contributing, (FakeResponse, Exception)):
            self.routes[contrib_url] = contributing
        elif isinstance(contributing, dict):
            self.routes[contrib_url] = FakeResponse(json_data=contributing)
        elif isinstance(contributing, str):
            self.routes[contrib_url] = FakeResponse(
                json_data=_b64_payload(
                    contributing,
                    html_url=f"https://github.com/{repo}/blob/main/CONTRIBUTING.md",
                )
            )

        readme_url = f"https://api.github.com/repos/{repo}/contents/README.md"
        if isinstance(readme, (FakeResponse, Exception)):
            self.routes[readme_url] = readme
        elif isinstance(readme, dict):
            self.routes[readme_url] = FakeResponse(json_data=readme)
        elif isinstance(readme, str):
            self.routes[readme_url] = FakeResponse(
                json_data=_b64_payload(
                    readme,
                    html_url=f"https://github.com/{repo}/blob/main/README.md",
                )
            )

        if extra_routes:
            self.routes.update(extra_routes)

    def http_get(self, url, *, headers=None, params=None, timeout=None, allow_redirects=None):
        self.calls.append(
            {
                "url": url,
                "headers": headers,
                "params": params,
                "timeout": timeout,
                "allow_redirects": allow_redirects,
            }
        )
        outcome = self.routes.get(url)
        if outcome is None:
            raise AssertionError(f"Unmocked URL: {url}")
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)

    def make_client(self, *, max_requests: int = 150) -> GitHubClient:
        return GitHubClient(
            headers={"Authorization": "Bearer secret-token-do-not-log"},
            max_requests=max_requests,
            http_get=self.http_get,
            sleep=self.sleep,
            now=lambda: NOW,
        )


# ─── GitHubClient tests ──────────────────────────────────────────────────────


class TestGitHubClient(unittest.TestCase):
    def test_timeout_and_no_redirects_passed_on_every_call(self):
        stub = StubGitHub()
        client = stub.make_client()
        Verifier(client).verify_issue("org/repo", 42)
        self.assertGreaterEqual(len(stub.calls), 5)
        for call in stub.calls:
            self.assertEqual(call["timeout"], (5, 20))
            self.assertIs(call["allow_redirects"], False)

    def test_rejects_off_host_direct_url_and_never_logs_token(self):
        calls = []
        client = GitHubClient(
            headers={"Authorization": "Bearer super-secret-xyz"},
            http_get=lambda *a, **kw: calls.append((a, kw)),
            sleep=lambda s: None,
            now=lambda: NOW,
        )
        with self.assertRaises(InvalidURLError) as ctx:
            client.get_json("https://evil.example/repos/org/repo/issues/1")
        self.assertEqual(len(calls), 0)
        self.assertEqual(client.requests_made, 0)
        self.assertNotIn("super-secret-xyz", str(ctx.exception))
        self.assertNotIn("super-secret-xyz", repr(client))

    def test_off_host_next_link_refused(self):
        url = "https://api.github.com/repos/org/repo/issues/42/timeline"
        stub = StubGitHub(
            timeline_pages=[
                FakeResponse(
                    json_data=[{"event": "labeled"}],
                    headers={"Link": '<https://evil.example/page2>; rel="next"'},
                )
            ]
        )
        client = stub.make_client()
        with self.assertRaises(InvalidURLError):
            client.get_paginated(url, max_pages=3)
        self.assertEqual(len(stub.calls), 1)

    def test_multi_page_timeline_complete_and_page_cap_incomplete(self):
        tl_url = "https://api.github.com/repos/org/repo/issues/42/timeline"
        # 2 pages -> complete=True
        stub = StubGitHub(
            timeline_pages=[
                FakeResponse(
                    json_data=[{"event": "labeled", "id": 1}],
                    headers={"Link": f'<{tl_url}?per_page=100&page=2>; rel="next"'},
                ),
                FakeResponse(json_data=[{"event": "labeled", "id": 2}]),
            ]
        )
        client = stub.make_client()
        res = client.get_paginated(tl_url, max_pages=3)
        self.assertTrue(res.complete)
        self.assertEqual(res.pages_fetched, 2)
        self.assertEqual(len(res.items), 2)
        # First page sends per_page=100; second page follows Link directly (params=None)
        self.assertEqual(stub.calls[0]["params"], {"per_page": 100})
        self.assertIsNone(stub.calls[1]["params"])

        # 3 pages, page 3 still has rel="next" -> complete=False, stops at cap
        stub_capped = StubGitHub(
            timeline_pages=[
                FakeResponse(
                    json_data=[{"event": "labeled", "id": 1}],
                    headers={"Link": f'<{tl_url}?per_page=100&page=2>; rel="next"'},
                ),
                FakeResponse(
                    json_data=[{"event": "labeled", "id": 2}],
                    headers={"Link": f'<{tl_url}?per_page=100&page=3>; rel="next"'},
                ),
                FakeResponse(
                    json_data=[{"event": "labeled", "id": 3}],
                    headers={"Link": f'<{tl_url}?per_page=100&page=4>; rel="next"'},
                ),
            ]
        )
        client_capped = stub_capped.make_client()
        res_capped = client_capped.get_paginated(tl_url, max_pages=3)
        self.assertFalse(res_capped.complete)
        self.assertEqual(res_capped.pages_fetched, 3)
        self.assertEqual(len(res_capped.items), 3)
        self.assertEqual(client_capped.requests_made, 3)

    def test_budget_reached_mid_check_sends_exact_150_never_151(self):
        sent = 0

        def fake_get(url, **kwargs):
            nonlocal sent
            sent += 1
            if url.endswith("/issues/42") or "/issues/" in url and "/timeline" not in url:
                return FakeResponse(json_data=_issue_payload(number=1))
            if "/timeline" in url:
                return FakeResponse(json_data=[])
            if url.endswith("/search/issues"):
                return FakeResponse(
                    json_data={"total_count": 0, "incomplete_results": False, "items": []}
                )
            if url.endswith("/community/profile"):
                return FakeResponse(
                    json_data=_profile_payload(repo="org/repo", contributing=False, readme=False)
                )
            return FakeResponse(json_data={})

        client = GitHubClient(
            max_requests=150,
            http_get=fake_get,
            sleep=lambda s: None,
            now=lambda: NOW,
        )
        v = Verifier(client)
        # First issue uses 4 requests (issue, timeline, pr_search, community/profile).
        # Subsequent issues in same repo use 3 requests (policy cached).
        # 4 + 48*3 = 148 requests; 50th issue starts at 148, does issue (149), timeline (150),
        # then hits budget on pr_search without sending 151!
        last_result = None
        for i in range(1, 55):
            last_result = v.verify_issue("org/repo", i)

        self.assertEqual(sent, 150)
        self.assertEqual(client.requests_made, 150)
        self.assertIsNotNone(last_result)
        self.assertEqual(last_result.status, "uncertain")
        self.assertIn("incomplete_issue", last_result.reasons)

        # Verify the exact mid-check boundary issue (issue 50: 4 + 48*3 = 148 before it)
        sent2 = 0
        def fake_get_mid(url, **kwargs):
            nonlocal sent2
            sent2 += 1
            return fake_get(url, **kwargs)

        client2 = GitHubClient(
            max_requests=150,
            http_get=fake_get_mid,
            sleep=lambda s: None,
            now=lambda: NOW,
        )
        v2 = Verifier(client2)
        for i in range(1, 50):
            r = v2.verify_issue("org/repo", i)
            self.assertEqual(r.status, "eligible")
        self.assertEqual(sent2, 148)
        mid_res = v2.verify_issue("org/repo", 50)
        self.assertEqual(sent2, 150)
        self.assertEqual(client2.requests_made, 150)
        self.assertEqual(mid_res.status, "uncertain")
        self.assertEqual(mid_res.checks_completed, ("issue", "timeline", "policy"))
        self.assertIn("incomplete_pr_search", mid_res.reasons)

    def test_timeout_then_success_and_retries_exhausted(self):
        attempts = 0
        sleeps: list[float] = []

        def flaky_get(url, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise requests.exceptions.ReadTimeout("timed out")
            return FakeResponse(json_data={"ok": True})

        client = GitHubClient(http_get=flaky_get, sleep=sleeps.append, now=lambda: NOW)
        data = client.get_json("https://api.github.com/repos/org/repo/issues/1")
        self.assertEqual(data, {"ok": True})
        self.assertEqual(attempts, 2)
        self.assertEqual(client.requests_made, 2)
        self.assertEqual(sleeps, [2.0])

        # Retries exhausted on 503 -> waits 2s then 4s, 3 total attempts
        sleeps2: list[float] = []
        calls2 = 0

        def always_503(url, **kwargs):
            nonlocal calls2
            calls2 += 1
            return FakeResponse(status_code=503)

        client2 = GitHubClient(http_get=always_503, sleep=sleeps2.append, now=lambda: NOW)
        with self.assertRaises(HTTPStatusError) as ctx:
            client2.get_json("https://api.github.com/repos/org/repo/issues/1")
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertEqual(calls2, 3)
        self.assertEqual(client2.requests_made, 3)
        self.assertEqual(sleeps2, [2.0, 4.0])

        # ConnectionError retries exhausted
        sleeps3: list[float] = []
        calls3 = 0

        def always_conn_err(url, **kwargs):
            nonlocal calls3
            calls3 += 1
            raise requests.exceptions.ConnectionError("reset")

        client3 = GitHubClient(http_get=always_conn_err, sleep=sleeps3.append, now=lambda: NOW)
        with self.assertRaises(NetworkError):
            client3.get_json("https://api.github.com/repos/org/repo/issues/1")
        self.assertEqual(calls3, 3)
        self.assertEqual(sleeps3, [2.0, 4.0])

    def test_429_with_retry_after_and_403_remaining_zero_with_reset(self):
        # 429 with Retry-After
        sleeps: list[float] = []
        responses = [
            FakeResponse(status_code=429, headers={"Retry-After": "15"}),
            FakeResponse(status_code=200, json_data={"ok": 1}),
        ]
        client = GitHubClient(
            http_get=lambda url, **kw: responses.pop(0),
            sleep=sleeps.append,
            now=lambda: NOW,
        )
        self.assertEqual(client.get_json("https://api.github.com/repos/org/repo/issues/1"), {"ok": 1})
        self.assertEqual(sleeps, [15.0])
        self.assertEqual(client.requests_made, 2)

        # 403 with x-ratelimit-remaining: 0 and x-ratelimit-reset
        sleeps2: list[float] = []
        reset_epoch = int(NOW.timestamp()) + 25
        responses2 = [
            FakeResponse(
                status_code=403,
                headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(reset_epoch)},
            ),
            FakeResponse(status_code=200, json_data={"ok": 2}),
        ]
        client2 = GitHubClient(
            http_get=lambda url, **kw: responses2.pop(0),
            sleep=sleeps2.append,
            now=lambda: NOW,
        )
        self.assertEqual(client2.get_json("https://api.github.com/repos/org/repo/issues/1"), {"ok": 2})
        self.assertEqual(sleeps2, [26.0])
        self.assertEqual(client2.requests_made, 2)

        # 403 with "rate limit" in message and no headers -> 60s then 120s
        sleeps3: list[float] = []
        responses3 = [
            FakeResponse(status_code=403, json_data={"message": "You have exceeded a secondary rate limit."}),
            FakeResponse(status_code=403, json_data={"message": "API rate limit exceeded"}),
            FakeResponse(status_code=200, json_data={"ok": 3}),
        ]
        client3 = GitHubClient(
            http_get=lambda url, **kw: responses3.pop(0),
            sleep=sleeps3.append,
            now=lambda: NOW,
        )
        self.assertEqual(client3.get_json("https://api.github.com/repos/org/repo/issues/1"), {"ok": 3})
        self.assertEqual(sleeps3, [60.0, 120.0])

    def test_over_long_single_or_total_wait_stops_client(self):
        # Single wait > 120s stops client immediately without sleeping
        sleeps: list[float] = []
        calls = 0

        def long_wait(url, **kwargs):
            nonlocal calls
            calls += 1
            return FakeResponse(status_code=429, headers={"Retry-After": "121"})

        client = GitHubClient(http_get=long_wait, sleep=sleeps.append, now=lambda: NOW)
        with self.assertRaises(RateLimitError):
            client.get_json("https://api.github.com/repos/org/repo/issues/1")
        self.assertTrue(client.stopped)
        self.assertEqual(sleeps, [])
        self.assertEqual(calls, 1)

        # Subsequent call fails immediately without hitting http_get
        with self.assertRaises(ClientStoppedError):
            client.get_json("https://api.github.com/repos/org/repo/issues/2")
        self.assertEqual(calls, 1)

        # Cumulative wait > 300s stops client (120 + 120 = 240 ok, then +70 = 310 -> stops)
        sleeps2: list[float] = []
        seq = [
            FakeResponse(status_code=429, headers={"Retry-After": "120"}),
            FakeResponse(status_code=200, json_data={"n": 1}),
            FakeResponse(status_code=429, headers={"Retry-After": "120"}),
            FakeResponse(status_code=200, json_data={"n": 2}),
            FakeResponse(status_code=429, headers={"Retry-After": "70"}),
        ]
        client2 = GitHubClient(
            http_get=lambda url, **kw: seq.pop(0),
            sleep=sleeps2.append,
            now=lambda: NOW,
        )
        client2.get_json("https://api.github.com/repos/org/repo/issues/1")
        client2.get_json("https://api.github.com/repos/org/repo/issues/2")
        with self.assertRaises(RateLimitError):
            client2.get_json("https://api.github.com/repos/org/repo/issues/3")
        self.assertTrue(client2.stopped)
        self.assertEqual(sleeps2, [120.0, 120.0])

    def test_ordinary_403_and_3xx_not_retried(self):
        calls = 0

        def forbidden(url, **kwargs):
            nonlocal calls
            calls += 1
            return FakeResponse(status_code=403, json_data={"message": "Resource not accessible"})

        client = GitHubClient(http_get=forbidden, sleep=lambda s: None, now=lambda: NOW)
        with self.assertRaises(HTTPStatusError) as ctx:
            client.get_json("https://api.github.com/repos/org/repo/issues/1")
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(calls, 1)

        redir_calls = 0

        def redirect(url, **kwargs):
            nonlocal redir_calls
            redir_calls += 1
            return FakeResponse(status_code=302, headers={"Location": "https://evil.example"})

        client2 = GitHubClient(http_get=redirect, sleep=lambda s: None, now=lambda: NOW)
        with self.assertRaises(RedirectError):
            client2.get_json("https://api.github.com/repos/org/repo/issues/1")
        self.assertEqual(redir_calls, 1)


# ─── Verifier reason codes & near misses ─────────────────────────────────────


class TestVerifier(unittest.TestCase):
    def test_clean_eligible_issue_and_frozen_result(self):
        stub = StubGitHub()
        result = Verifier(stub.make_client()).verify_issue("org/repo", 42)

        self.assertIsInstance(result, VerificationResult)
        self.assertEqual(result.status, "eligible")
        self.assertEqual(result.reasons, ())
        self.assertEqual(result.evidence_urls, ())
        self.assertEqual(result.checks_completed, ALL_CHECKS)
        self.assertEqual(result.checked_at, NOW)
        self.assertEqual(result.checked_at.tzinfo, timezone.utc)
        self.assertTrue(any("CONTRIBUTING and README" in lim for lim in result.limitations))

        with self.assertRaises(FrozenInstanceError):
            result.status = "blocked"  # type: ignore[misc]

    def test_issue_blockers_stop_immediately(self):
        cases = [
            ("closed", _issue_payload(state="closed")),
            ("locked", _issue_payload(locked=True)),
            ("assigned", _issue_payload(assignees=[{"login": "dev"}])),
            ("not_an_issue", _issue_payload(pull_request={"url": "https://api.github.com/repos/org/repo/pulls/42"})),
        ]
        for expected_reason, payload in cases:
            with self.subTest(reason=expected_reason):
                stub = StubGitHub(issue=payload)
                result = Verifier(stub.make_client()).verify_issue("org/repo", 42)
                self.assertEqual(result.status, "blocked")
                self.assertIn(expected_reason, result.reasons)
                self.assertEqual(result.checks_completed, ("issue",))
                # Stopped at first blocker -> only 1 HTTP request made
                self.assertEqual(len(stub.calls), 1)
                self.assertEqual(result.evidence_urls, ("https://github.com/org/repo/issues/42",))

    def test_issue_uncertain_reasons(self):
        triage_cases = [
            ("label_colon", _issue_payload(labels=["Status: Needs_Triage"])),
            ("label_dash", _issue_payload(labels=["needs-design"])),
            ("label_rfc", _issue_payload(labels=["RFC"])),
            ("label_blocked", _issue_payload(labels=["blocked"])),
            ("title_redesign", _issue_payload(title="Architecture redesign for store")),
            ("body_decision", _issue_payload(body="This needs discussion before coding.")),
        ]
        for name, payload in triage_cases:
            with self.subTest(triage=name):
                stub = StubGitHub(issue=payload)
                res = Verifier(stub.make_client()).verify_issue("org/repo", 42)
                self.assertEqual(res.status, "uncertain")
                self.assertIn("needs_triage_or_design", res.reasons)
                self.assertEqual(res.checks_completed, ALL_CHECKS)

        umbrella_cases = [
            ("sub_issues", _issue_payload(sub_issues_summary={"total": 3, "completed": 1})),
            ("title_umbrella", _issue_payload(title="Umbrella: migrate CLI commands")),
            ("label_tracking", _issue_payload(labels=["tracking-issue"])),
            ("body_line_ref", _issue_payload(body="This is a meta issue tracking #10 and #11.")),
        ]
        for name, payload in umbrella_cases:
            with self.subTest(umbrella=name):
                stub = StubGitHub(issue=payload)
                res = Verifier(stub.make_client()).verify_issue("org/repo", 42)
                self.assertEqual(res.status, "uncertain")
                self.assertIn("umbrella_issue", res.reasons)

        reporter_cases = [
            ("will_submit", _issue_payload(body="Found a bug. I will submit a PR soon.")),
            ("willing_checked", _issue_payload(body="- [x] I am willing to submit a fix")),
        ]
        for name, payload in reporter_cases:
            with self.subTest(reporter=name):
                stub = StubGitHub(issue=payload)
                res = Verifier(stub.make_client()).verify_issue("org/repo", 42)
                self.assertEqual(res.status, "uncertain")
                self.assertIn("reporter_may_own", res.reasons)

    def test_unchecked_box_and_negated_reporter_near_misses(self):
        body = (
            "Are you willing to submit a PR?\n"
            "- [ ] I am willing to submit a PR\n"
            "I am not willing to submit a fix right now.\n"
        )
        stub = StubGitHub(issue=_issue_payload(body=body))
        res = Verifier(stub.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res.status, "eligible")
        self.assertEqual(res.reasons, ())

    def test_timeline_prs_connected_and_related_issues(self):
        # Competing open draft PR with closing keyword -> blocked, stops before pr_search/policy
        pr_draft_closing = _pr_item(
            number=101,
            state="open",
            draft=True,
            title="WIP: fix parser",
            body="Closes org/repo#42",
        )
        stub = StubGitHub(
            timeline_pages=[
                {"event": "cross-referenced", "source": {"issue": pr_draft_closing}}
            ]
        )
        res = Verifier(stub.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res.status, "blocked")
        self.assertEqual(res.reasons, ("competing_pr",))
        self.assertEqual(res.checks_completed, ("issue", "timeline"))
        self.assertEqual(res.evidence_urls, ("https://github.com/org/repo/pull/101",))
        self.assertEqual(len(stub.calls), 2)

        # Open PR that only mentions #42 -> possible_competing_pr
        pr_mention = _pr_item(number=102, state="open", body="Related to #42")
        stub2 = StubGitHub(
            timeline_pages=[{"event": "cross-referenced", "source": {"issue": pr_mention}}]
        )
        res2 = Verifier(stub2.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res2.status, "uncertain")
        self.assertEqual(res2.reasons, ("possible_competing_pr",))

        # Closed PR with closing keyword -> closed_pr
        pr_closed_fix = _pr_item(
            number=103,
            state="closed",
            body="Resolves https://github.com/org/repo/issues/42",
        )
        stub3 = StubGitHub(
            timeline_pages=[{"event": "cross-referenced", "source": {"issue": pr_closed_fix}}]
        )
        res3 = Verifier(stub3.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res3.status, "uncertain")
        self.assertEqual(res3.reasons, ("closed_pr",))

        # connected without disconnected -> possible_competing_pr
        stub4 = StubGitHub(timeline_pages=[{"event": "connected"}])
        res4 = Verifier(stub4.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res4.status, "uncertain")
        self.assertEqual(res4.reasons, ("possible_competing_pr",))

        # Open same-repo cross-referencing issue -> related_issue
        open_issue_ref = {
            "number": 99,
            "state": "open",
            "repository": {"full_name": "org/repo"},
            "html_url": "https://github.com/org/repo/issues/99",
        }
        stub5 = StubGitHub(
            timeline_pages=[{"event": "cross-referenced", "source": {"issue": open_issue_ref}}]
        )
        res5 = Verifier(stub5.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res5.status, "uncertain")
        self.assertEqual(res5.reasons, ("related_issue",))
        self.assertIn("https://github.com/org/repo/issues/99", res5.evidence_urls)

        # parent_issue_added -> related_issue
        stub6 = StubGitHub(timeline_pages=[{"event": "parent_issue_added"}])
        res6 = Verifier(stub6.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res6.status, "uncertain")
        self.assertEqual(res6.reasons, ("related_issue",))

    def test_timeline_near_misses_ignored(self):
        # Other-repo PR with "Fixes #42", closed PR mentioning #42, closed issue ref,
        # connected then disconnected -> all ignored -> eligible!
        other_repo_pr = _pr_item(
            repo="other/repo",
            number=500,
            state="open",
            body="Fixes #42",
        )
        closed_mention_pr = _pr_item(
            repo="org/repo",
            number=104,
            state="closed",
            body="Mentioning #42 only",
        )
        closed_issue_ref = {
            "number": 88,
            "state": "closed",
            "repository": {"full_name": "org/repo"},
            "html_url": "https://github.com/org/repo/issues/88",
        }
        stub = StubGitHub(
            timeline_pages=[
                {"event": "cross-referenced", "source": {"issue": other_repo_pr}},
                {"event": "cross-referenced", "source": {"issue": closed_mention_pr}},
                {"event": "cross-referenced", "source": {"issue": closed_issue_ref}},
                {"event": "connected"},
                {"event": "disconnected"},
            ]
        )
        res = Verifier(stub.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res.status, "eligible")
        self.assertEqual(res.reasons, ())

    def test_claims_active_stale_weak_and_near_misses(self):
        # Strong claims within 30 days -> active_claim (blocked)
        for phrase in (
            "I'm working on this right now.",
            "I am working on a fix.",
            "I'll open a PR tonight.",
            "/take",
            "/assign",
        ):
            with self.subTest(strong=phrase):
                stub = StubGitHub(
                    issue=_issue_payload(comments=1),
                    timeline_pages=[_comment_event(body=phrase, days_ago=10)],
                )
                res = Verifier(stub.make_client()).verify_issue("org/repo", 42)
                self.assertEqual(res.status, "blocked")
                self.assertEqual(res.reasons, ("active_claim",))
                self.assertEqual(res.checks_completed, ("issue", "timeline"))

        # Strong claim older than 30 days -> possible_claim (uncertain)
        stub_old = StubGitHub(
            issue=_issue_payload(comments=1),
            timeline_pages=[_comment_event(body="I'm working on this.", days_ago=31)],
        )
        res_old = Verifier(stub_old.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res_old.status, "uncertain")
        self.assertEqual(res_old.reasons, ("possible_claim",))

        # Weak claims -> possible_claim (uncertain)
        for phrase in (
            "Can I work on this?",
            "I'd like to work on this",
            "Can I take this?",
            "Please assign me",
            "I can help with this",
        ):
            with self.subTest(weak=phrase):
                stub = StubGitHub(
                    issue=_issue_payload(comments=1),
                    timeline_pages=[_comment_event(body=phrase, days_ago=1)],
                )
                res = Verifier(stub.make_client()).verify_issue("org/repo", 42)
                self.assertEqual(res.status, "uncertain")
                self.assertEqual(res.reasons, ("possible_claim",))

        # Withdrawn claim by same user cancels active claim -> eligible
        for withdrawal in (
            "Sorry, I'm no longer working on this.",
            "I can't continue on this issue.",
            "Feel free to take this one!",
            "/unassign",
        ):
            with self.subTest(withdrawal=withdrawal):
                stub = StubGitHub(
                    issue=_issue_payload(comments=2),
                    timeline_pages=[
                        _comment_event(login="alice", body="I'm working on this.", days_ago=5),
                        _comment_event(login="alice", body=withdrawal, days_ago=2),
                    ],
                )
                res = Verifier(stub.make_client()).verify_issue("org/repo", 42)
                self.assertEqual(res.status, "eligible")
                self.assertEqual(res.reasons, ())

        # Withdrawal by a DIFFERENT user does not cancel alice's claim
        stub_other_withdraw = StubGitHub(
            issue=_issue_payload(comments=2),
            timeline_pages=[
                _comment_event(login="alice", body="I'm working on this.", days_ago=5),
                _comment_event(login="bob", body="Feel free to take it", days_ago=2),
            ],
        )
        res_ow = Verifier(stub_other_withdraw.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res_ow.status, "blocked")
        self.assertEqual(res_ow.reasons, ("active_claim",))

        # Near misses: bot comment, quoted claim, code block, negation, question -> eligible
        near_miss_events = [
            _comment_event(login="triage-bot", user_type="Bot", body="/assign"),
            _comment_event(login="github-actions[bot]", user_type="User", body="I'm working on this."),
            _comment_event(login="carol", body="> I'm working on this\nThanks for the report!"),
            _comment_event(login="dave", body="Use ```\n/take\n``` or `/assign` to claim."),
            _comment_event(login="erin", body="Not working on this at the moment."),
            _comment_event(login="frank", body="Are you working on this?"),
        ]
        stub_nm = StubGitHub(
            issue=_issue_payload(comments=len(near_miss_events)),
            timeline_pages=near_miss_events,
        )
        res_nm = Verifier(stub_nm.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res_nm.status, "eligible")
        self.assertEqual(res_nm.reasons, ())

    def test_pr_search_matching_prefix_guard_and_dedupe(self):
        # #42 must NOT match #421 or unrelated text or other/repo#42
        non_matching = [
            _pr_item(number=201, state="open", body="Fixes #421"),
            _pr_item(number=202, state="open", body="Version 1.42 release"),
            _pr_item(number=203, state="open", body="Fixes other/repo#42"),
        ]
        stub_clean = StubGitHub(
            pr_search={"total_count": 3, "incomplete_results": False, "items": non_matching}
        )
        res_clean = Verifier(stub_clean.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res_clean.status, "eligible")
        self.assertEqual(res_clean.reasons, ())

        # Open PR with closing keyword in pr_search -> competing_pr, stops before policy
        pr_fix = _pr_item(number=204, state="open", title="Fixes #42", body="Ready")
        stub_block = StubGitHub(
            pr_search={"total_count": 1, "incomplete_results": False, "items": [pr_fix]}
        )
        res_block = Verifier(stub_block.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res_block.status, "blocked")
        self.assertEqual(res_block.reasons, ("competing_pr",))
        self.assertEqual(res_block.checks_completed, ("issue", "timeline", "pr_search"))
        self.assertEqual(len(stub_block.calls), 3)

        # Duplicate PR in both timeline and pr_search -> deduplicated reasons & URLs
        pr_mention = _pr_item(number=205, state="open", body="Mentions #42")
        stub_dedupe = StubGitHub(
            timeline_pages=[{"event": "cross-referenced", "source": {"issue": pr_mention}}],
            pr_search={"total_count": 1, "incomplete_results": False, "items": [pr_mention]},
        )
        res_dedupe = Verifier(stub_dedupe.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res_dedupe.status, "uncertain")
        self.assertEqual(res_dedupe.reasons, ("possible_competing_pr",))
        self.assertEqual(res_dedupe.evidence_urls, ("https://github.com/org/repo/pull/205",))

        # Closed PR with closing keyword in pr_search -> closed_pr
        pr_closed = _pr_item(number=206, state="closed", body="Fixes #42")
        stub_closed = StubGitHub(
            pr_search={"total_count": 1, "incomplete_results": False, "items": [pr_closed]}
        )
        res_closed = Verifier(stub_closed.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res_closed.status, "uncertain")
        self.assertEqual(res_closed.reasons, ("closed_pr",))

    def test_policy_conflict_restriction_disclosure_404_null_and_caching(self):
        # Unconditional ban -> policy_conflict (blocked)
        stub_ban = StubGitHub(
            contributing="We do not accept AI-generated or AI-assisted pull requests."
        )
        res_ban = Verifier(stub_ban.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res_ban.status, "blocked")
        self.assertEqual(res_ban.reasons, ("policy_conflict",))
        self.assertEqual(res_ban.evidence_urls, ("https://github.com/org/repo/blob/main/CONTRIBUTING.md",))

        # Conditional bans -> policy_restriction (uncertain)
        for text in (
            "Do not submit AI-generated code unless thoroughly reviewed and tested.",
            "Pull requests written entirely by AI will be closed.",
            "Low-quality AI-assisted contributions are not accepted.",
            "AI-generated PRs are not allowed without human review.",
        ):
            with self.subTest(restriction=text):
                stub_r = StubGitHub(contributing=text)
                res_r = Verifier(stub_r.make_client()).verify_issue("org/repo", 42)
                self.assertEqual(res_r.status, "uncertain")
                self.assertEqual(res_r.reasons, ("policy_restriction",))

        # Disclosure-only -> eligible, recorded in limitations
        stub_disc = StubGitHub(
            contributing="Please disclose any AI tools used in your pull request description."
        )
        res_disc = Verifier(stub_disc.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res_disc.status, "eligible")
        self.assertEqual(res_disc.reasons, ())
        self.assertTrue(any("disclosure" in lim.lower() for lim in res_disc.limitations))

        # Confirmed null contributing and 404 readme -> eligible, recorded in limitations
        stub_missing = StubGitHub(
            profile=_profile_payload(contributing=False, readme=True),
            readme=FakeResponse(status_code=404),
        )
        res_missing = Verifier(stub_missing.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res_missing.status, "eligible")
        self.assertEqual(res_missing.reasons, ())
        self.assertTrue(any("CONTRIBUTING" in lim for lim in res_missing.limitations))
        self.assertTrue(any("404" in lim for lim in res_missing.limitations))

        # Policy fetched ONCE for two issues in the same repo
        stub_cache = StubGitHub(
            extra_routes={
                "https://api.github.com/repos/org/repo/issues/43": FakeResponse(
                    json_data=_issue_payload(number=43)
                ),
                "https://api.github.com/repos/org/repo/issues/43/timeline": FakeResponse(
                    json_data=[]
                ),
            }
        )
        v = Verifier(stub_cache.make_client())
        r1 = v.verify_issue("org/repo", 42)
        r2 = v.verify_issue("org/repo", 43)
        self.assertEqual(r1.status, "eligible")
        self.assertEqual(r2.status, "eligible")
        policy_urls = [
            c["url"]
            for c in stub_cache.calls
            if "/community/profile" in c["url"] or "/contents/" in c["url"]
        ]
        # 1 profile + 1 CONTRIBUTING + 1 README = 3 total across BOTH issues
        self.assertEqual(len(policy_urls), 3)

    def test_each_check_failing_on_its_own_gives_uncertain_never_eligible(self):
        # 1. issue fails
        stub_issue = StubGitHub(issue=FakeResponse(status_code=500))
        res_issue = Verifier(stub_issue.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res_issue.status, "uncertain")
        self.assertIn("incomplete_issue", res_issue.reasons)
        self.assertNotIn("issue", res_issue.checks_completed)

        # 2. timeline fails (HTTP error)
        stub_tl = StubGitHub(timeline_pages=[FakeResponse(status_code=500)])
        res_tl = Verifier(stub_tl.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res_tl.status, "uncertain")
        self.assertIn("incomplete_timeline", res_tl.reasons)
        self.assertNotIn("timeline", res_tl.checks_completed)

        # 2b. timeline incomplete when issue.comments > commented events received
        stub_tl_short = StubGitHub(
            issue=_issue_payload(comments=3),
            timeline_pages=[_comment_event(body="Only one comment returned.")],
        )
        res_tl_short = Verifier(stub_tl_short.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res_tl_short.status, "uncertain")
        self.assertIn("incomplete_timeline", res_tl_short.reasons)
        self.assertNotIn("timeline", res_tl_short.checks_completed)

        # 3. pr_search fails (HTTP error, incomplete_results: true, total_count > len(items), Link next)
        for name, resp in (
            ("http_500", FakeResponse(status_code=500)),
            ("incomplete_flag", FakeResponse(json_data={"total_count": 0, "incomplete_results": True, "items": []})),
            ("more_than_one_page", FakeResponse(json_data={"total_count": 150, "incomplete_results": False, "items": []})),
            (
                "next_link_header",
                FakeResponse(
                    json_data={"total_count": 1, "incomplete_results": False, "items": []},
                    headers={"Link": '<https://api.github.com/search/issues?page=2>; rel="next"'},
                ),
            ),
        ):
            with self.subTest(pr_search=name):
                stub_ps = StubGitHub(pr_search=resp)
                res_ps = Verifier(stub_ps.make_client()).verify_issue("org/repo", 42)
                self.assertEqual(res_ps.status, "uncertain")
                self.assertIn("incomplete_pr_search", res_ps.reasons)
                self.assertNotIn("pr_search", res_ps.checks_completed)

        # 4. policy fails (profile 500, file > 100KB)
        stub_pol = StubGitHub(profile=FakeResponse(status_code=500))
        res_pol = Verifier(stub_pol.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res_pol.status, "uncertain")
        self.assertIn("incomplete_policy", res_pol.reasons)
        self.assertNotIn("policy", res_pol.checks_completed)

        oversize = "a" * (100 * 1024 + 1)
        stub_big = StubGitHub(contributing=oversize)
        res_big = Verifier(stub_big.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res_big.status, "uncertain")
        self.assertIn("incomplete_policy", res_big.reasons)
        self.assertNotIn("policy", res_big.checks_completed)

    def test_untrusted_evidence_urls_filtered_out(self):
        bad_issue = _issue_payload(
            state="closed",
            html_url="https://evil.example/org/repo/issues/42",
        )
        stub = StubGitHub(issue=bad_issue)
        res = Verifier(stub.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res.status, "blocked")
        self.assertEqual(res.evidence_urls, ())

    def test_expanded_claims_sentence_splitting_and_withdrawals(self):
        # Strong claims (all active_claim when within 30 days)
        strong_phrases = (
            "I'm working on the fix",
            "I'm working on fixing this",
            "I've started working on this",
            "I'll take this",
            "I will work on this",
            "I'll work on a fix",
            "I'll be submitting a PR",
            "I have opened a PR",
            "take",
            "I'm working on this. Should I target main?",
            "I'm working on this, feel free to take a look at my branch",
        )
        for phrase in strong_phrases:
            with self.subTest(strong=phrase):
                stub = StubGitHub(
                    issue=_issue_payload(comments=1),
                    timeline_pages=[_comment_event(body=phrase, days_ago=3)],
                )
                res = Verifier(stub.make_client()).verify_issue("org/repo", 42)
                self.assertEqual(res.status, "blocked")
                self.assertEqual(res.reasons, ("active_claim",))

        # Broad + question-wrapped strong + mixed claim/withdrawal -> possible_claim
        broad_phrases = (
            "I want to work on this issue",
            "Can I be assigned to this?",
            "Could you assign this issue to me?",
            "Can I pick this up?",
            "I'd like to give it a try",
            "Working on this now",
            "I'm working on this, any objections?",
            "I'll submit a PR this week, I can't work on it before Friday",
            "On it!",
            "I'm on it",
            "I am on it",
            "Claiming this",
            "I'm claiming this",
            "Taking this",
            "I am taking this",
            "Started working on this",
            "I started working on this",
            "Looking into this",
            "I'm looking into this",
            "Going to tackle this",
            "I'm going to handle this",
            "I am going to fix this",
            "PR incoming",
            "I have a fix",
            "I've got a patch",
            "Let me handle this",
            "I can take care of this one too",
            "I would like to contribute to this issue",
            "Interested in contributing to this",
            "Opened #55 to fix this",
        )
        for phrase in broad_phrases:
            with self.subTest(possible=phrase):
                stub = StubGitHub(
                    issue=_issue_payload(comments=1),
                    timeline_pages=[_comment_event(body=phrase, days_ago=3)],
                )
                res = Verifier(stub.make_client()).verify_issue("org/repo", 42)
                self.assertEqual(res.status, "uncertain")
                self.assertEqual(res.reasons, ("possible_claim",))

        # Non-claims (including conditional/third-person/variable-assignment) -> eligible
        not_claims = (
            "Please take a look",
            "I'll take a look",
            "This can take a while",
            "Has anyone claimed this?",
            "Are you working on this?",
            "When I open a PR, CI fails",
            "If I submit a PR, the bot complains",
            "I assign a value to x",
            "I claim that this is a bug",
            "Someone opened a PR, I reviewed it",
            "Someone opened #55 earlier",
            "Is anyone interested in contributing to this?",
            "Thanks for contributing to this repo",
        )
        for phrase in not_claims:
            with self.subTest(not_claim=phrase):
                stub = StubGitHub(
                    issue=_issue_payload(comments=1),
                    timeline_pages=[_comment_event(body=phrase, days_ago=3)],
                )
                res = Verifier(stub.make_client()).verify_issue("org/repo", 42)
                self.assertEqual(res.status, "eligible")
                self.assertEqual(res.reasons, ())

        # "feel free to take over" cancels earlier claim; mixed comment does NOT cancel earlier claim
        stub_over = StubGitHub(
            issue=_issue_payload(comments=2),
            timeline_pages=[
                _comment_event(login="alice", body="I'm working on this.", days_ago=5),
                _comment_event(login="alice", body="Feel free to take over", days_ago=1),
            ],
        )
        res_over = Verifier(stub_over.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res_over.status, "eligible")

        stub_no_cancel = StubGitHub(
            issue=_issue_payload(comments=2),
            timeline_pages=[
                _comment_event(login="alice", body="I'm working on this.", days_ago=5),
                _comment_event(
                    login="alice",
                    body="I'll submit a PR this week, I can't work on it before Friday",
                    days_ago=1,
                ),
            ],
        )
        res_nc = Verifier(stub_no_cancel.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res_nc.status, "blocked")
        self.assertEqual(res_nc.reasons, ("active_claim",))

    def test_human_comments_without_claim_add_limitation_only(self):
        # 2 human comments with no claim -> still eligible, limitation added
        stub = StubGitHub(
            issue=_issue_payload(comments=2),
            timeline_pages=[
                _comment_event(login="alice", body="Reproduced on Linux."),
                _comment_event(login="bob", body="Same here on macOS."),
            ],
        )
        res = Verifier(stub.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res.status, "eligible")
        self.assertEqual(res.reasons, ())
        self.assertIn(
            "2 comment(s) by people; no claim detected, read them before starting.",
            res.limitations,
        )

        # Only bot comments -> no human-comment limitation
        stub_bot = StubGitHub(
            issue=_issue_payload(comments=1),
            timeline_pages=[
                _comment_event(login="triage-bot", user_type="Bot", body="Labeled."),
            ],
        )
        res_bot = Verifier(stub_bot.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res_bot.status, "eligible")
        self.assertFalse(any("comment(s) by people" in lim for lim in res_bot.limitations))

        # Human comment WITH claim -> no "no claim detected" limitation
        stub_claim = StubGitHub(
            issue=_issue_payload(comments=1),
            timeline_pages=[_comment_event(login="alice", body="Can I pick this up?")],
        )
        res_claim = Verifier(stub_claim.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res_claim.status, "uncertain")
        self.assertFalse(any("comment(s) by people" in lim for lim in res_claim.limitations))

    def test_reporter_ownership_uses_claim_classifier(self):
        bodies = (
            "I can submit a PR",
            "I'd like to work on this",
            "Happy to send a PR.",
            "I will open a PR for this. Is that ok?",
            "I'm happy to submit a PR if this is accepted, thoughts?",
        )
        for body in bodies:
            with self.subTest(body=body):
                stub = StubGitHub(issue=_issue_payload(body=body))
                res = Verifier(stub.make_client()).verify_issue("org/repo", 42)
                self.assertEqual(res.status, "uncertain")
                self.assertIn("reporter_may_own", res.reasons)

        # Non-claim issue bodies with conditional/assignment wording stay eligible
        for body in (
            "When I open a PR, CI fails with exit code 1.",
            "If I assign a value to x, the parser crashes.",
        ):
            with self.subTest(non_claim_body=body):
                stub = StubGitHub(issue=_issue_payload(body=body))
                res = Verifier(stub.make_client()).verify_issue("org/repo", 42)
                self.assertEqual(res.status, "eligible")
                self.assertEqual(res.reasons, ())

    def test_policy_line_wrapping_discouraging_and_ban_specificity(self):
        # Wrapped unconditional ban & direct LLM write ban -> policy_conflict (blocked)
        for text in (
            "We do not accept pull requests that are\ngenerated by AI.",
            "Don't use LLMs to write pull requests.",
        ):
            with self.subTest(conflict=text):
                stub = StubGitHub(contributing=text)
                res = Verifier(stub.make_client()).verify_issue("org/repo", 42)
                self.assertEqual(res.status, "blocked")
                self.assertEqual(res.reasons, ("policy_conflict",))

        # Wrapped conditional, unrelated AI+ban sentences, bare "- No AI", "fully", discouraging -> policy_restriction
        for text in (
            "Do not submit AI-generated code\nunless you have reviewed it.",
            "AI tools are allowed, but do not submit code you do not understand.",
            "Do not include your LLM API keys in commits.",
            "- No AI\n- Be respectful",
            "We do not accept pull requests that are fully generated by AI.",
            "We discourage AI-generated pull requests.",
            "Please refrain from submitting AI-assisted contributions.",
            "Please avoid submitting AI-generated code.",
        ):
            with self.subTest(restriction=text):
                stub = StubGitHub(contributing=text)
                res = Verifier(stub.make_client()).verify_issue("org/repo", 42)
                self.assertEqual(res.status, "uncertain")
                self.assertEqual(res.reasons, ("policy_restriction",))

        # Negated discouraging wording does not restrict
        stub_ok = StubGitHub(contributing="We do not discourage AI tools for writing code.")
        res_ok = Verifier(stub_ok.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res_ok.status, "eligible")
        self.assertEqual(res_ok.reasons, ())

        # Short heading in CONTRIBUTING restricts; long unrelated list item does not
        stub_heading = StubGitHub(contributing="## No LLMs\nPlease read the style guide.")
        res_heading = Verifier(stub_heading.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res_heading.status, "uncertain")
        self.assertEqual(res_heading.reasons, ("policy_restriction",))

        # Ordinary README prose mentioning LLMs/AI does not trigger policy_restriction
        readme_clean_cases = (
            "All of this comes from the graph and git history, with no LLM, so the same diff always gets the same answer.",
            "AI peers from rival labs (Claude, Gemini, GPT) who own their work, review and reject each other's pull requests, and improve their own tools and rules.",
            "- No AI\n- Built with pure Python",
        )
        for readme_text in readme_clean_cases:
            with self.subTest(readme_clean=readme_text[:40]):
                stub_rc = StubGitHub(contributing="Contributions are welcome.", readme=readme_text)
                res_rc = Verifier(stub_rc.make_client()).verify_issue("org/repo", 42)
                self.assertEqual(res_rc.status, "eligible")
                self.assertEqual(res_rc.reasons, ())

        # README still detects unconditional direct bans, conditional direct bans, and discouraging wording
        stub_rb = StubGitHub(
            contributing="Contributions are welcome.",
            readme="We do not accept AI-generated pull requests.",
        )
        res_rb = Verifier(stub_rb.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res_rb.status, "blocked")
        self.assertEqual(res_rb.reasons, ("policy_conflict",))

        for readme_restriction in (
            "Do not submit AI-generated code unless you have reviewed it.",
            "We do not accept pull requests that are fully generated by AI.",
            "Pull requests written entirely by AI will be closed.",
            "Low-quality AI-assisted contributions are not accepted.",
            "We discourage AI-generated pull requests.",
            "Please refrain from submitting AI-assisted contributions.",
            "Please avoid submitting AI-generated code.",
        ):
            with self.subTest(readme_restriction=readme_restriction):
                stub_rr = StubGitHub(
                    contributing="Contributions are welcome.",
                    readme=readme_restriction,
                )
                res_rr = Verifier(stub_rr.make_client()).verify_issue("org/repo", 42)
                self.assertEqual(res_rr.status, "uncertain")
                self.assertEqual(res_rr.reasons, ("policy_restriction",))

    def test_missing_issue_fields_and_unreadable_cross_reference_are_incomplete(self):
        for field, bad_val in (
            ("state", None),
            ("locked", "false"),
            ("assignees", None),
            ("comments", "0"),
            ("title", None),
        ):
            with self.subTest(missing_or_bad=field):
                payload = _issue_payload()
                payload[field] = bad_val
                stub = StubGitHub(issue=payload)
                res = Verifier(stub.make_client()).verify_issue("org/repo", 42)
                self.assertEqual(res.status, "uncertain")
                self.assertIn("incomplete_issue", res.reasons)
                self.assertNotIn("issue", res.checks_completed)

        # Missing required key entirely
        payload_missing = _issue_payload()
        del payload_missing["assignees"]
        stub_missing = StubGitHub(issue=payload_missing)
        res_missing = Verifier(stub_missing.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res_missing.status, "uncertain")
        self.assertIn("incomplete_issue", res_missing.reasons)
        self.assertNotIn("issue", res_missing.checks_completed)

        # Cross-referenced event missing source.issue or unreadable repo -> incomplete_timeline
        for name, ev in (
            ("missing_source", {"event": "cross-referenced"}),
            ("missing_repo", {"event": "cross-referenced", "source": {"issue": {"number": 9, "state": "open"}}}),
        ):
            with self.subTest(cross_ref=name):
                stub_cr = StubGitHub(timeline_pages=[ev])
                res_cr = Verifier(stub_cr.make_client()).verify_issue("org/repo", 42)
                self.assertEqual(res_cr.status, "uncertain")
                self.assertIn("incomplete_timeline", res_cr.reasons)
                self.assertNotIn("timeline", res_cr.checks_completed)

    def test_gh_prefix_reference_matching(self):
        # Open "Fixes GH-42" in timeline -> competing_pr (blocked)
        pr_gh = _pr_item(number=301, state="open", body="Fixes GH-42")
        stub_tl = StubGitHub(
            timeline_pages=[{"event": "cross-referenced", "source": {"issue": pr_gh}}]
        )
        res_tl = Verifier(stub_tl.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res_tl.status, "blocked")
        self.assertEqual(res_tl.reasons, ("competing_pr",))

        # Open "Fixes GH-42" in pr_search -> competing_pr; "Fixes GH-421" must NOT match
        stub_ps = StubGitHub(
            pr_search={"total_count": 1, "incomplete_results": False, "items": [pr_gh]}
        )
        res_ps = Verifier(stub_ps.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res_ps.status, "blocked")
        self.assertEqual(res_ps.reasons, ("competing_pr",))

        pr_gh_421 = _pr_item(number=302, state="open", body="Fixes GH-421")
        stub_421 = StubGitHub(
            pr_search={"total_count": 1, "incomplete_results": False, "items": [pr_gh_421]}
        )
        res_421 = Verifier(stub_421.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res_421.status, "eligible")
        self.assertEqual(res_421.reasons, ())

    def test_rate_limit_exhaustion_stops_client_and_failed_policy_is_cached(self):
        # Rate-limit retries exhausted -> client stops for rest of run
        sleeps: list[float] = []
        calls = 0

        def always_429(url, **kwargs):
            nonlocal calls
            calls += 1
            return FakeResponse(status_code=429, headers={"Retry-After": "1"})

        client = GitHubClient(http_get=always_429, sleep=sleeps.append, now=lambda: NOW)
        with self.assertRaises(RateLimitError):
            client.get_json("https://api.github.com/repos/org/repo/issues/1")
        self.assertEqual(calls, 3)
        self.assertEqual(sleeps, [1.0, 1.0])
        self.assertTrue(client.stopped)

        with self.assertRaises(ClientStoppedError):
            client.get_json("https://api.github.com/repos/org/repo/issues/2")
        self.assertEqual(calls, 3)

        # Failed policy profile is cached per repo: 2 issues -> 3 profile attempts total, not 6
        stub_fail_pol = StubGitHub(
            profile=FakeResponse(status_code=500),
            extra_routes={
                "https://api.github.com/repos/org/repo/issues/43": FakeResponse(
                    json_data=_issue_payload(number=43)
                ),
                "https://api.github.com/repos/org/repo/issues/43/timeline": FakeResponse(
                    json_data=[]
                ),
            },
        )
        v = Verifier(stub_fail_pol.make_client())
        r1 = v.verify_issue("org/repo", 42)
        r2 = v.verify_issue("org/repo", 43)
        self.assertEqual(r1.status, "uncertain")
        self.assertIn("incomplete_policy", r1.reasons)
        self.assertEqual(r2.status, "uncertain")
        self.assertIn("incomplete_policy", r2.reasons)
        profile_calls = [c for c in stub_fail_pol.calls if "/community/profile" in c["url"]]
        self.assertEqual(len(profile_calls), 3)

    def test_403_with_only_retry_after_header_is_retried(self):
        sleeps: list[float] = []
        responses = [
            FakeResponse(
                status_code=403,
                headers={"Retry-After": "12"},
                json_data={"message": "Forbidden"},
            ),
            FakeResponse(status_code=200, json_data={"ok": True}),
        ]
        client = GitHubClient(
            http_get=lambda url, **kw: responses.pop(0),
            sleep=sleeps.append,
            now=lambda: NOW,
        )
        data = client.get_json("https://api.github.com/repos/org/repo/issues/1")
        self.assertEqual(data, {"ok": True})
        self.assertEqual(sleeps, [12.0])
        self.assertEqual(client.requests_made, 2)

    def test_search_pacer_limits_46_searches_under_30_per_minute_and_exempts_wait_cap(self):
        clock = [0.0]
        search_starts: list[float] = []
        non_search_sleeps: list[float] = []

        def fake_sleep(seconds: float) -> None:
            clock[0] += seconds

        def fake_get(url, **kwargs):
            if "/search/" in url:
                search_starts.append(clock[0])
                return FakeResponse(
                    json_data={"total_count": 0, "incomplete_results": False, "items": []}
                )
            if url.endswith("/timeline"):
                return FakeResponse(json_data=[])
            if url.endswith("/community/profile"):
                return FakeResponse(
                    json_data=_profile_payload(repo="org/repo", contributing=False, readme=False)
                )
            return FakeResponse(json_data=_issue_payload(number=1))

        pacer = SearchPacer(monotonic=lambda: clock[0])
        discovery_client = GitHubClient(
            max_requests=400,
            http_get=fake_get,
            sleep=fake_sleep,
            now=lambda: NOW,
            search_pacer=pacer,
        )
        verification_client = GitHubClient(
            http_get=fake_get,
            sleep=fake_sleep,
            now=lambda: NOW,
            search_pacer=pacer,
        )

        # 6 discovery searches
        for i in range(6):
            discovery_client.get_json(
                "https://api.github.com/search/issues",
                params={"q": f"test{i}", "per_page": 100},
            )
        # Non-search requests are not delayed
        t_before_core = clock[0]
        discovery_client.get_json("https://api.github.com/repos/org/repo/issues/1")
        discovery_client.get_json("https://api.github.com/repos/org/repo/issues/2")
        self.assertEqual(clock[0], t_before_core)

        # 40 verification checks (each issues 1 /search/issues call; shared pacer with discovery)
        v = Verifier(verification_client)
        for i in range(1, 41):
            res = v.verify_issue("org/repo", i)
            self.assertEqual(res.status, "eligible")

        self.assertEqual(len(search_starts), 46)
        # Consecutive /search/ starts are always >= 2.5s apart
        for a, b in zip(search_starts, search_starts[1:]):
            self.assertGreaterEqual(b - a, 2.5)
        # No 60s sliding window ever starts more than 30 searches
        for start in search_starts:
            in_window = sum(1 for t in search_starts if start <= t < start + 60.0)
            self.assertLessEqual(in_window, 30)
        # Spacing waits never count toward the 300s rate-limit wait cap
        self.assertEqual(discovery_client.total_sleep_seconds, 0.0)
        self.assertEqual(verification_client.total_sleep_seconds, 0.0)
        self.assertFalse(verification_client.stopped)
        # Even >300s of spacing alone never stops the client (130 * 2.5 = 325s)
        extra_clock = [0.0]
        extra_pacer = SearchPacer(monotonic=lambda: extra_clock[0])
        extra_client = GitHubClient(
            max_requests=200,
            http_get=fake_get,
            sleep=lambda s: extra_clock.__setitem__(0, extra_clock[0] + s),
            now=lambda: NOW,
            search_pacer=extra_pacer,
        )
        for i in range(130):
            extra_client.get_json("https://api.github.com/search/issues", params={"q": str(i)})
        self.assertGreater(extra_clock[0], 300.0)
        self.assertEqual(extra_client.total_sleep_seconds, 0.0)
        self.assertFalse(extra_client.stopped)

    def test_proactive_wait_when_ratelimit_remaining_zero_and_default_300_cap(self):
        # x-ratelimit-remaining: 0 waits before next request to SAME resource, not different resource
        sleeps: list[float] = []
        reset_epoch = int(NOW.timestamp()) + 20
        responses = [
            FakeResponse(
                status_code=200,
                json_data={"ok": 1},
                headers={
                    "x-ratelimit-remaining": "0",
                    "x-ratelimit-reset": str(reset_epoch),
                    "x-ratelimit-resource": "core",
                },
            ),
            FakeResponse(status_code=200, json_data={"items": []}),
            FakeResponse(status_code=200, json_data={"ok": 2}),
        ]
        clock = [0.0]

        def fake_sleep(s: float) -> None:
            sleeps.append(s)
            clock[0] += s

        client = GitHubClient(
            http_get=lambda url, **kw: responses.pop(0),
            sleep=fake_sleep,
            now=lambda: NOW,
            monotonic=lambda: clock[0],
        )
        client.get_json("https://api.github.com/repos/org/repo/issues/1")
        self.assertEqual(sleeps, [])
        # Search is a different resource -> not blocked by core's remaining=0
        client.get_json("https://api.github.com/search/issues", params={"q": "x"})
        self.assertEqual(sleeps, [])
        # Next core request waits 20 + 1 = 21s BEFORE sending
        client.get_json("https://api.github.com/repos/org/repo/issues/2")
        self.assertEqual(sleeps, [21.0])
        self.assertEqual(client.total_sleep_seconds, 21.0)

        # Proactive wait exceeding 120s stops the client without sending the next request
        calls_over = 0

        def over_cap_get(url, **kw):
            nonlocal calls_over
            calls_over += 1
            return FakeResponse(
                status_code=200,
                json_data={"ok": True},
                headers={
                    "x-ratelimit-remaining": "0",
                    "x-ratelimit-reset": str(int(NOW.timestamp()) + 180),
                    "x-ratelimit-resource": "core",
                },
            )

        client_over = GitHubClient(
            http_get=over_cap_get,
            sleep=lambda s: (_ for _ in ()).throw(AssertionError("should not sleep")),
            now=lambda: NOW,
        )
        client_over.get_json("https://api.github.com/repos/org/repo/issues/1")
        with self.assertRaises(RateLimitError):
            client_over.get_json("https://api.github.com/repos/org/repo/issues/2")
        self.assertEqual(calls_over, 1)
        self.assertTrue(client_over.stopped)

        # Default GitHubClient max_requests is 300; request 301 is never sent
        sent = 0

        def count_get(url, **kw):
            nonlocal sent
            sent += 1
            return FakeResponse(json_data={"ok": True})

        default_client = GitHubClient(
            http_get=count_get,
            sleep=lambda s: None,
            now=lambda: NOW,
        )
        self.assertEqual(default_client.max_requests, 300)
        for i in range(300):
            default_client.get_json(f"https://api.github.com/repos/org/repo/issues/{i + 1}")
        with self.assertRaises(BudgetExhaustedError):
            default_client.get_json("https://api.github.com/repos/org/repo/issues/301")
        self.assertEqual(sent, 300)
        self.assertEqual(default_client.requests_made, 300)

    def test_clock_skew_ahead_by_0_5_30_90_seconds_with_and_without_date_header(self):
        # Simulate GitHub enforcing rate-limit reset at server_t0 + 20s while local clock
        # is ahead by 0, 5, 30, or 90 seconds, both with and without a Date header.
        for skew_secs in (0, 5, 30, 90):
            for include_date in (True, False):
                with self.subTest(skew=skew_secs, include_date=include_date):
                    server_now = [int(NOW.timestamp())]
                    mono = [0.0]
                    reset_at = server_now[0] + 20

                    def fake_sleep(seconds: float) -> None:
                        server_now[0] += seconds
                        mono[0] += seconds

                    def fake_get(url, **kwargs):
                        if server_now[0] < reset_at:
                            headers = {
                                "x-ratelimit-remaining": "0",
                                "x-ratelimit-reset": str(reset_at),
                                "x-ratelimit-resource": "core",
                            }
                            if include_date:
                                dt = datetime.fromtimestamp(server_now[0], tz=timezone.utc)
                                headers["Date"] = format_datetime(dt, usegmt=True)
                            return FakeResponse(status_code=403, headers=headers)
                        return FakeResponse(status_code=200, json_data={"ok": True})

                    client = GitHubClient(
                        http_get=fake_get,
                        sleep=fake_sleep,
                        now=lambda: server_now[0] + skew_secs,
                        monotonic=lambda: mono[0],
                    )
                    data = client.get_json("https://api.github.com/repos/org/repo/issues/1")
                    self.assertEqual(data, {"ok": True})
                    self.assertFalse(client.stopped)
                    self.assertGreaterEqual(server_now[0], reset_at)

                    # Also verify proactive remaining=0 on a 200 response followed by a 2nd request
                    server_now2 = [int(NOW.timestamp())]
                    mono2 = [0.0]
                    reset_at2 = server_now2[0] + 20
                    first_done = [False]

                    def fake_sleep2(seconds: float) -> None:
                        server_now2[0] += seconds
                        mono2[0] += seconds

                    def fake_get2(url, **kwargs):
                        headers = {
                            "x-ratelimit-remaining": "0",
                            "x-ratelimit-reset": str(reset_at2),
                            "x-ratelimit-resource": "core",
                        }
                        if include_date:
                            dt = datetime.fromtimestamp(server_now2[0], tz=timezone.utc)
                            headers["Date"] = format_datetime(dt, usegmt=True)
                        if not first_done[0]:
                            first_done[0] = True
                            return FakeResponse(status_code=200, json_data={"first": True}, headers=headers)
                        if server_now2[0] < reset_at2:
                            return FakeResponse(status_code=403, headers=headers)
                        return FakeResponse(status_code=200, json_data={"second": True})

                    client2 = GitHubClient(
                        http_get=fake_get2,
                        sleep=fake_sleep2,
                        now=lambda: server_now2[0] + skew_secs,
                        monotonic=lambda: mono2[0],
                    )
                    self.assertEqual(
                        client2.get_json("https://api.github.com/repos/org/repo/issues/1"),
                        {"first": True},
                    )
                    self.assertEqual(
                        client2.get_json("https://api.github.com/repos/org/repo/issues/2"),
                        {"second": True},
                    )
                    self.assertFalse(client2.stopped)
                    self.assertGreaterEqual(server_now2[0], reset_at2)

    def test_policy_avoid_using_ai_disclosure_specificity_and_six_word_limit(self):
        # "Please avoid using AI to write pull requests." is policy_restriction in both files
        for kind in ("contributing", "readme"):
            with self.subTest(avoid_ai=kind):
                kwargs = (
                    {"contributing": "Please avoid using AI to write pull requests.", "readme": "Overview."}
                    if kind == "contributing"
                    else {"contributing": "Welcome.", "readme": "Please avoid using AI to write pull requests."}
                )
                stub = StubGitHub(**kwargs)
                res = Verifier(stub.make_client()).verify_issue("org/repo", 42)
                self.assertEqual(res.status, "uncertain")
                self.assertEqual(res.reasons, ("policy_restriction",))

        # "Avoid using" without an AI term as its object is NOT policy_restriction
        for text in (
            "Avoid using tabs when contributing to this AI project.",
            "Avoid using global state in AI code.",
        ):
            with self.subTest(avoid_non_ai=text):
                stub = StubGitHub(contributing=text, readme=text)
                res = Verifier(stub.make_client()).verify_issue("org/repo", 42)
                self.assertEqual(res.status, "eligible")
                self.assertEqual(res.reasons, ())

        # README describing an AI product using "state", "label", or "note" does NOT get disclosure note
        product_readmes = (
            "This AI framework manages workflow state and code generation.",
            "Note that our LLM agent labels GitHub issues automatically.",
            "Our AI assistant helps label issues and track state in code reviews.",
        )
        for text in product_readmes:
            with self.subTest(readme_no_disclosure=text):
                stub = StubGitHub(contributing="Contributions are welcome.", readme=text)
                res = Verifier(stub.make_client()).verify_issue("org/repo", 42)
                self.assertEqual(res.status, "eligible")
                self.assertFalse(any("disclosure" in lim.lower() for lim in res.limitations))

        # README explicitly requesting disclosure for AI-made contributions DOES get disclosure note
        stub_disc = StubGitHub(
            contributing="Contributions are welcome.",
            readme="Please disclose any AI-assisted code in your pull request description.",
        )
        res_disc = Verifier(stub_disc.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res_disc.status, "eligible")
        self.assertTrue(any("disclosure" in lim.lower() for lim in res_disc.limitations))

        # Explicit ban in CONTRIBUTING is policy_restriction regardless of length
        for explicit_ban in (
            "- Strictly no AI tools allowed here",
            "## Strictly no AI tools allowed here",
            "- Strictly no AI tools are allowed here",
            "## Strictly no AI tools are allowed here",
            "Strictly no AI tools are allowed here in this repository.",
        ):
            with self.subTest(explicit_ban=explicit_ban):
                stub_eb = StubGitHub(contributing=explicit_ban)
                res_eb = Verifier(stub_eb.make_client()).verify_issue("org/repo", 42)
                self.assertEqual(res_eb.status, "uncertain")
                self.assertEqual(res_eb.reasons, ("policy_restriction",))

        # 6-word limit applies only to bare phrases like "No AI" / "No LLMs"
        for bare_short in ("- No AI", "## No LLMs", "- Strictly no AI here"):
            with self.subTest(bare_short=bare_short):
                stub_bs = StubGitHub(contributing=bare_short)
                res_bs = Verifier(stub_bs.make_client()).verify_issue("org/repo", 42)
                self.assertEqual(res_bs.status, "uncertain")
                self.assertEqual(res_bs.reasons, ("policy_restriction",))

        for bare_long in (
            "- We use git history with no LLM",
            "## Deterministic analysis from graph with no LLM",
        ):
            with self.subTest(bare_long=bare_long):
                stub_bl = StubGitHub(contributing=bare_long)
                res_bl = Verifier(stub_bl.make_client()).verify_issue("org/repo", 42)
                self.assertEqual(res_bl.status, "eligible")
                self.assertEqual(res_bl.reasons, ())

    def test_slash_claim_and_unclaim_bot_commands(self):
        # /claim within 30 days -> active_claim (blocked)
        stub_claim = StubGitHub(
            issue=_issue_payload(comments=1),
            timeline_pages=[_comment_event(login="alice", body="/claim", days_ago=2)],
        )
        res_claim = Verifier(stub_claim.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res_claim.status, "blocked")
        self.assertEqual(res_claim.reasons, ("active_claim",))

        # /claim followed by /unclaim from same user -> cancelled (eligible)
        stub_unclaim = StubGitHub(
            issue=_issue_payload(comments=2),
            timeline_pages=[
                _comment_event(login="alice", body="/claim", days_ago=3),
                _comment_event(login="alice", body="/unclaim", days_ago=1),
            ],
        )
        res_unclaim = Verifier(stub_unclaim.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res_unclaim.status, "eligible")
        self.assertEqual(res_unclaim.reasons, ())

    def test_not_ready_and_wait_before_starting_notices_mark_needs_triage(self):
        for body in (
            "This issue is not ready for contributions yet.",
            "This issue is not ready for development.",
            "Not yet ready for implementation.",
            "Please wait for maintainer approval before starting.",
            "Please wait before starting.",
            "Wait until the RFC is merged before opening a PR.",
        ):
            with self.subTest(not_ready=body):
                stub = StubGitHub(issue=_issue_payload(body=body))
                res = Verifier(stub.make_client()).verify_issue("org/repo", 42)
                self.assertEqual(res.status, "uncertain")
                self.assertIn("needs_triage_or_design", res.reasons)

        # Ordinary repro steps, software descriptions, or negated waits do not trigger needs_triage_or_design
        for body in (
            "Wait 5 seconds before starting the server to reproduce the timeout.",
            "No need to wait before starting.",
            "This issue is ready for contributions.",
            "The server is not ready for work when it boots",
            "Don't start the server until the port is free",
            "We wait for the lock before working on the queue",
        ):
            with self.subTest(ready=body):
                stub = StubGitHub(issue=_issue_payload(body=body))
                res = Verifier(stub.make_client()).verify_issue("org/repo", 42)
                self.assertEqual(res.status, "eligible")
                self.assertEqual(res.reasons, ())

    def test_claim_first_projects_add_limitation_without_changing_status(self):
        expected_lim = "This project asks you to claim the issue before starting."
        positive_examples = (
            "Comment `/claim` on an issue to take it",
            "Please comment to claim before starting",
            "Only the person who claimed it should open a PR for that issue.",
            "Please wait to be assigned before starting.",
            "Leave a comment on the issue before you start working",
        )
        for text in positive_examples:
            with self.subTest(contributing=text):
                stub = StubGitHub(contributing=text)
                res = Verifier(stub.make_client()).verify_issue("org/repo", 42)
                self.assertEqual(res.status, "eligible")
                self.assertEqual(res.reasons, ())
                self.assertIn(expected_lim, res.limitations)

            with self.subTest(issue_body=text):
                stub = StubGitHub(issue=_issue_payload(body=text))
                res = Verifier(stub.make_client()).verify_issue("org/repo", 42)
                self.assertEqual(res.status, "eligible")
                self.assertEqual(res.reasons, ())
                self.assertIn(expected_lim, res.limitations)

        # Negated assignment guidance and code-comment instructions must NOT add the limitation
        for text in (
            "No need to wait on an assignment",
            "Add a comment to the code before opening a PR",
        ):
            for location in ("contributing", "issue_body"):
                with self.subTest(non_claim_first=text, location=location):
                    if location == "contributing":
                        stub = StubGitHub(contributing=text)
                    else:
                        stub = StubGitHub(issue=_issue_payload(body=text))
                    res = Verifier(stub.make_client()).verify_issue("org/repo", 42)
                    self.assertEqual(res.status, "eligible")
                    self.assertEqual(res.reasons, ())
                    self.assertNotIn(expected_lim, res.limitations)

    def test_policy_ignores_markdown_link_targets_and_html_tags(self):
        # Real README sentence with [declares](docs/review.md#disclosure) must NOT add disclosure note
        readme_sentence = (
            "It can also compare the AI assistance a pull request "
            "[declares](docs/review.md#disclosure) with that evidence."
        )
        stub_readme = StubGitHub(
            contributing="Contributions are welcome.",
            readme=readme_sentence,
        )
        res_readme = Verifier(stub_readme.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res_readme.status, "eligible")
        self.assertEqual(res_readme.reasons, ())
        self.assertFalse(any("disclosure" in lim.lower() for lim in res_readme.limitations))

        # Ban wording hidden inside Markdown link targets or HTML tag attributes is ignored
        link_and_html_cases = (
            "Read our [guide](https://example.com/no-ai-generated-pull-requests) for details.",
            'Read our <a href="https://example.com/no-ai-generated-code" title="AI-generated PRs are prohibited">guide</a>.',
            '![status](https://img.shields.io/badge/no-ai-generated-prs-red)',
            "See the [handbook][no-ai-prs] for style rules.\n\n[no-ai-prs]: https://example.com/no-ai-generated-code",
        )
        for text in link_and_html_cases:
            with self.subTest(ignored=text[:45]):
                stub = StubGitHub(contributing=text, readme=text)
                res = Verifier(stub.make_client()).verify_issue("org/repo", 42)
                self.assertEqual(res.status, "eligible")
                self.assertEqual(res.reasons, ())
                self.assertFalse(any("disclosure" in lim.lower() for lim in res.limitations))

    def test_text_rules_finish_linearly_on_100kb_repetitive_inputs(self):
        size = 100 * 1024
        patterns = {
            "open_bracket": "[" * size,
            "open_anchor": ("<a " * ((size // 3) + 1))[:size],
            "unclosed_link": ("[a](" * ((size // 4) + 1))[:size],
            "nested_paren_link": ("[a]((b)" * ((size // 7) + 1))[:size],
            "html_comment_open": ("<!--" * ((size // 4) + 1))[:size],
            "spaces": " " * size,
            "newlines": "\n" * size,
            "stars": "*" * size,
            "underscores": "_" * size,
            "bold_a": ("**a" * ((size // 3) + 1))[:size],
            "backticks": "`" * size,
        }
        funcs = (
            ("_analyze_policy_text", verifier._analyze_policy_text),
            ("_asks_to_claim_before_starting", verifier._asks_to_claim_before_starting),
            ("_has_triage_body_signal", verifier._has_triage_body_signal),
            ("_classify_comment_claim", verifier._classify_comment_claim),
        )
        for name, payload in patterns.items():
            for func_name, func in funcs:
                with self.subTest(pattern=name, func=func_name):
                    start = time.monotonic()
                    func(payload)
                    elapsed = time.monotonic() - start
                    self.assertLess(
                        elapsed,
                        1.0,
                        f"{func_name} took {elapsed:.3f}s on 100 KB {name}",
                    )

    def test_markdown_emphasis_and_code_marks_ignored_without_altering_identifiers_or_comment_code(self):
        # Policy conflict matches with **, *, __, and backticks same as plain sentence
        for text in (
            "We do **not** accept AI-generated pull requests.",
            "We do *not* accept AI-generated pull requests.",
            "We do __not__ accept AI-generated pull requests.",
            "We do _not_ accept AI-generated pull requests.",
            "We do `not` accept AI-generated pull requests.",
            "We do not accept **AI-generated** pull requests.",
            "AI-generated PRs are **not** allowed.",
        ):
            with self.subTest(policy_conflict=text):
                stub = StubGitHub(contributing=text)
                res = Verifier(stub.make_client()).verify_issue("org/repo", 42)
                self.assertEqual(res.status, "blocked")
                self.assertEqual(res.reasons, ("policy_conflict",))

        # Comment claims with bold/italic match same as plain versions
        stub_strong = StubGitHub(
            issue=_issue_payload(comments=1),
            timeline_pages=[_comment_event(body="I'm **working** on this", days_ago=2)],
        )
        res_strong = Verifier(stub_strong.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res_strong.status, "blocked")
        self.assertEqual(res_strong.reasons, ("active_claim",))

        stub_weak = StubGitHub(
            issue=_issue_payload(comments=1),
            timeline_pages=[_comment_event(body="I'd like to *take* this one", days_ago=2)],
        )
        res_weak = Verifier(stub_weak.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res_weak.status, "uncertain")
        self.assertEqual(res_weak.reasons, ("possible_claim",))

        # Inline code in a comment keeps its existing behavior (ignored as code, not a claim)
        stub_code_comment = StubGitHub(
            issue=_issue_payload(comments=1),
            timeline_pages=[_comment_event(body="`I'm working on this`", days_ago=2)],
        )
        res_code_comment = Verifier(stub_code_comment.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res_code_comment.status, "eligible")
        self.assertEqual(res_code_comment.reasons, ())

        # Issue-body "not ready" notice with bold/italic/backtick marks -> needs_triage_or_design
        for body in (
            "This issue is **not** ready for contributions yet.",
            "This issue is *not* ready for contributions yet.",
            "This issue is `not` ready for contributions yet.",
        ):
            with self.subTest(triage_body=body):
                stub_triage = StubGitHub(issue=_issue_payload(body=body))
                res_triage = Verifier(stub_triage.make_client()).verify_issue("org/repo", 42)
                self.assertEqual(res_triage.status, "uncertain")
                self.assertEqual(res_triage.reasons, ("needs_triage_or_design",))

        # Claim-first note works with bold/italic marks
        stub_cf = StubGitHub(contributing="Please **comment** to *claim* before starting.")
        res_cf = Verifier(stub_cf.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res_cf.status, "eligible")
        self.assertIn(
            "This project asks you to claim the issue before starting.",
            res_cf.limitations,
        )

        # Preserves underscores inside identifiers, list bullets, and lone '*' in expressions
        self.assertEqual(
            verifier._strip_markdown_emphasis("Keep my_var_name and a * b intact."),
            "Keep my_var_name and a * b intact.",
        )
        self.assertEqual(
            verifier._strip_markdown_emphasis("* bullet item\n* **bold** item"),
            "* bullet item\n* bold item",
        )
        # List bullet "* **No** AI" in CONTRIBUTING still recognized as short list item
        stub_bullet = StubGitHub(contributing="* **No** AI\n* Be kind")
        res_bullet = Verifier(stub_bullet.make_client()).verify_issue("org/repo", 42)
        self.assertEqual(res_bullet.status, "uncertain")
        self.assertEqual(res_bullet.reasons, ("policy_restriction",))


if __name__ == "__main__":
    unittest.main()
