"""Regression tests for verifier.py and end-to-end finder.py dry-run flow.

All API payloads in this file are small synthetic fixtures modelled on past
screening outcomes; they are NOT captured live GitHub API responses. All
repository and user names are invented.
"""

from __future__ import annotations

import base64
import contextlib
from datetime import datetime, timedelta, timezone
import io
import os
import unittest
from unittest import mock

import finder
from verifier import ALL_CHECKS, GitHubClient, Verifier


NOW = datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc)


class _FakeResp:
    def __init__(self, status_code: int = 200, json_data=None, headers: dict | None = None):
        self.status_code = status_code
        self._json_data = json_data if json_data is not None else {}
        self.headers = headers or {}
        self.text = ""

    def json(self):
        return self._json_data


def _b64_file(text: str, html_url: str) -> dict:
    raw = text.encode("utf-8")
    return {
        "encoding": "base64",
        "size": len(raw),
        "content": base64.b64encode(raw).decode("ascii"),
        "html_url": html_url,
    }


def _make_issue_detail(
    repo: str,
    number: int,
    *,
    title: str = "Fix edge case in parser",
    body: str = "Steps to reproduce and expected behavior for a small isolated fix." + (" " * 200),
    labels: list[str] | None = None,
    comments: int = 0,
    state: str = "open",
    locked: bool = False,
    assignees: list | None = None,
) -> dict:
    return {
        "id": number * 100,
        "number": number,
        "state": state,
        "locked": locked,
        "assignees": assignees if assignees is not None else [],
        "assignee": (assignees[0] if assignees else None),
        "labels": [{"name": lbl} for lbl in (labels or ["good first issue"])],
        "title": title,
        "body": body,
        "comments": comments,
        "repository_url": f"https://api.github.com/repos/{repo}",
        "html_url": f"https://github.com/{repo}/issues/{number}",
        "created_at": "2026-12-01T00:00:00Z",
    }


def _make_pr(
    repo: str,
    pr_number: int,
    *,
    state: str,
    title: str,
    body: str,
) -> dict:
    return {
        "number": pr_number,
        "state": state,
        "draft": False,
        "title": title,
        "body": body,
        "pull_request": {"url": f"https://api.github.com/repos/{repo}/pulls/{pr_number}"},
        "repository": {"full_name": repo},
        "html_url": f"https://github.com/{repo}/pull/{pr_number}",
    }


def _make_comment(repo: str, number: int, login: str, body: str, days_ago: int) -> dict:
    created = (NOW - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "event": "commented",
        "user": {"login": login, "type": "User"},
        "body": body,
        "created_at": created,
        "html_url": f"https://github.com/{repo}/issues/{number}#issuecomment-{days_ago}",
    }


def _build_verifier(
    repo: str,
    number: int,
    *,
    issue: dict,
    timeline: list[dict] | None = None,
    pr_search_items: list[dict] | None = None,
    contributing: str = "Contributions are welcome.",
    readme: str = "Library documentation.",
) -> Verifier:
    routes = {
        f"https://api.github.com/repos/{repo}/issues/{number}": _FakeResp(json_data=issue),
        f"https://api.github.com/repos/{repo}/issues/{number}/timeline": _FakeResp(
            json_data=timeline or []
        ),
        "https://api.github.com/search/issues": _FakeResp(
            json_data={
                "total_count": len(pr_search_items or []),
                "incomplete_results": False,
                "items": pr_search_items or [],
            }
        ),
        f"https://api.github.com/repos/{repo}/community/profile": _FakeResp(
            json_data={
                "files": {
                    "contributing": {
                        "url": f"https://api.github.com/repos/{repo}/contents/CONTRIBUTING.md",
                        "html_url": f"https://github.com/{repo}/blob/main/CONTRIBUTING.md",
                    },
                    "readme": {
                        "url": f"https://api.github.com/repos/{repo}/contents/README.md",
                        "html_url": f"https://github.com/{repo}/blob/main/README.md",
                    },
                }
            }
        ),
        f"https://api.github.com/repos/{repo}/contents/CONTRIBUTING.md": _FakeResp(
            json_data=_b64_file(
                contributing, f"https://github.com/{repo}/blob/main/CONTRIBUTING.md"
            )
        ),
        f"https://api.github.com/repos/{repo}/contents/README.md": _FakeResp(
            json_data=_b64_file(readme, f"https://github.com/{repo}/blob/main/README.md")
        ),
    }
    clock = [0.0]

    def fake_sleep(s: float) -> None:
        clock[0] += s

    def fake_get(url, **kwargs):
        resp = routes.get(url)
        if resp is None:
            raise AssertionError(f"Unmocked URL: {url}")
        return resp

    client = GitHubClient(
        http_get=fake_get,
        sleep=fake_sleep,
        now=lambda: NOW,
        monotonic=lambda: clock[0],
    )
    return Verifier(client)


class TestHistoricalModelledRegressions(unittest.TestCase):
    def test_architecture_redesign_title_is_uncertain_needs_triage_or_design(self):
        repo, num = "acme/gridlib", 10581
        issue = _make_issue_detail(
            repo,
            num,
            title="Architecture redesign for lazy coordinate indexing",
        )
        res = _build_verifier(repo, num, issue=issue).verify_issue(repo, num)
        self.assertEqual(res.status, "uncertain")
        self.assertIn("needs_triage_or_design", res.reasons)
        self.assertEqual(res.checks_completed, ALL_CHECKS)

    def test_two_closed_unmerged_prs_is_uncertain_closed_pr(self):
        repo, num = "acme/starcalc", 20578
        issue = _make_issue_detail(repo, num, title="Improve table unit formatting")
        pr1 = _make_pr(repo, 20601, state="closed", title="Attempt 1", body=f"Fixes #{num}")
        pr2 = _make_pr(repo, 20602, state="closed", title="Attempt 2", body=f"Fixes #{num}")
        timeline = [
            {"event": "cross-referenced", "source": {"issue": pr1}},
            {"event": "cross-referenced", "source": {"issue": pr2}},
        ]
        res = _build_verifier(repo, num, issue=issue, timeline=timeline).verify_issue(repo, num)
        self.assertEqual(res.status, "uncertain")
        self.assertEqual(res.reasons, ("closed_pr",))
        self.assertEqual(res.checks_completed, ALL_CHECKS)

    def test_closed_prs_with_contributing_ai_ban_is_blocked_policy_conflict(self):
        repo, num = "acme/starcalc", 20578
        issue = _make_issue_detail(repo, num, title="Improve table unit formatting")
        pr1 = _make_pr(repo, 20601, state="closed", title="Attempt 1", body=f"Fixes #{num}")
        pr2 = _make_pr(repo, 20602, state="closed", title="Attempt 2", body=f"Fixes #{num}")
        timeline = [
            {"event": "cross-referenced", "source": {"issue": pr1}},
            {"event": "cross-referenced", "source": {"issue": pr2}},
        ]
        res = _build_verifier(
            repo,
            num,
            issue=issue,
            timeline=timeline,
            contributing="We do not accept AI-generated or AI-assisted contributions.",
        ).verify_issue(repo, num)
        self.assertEqual(res.status, "blocked")
        self.assertIn("policy_conflict", res.reasons)
        self.assertIn("closed_pr", res.reasons)

    def test_open_umbrella_issue_reference_is_uncertain_related_issue(self):
        repo, num = "acme/tablekit", 55284
        issue = _make_issue_detail(repo, num, title="Fix date parser edge case")
        umbrella_ref = {
            "number": 65740,
            "state": "open",
            "title": "Umbrella: date parsing overhaul",
            "repository": {"full_name": repo},
            "html_url": f"https://github.com/{repo}/issues/65740",
        }
        timeline = [{"event": "cross-referenced", "source": {"issue": umbrella_ref}}]
        res = _build_verifier(repo, num, issue=issue, timeline=timeline).verify_issue(repo, num)
        self.assertEqual(res.status, "uncertain")
        self.assertEqual(res.reasons, ("related_issue",))
        self.assertIn(f"https://github.com/{repo}/issues/65740", res.evidence_urls)

    def test_open_pr_with_closes_keyword_is_blocked_competing_pr(self):
        repo, num = "acme/tablekit", 55284
        issue = _make_issue_detail(repo, num, title="Fix date parser edge case")
        open_pr = _make_pr(
            repo, 66209, state="open", title="Fix date parser", body=f"Closes #{num}"
        )
        timeline = [{"event": "cross-referenced", "source": {"issue": open_pr}}]
        res = _build_verifier(repo, num, issue=issue, timeline=timeline).verify_issue(repo, num)
        self.assertEqual(res.status, "blocked")
        self.assertEqual(res.reasons, ("competing_pr",))
        self.assertIn(f"https://github.com/{repo}/pull/66209", res.evidence_urls)

    def test_needs_triage_and_reporter_offer_is_uncertain_with_both_reasons(self):
        repo, num = "acme/learnbox", 35707
        issue = _make_issue_detail(
            repo,
            num,
            title="Validate input shape in scaler",
            body="Reproducer attached. I am happy to submit a PR for this.",
            labels=["Needs Triage", "good first issue"],
        )
        res = _build_verifier(repo, num, issue=issue).verify_issue(repo, num)
        self.assertEqual(res.status, "uncertain")
        self.assertIn("needs_triage_or_design", res.reasons)
        self.assertIn("reporter_may_own", res.reasons)

    def test_needs_triage_reporter_offer_and_recent_claim_is_blocked_active_claim(self):
        repo, num = "acme/learnbox", 35707
        issue = _make_issue_detail(
            repo,
            num,
            title="Validate input shape in scaler",
            body="Reproducer attached. I am happy to submit a PR for this.",
            labels=["Needs Triage", "good first issue"],
            comments=1,
        )
        timeline = [_make_comment(repo, num, "dev_alex", "I'm working on this.", days_ago=3)]
        res = _build_verifier(repo, num, issue=issue, timeline=timeline).verify_issue(repo, num)
        self.assertEqual(res.status, "blocked")
        self.assertIn("active_claim", res.reasons)

    def test_clean_issue_is_eligible(self):
        repo, num = "acme/cleanpkg", 101
        issue = _make_issue_detail(repo, num, title="Handle empty CSV header")
        res = _build_verifier(repo, num, issue=issue).verify_issue(repo, num)
        self.assertEqual(res.status, "eligible")
        self.assertEqual(res.reasons, ())
        self.assertEqual(res.checks_completed, ALL_CHECKS)


class TestEndToEndDryRunRegression(unittest.TestCase):
    def test_mixed_12_issue_pool_dry_run_enforces_order_caps_and_no_post(self):
        # 12 issues across 4 repos with strictly descending scores:
        # acme/alpha: #101, #102, #103 eligible (max_per_repo=3); #104, #105 skipped
        # acme/beta:  #201 blocked (competing_pr); #202 uncertain (Needs Triage); #203 eligible (#4)
        # acme/gamma: #301 blocked (policy_conflict); #302 skipped (same policy-blocked repo)
        # acme/delta: #401 blocked (active_claim); #402 eligible (#5)
        neutral_300 = "x" * 300
        repro_300 = "## Steps to reproduce\nBug error crash.\n" + ("x" * 260)
        repo_stars = {
            "acme/alpha": 3000,
            "acme/beta": 1500,
            "acme/gamma": 800,
            "acme/delta": 300,
        }
        issue_specs = [
            # (repo, num, title, labels, search_comments, body, expected_score)
            ("acme/alpha", 101, "Alpha issue 101", ["good first issue", "bug"], 0, repro_300, 108),
            ("acme/alpha", 102, "Alpha issue 102", ["good first issue", "bug"], 0, neutral_300, 88),
            ("acme/alpha", 103, "Alpha issue 103", ["good first issue"], 0, neutral_300, 83),
            ("acme/alpha", 104, "Alpha issue 104", ["good first issue"], 1, neutral_300, 80),
            ("acme/alpha", 105, "Alpha issue 105", ["good first issue"], 3, neutral_300, 70),
            ("acme/beta", 201, "Beta issue 201", ["good first issue"], 3, neutral_300, 66),
            ("acme/beta", 202, "Beta issue 202", ["good first issue", "Needs Triage"], 6, neutral_300, 56),
            ("acme/beta", 203, "Beta issue 203", ["good first issue"], 16, neutral_300, 46),
            ("acme/gamma", 301, "Gamma issue 301", ["good first issue"], 16, neutral_300, 42),
            ("acme/gamma", 302, "Gamma issue 302", ["good first issue"], 3, "short", 32),
            ("acme/delta", 401, "Delta issue 401", ["good first issue"], 3, "short", 26),
            ("acme/delta", 402, "Delta issue 402", ["good first issue"], 6, "short", 16),
        ]

        search_items: list[dict] = []
        issue_details: dict[tuple[str, int], dict] = {}
        expected_scores: list[tuple[dict, str, int]] = []
        for repo, num, title, labels, search_comments, body, expected_score in issue_specs:
            search_item = _make_issue_detail(
                repo,
                num,
                title=title,
                labels=labels,
                comments=search_comments,
                body=body,
            )
            search_items.append(search_item)
            expected_scores.append((search_item, repo, expected_score))

            detail_item = dict(search_item)
            detail_item["comments"] = 1 if num == 401 else 0
            issue_details[(repo, num)] = detail_item

        beta_competing_pr = _make_pr(
            "acme/beta", 901, state="open", title="Fix beta 201", body="Closes #201"
        )
        timelines: dict[tuple[str, int], list[dict]] = {
            ("acme/beta", 201): [{"event": "cross-referenced", "source": {"issue": beta_competing_pr}}],
            ("acme/delta", 401): [
                _make_comment("acme/delta", 401, "dev_sam", "I'm working on this.", days_ago=2)
            ],
        }
        contributing_by_repo = {
            "acme/alpha": "Contributions are welcome.",
            "acme/beta": "Contributions are welcome.",
            "acme/gamma": "We do not accept AI-generated or AI-assisted pull requests.",
            "acme/delta": "Contributions are welcome.",
        }

        fetched_issue_details: list[tuple[str, int]] = []

        def fake_get(url, *, headers=None, params=None, timeout=None, allow_redirects=None):
            if url == "https://api.github.com/search/issues":
                q = (params or {}).get("q", "")
                if "is:pr" in q:
                    return _FakeResp(
                        json_data={"total_count": 0, "incomplete_results": False, "items": []}
                    )
                return _FakeResp(
                    json_data={"total_count": len(search_items), "incomplete_results": False, "items": search_items}
                )

            prefix = "https://api.github.com/repos/"
            if url.startswith(prefix):
                rest = url[len(prefix):]
                parts = rest.split("/")
                repo = f"{parts[0]}/{parts[1]}"
                if len(parts) == 2:
                    return _FakeResp(
                        json_data={
                            "stargazers_count": repo_stars[repo],
                            "archived": False,
                            "language": "Python",
                        }
                    )
                if len(parts) == 4 and parts[2] == "issues":
                    num = int(parts[3])
                    fetched_issue_details.append((repo, num))
                    return _FakeResp(json_data=issue_details[(repo, num)])
                if len(parts) == 5 and parts[2] == "issues" and parts[4] == "timeline":
                    num = int(parts[3])
                    return _FakeResp(json_data=timelines.get((repo, num), []))
                if len(parts) == 4 and parts[2] == "community" and parts[3] == "profile":
                    return _FakeResp(
                        json_data={
                            "files": {
                                "contributing": {
                                    "url": f"https://api.github.com/repos/{repo}/contents/CONTRIBUTING.md",
                                    "html_url": f"https://github.com/{repo}/blob/main/CONTRIBUTING.md",
                                },
                                "readme": {
                                    "url": f"https://api.github.com/repos/{repo}/contents/README.md",
                                    "html_url": f"https://github.com/{repo}/blob/main/README.md",
                                },
                            }
                        }
                    )
                if len(parts) == 4 and parts[2] == "contents" and parts[3] == "CONTRIBUTING.md":
                    return _FakeResp(
                        json_data=_b64_file(
                            contributing_by_repo[repo],
                            f"https://github.com/{repo}/blob/main/CONTRIBUTING.md",
                        )
                    )
                if len(parts) == 4 and parts[2] == "contents" and parts[3] == "README.md":
                    return _FakeResp(
                        json_data=_b64_file(
                            "Project documentation.",
                            f"https://github.com/{repo}/blob/main/README.md",
                        )
                    )

            raise AssertionError(f"Unmocked URL: {url}")

        clock = [0.0]

        def make_clocked_client(*args, **kwargs):
            kwargs.setdefault("now", lambda: NOW)
            kwargs.setdefault("monotonic", lambda: clock[0])
            return GitHubClient(*args, **kwargs)

        stdout = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"GITHUB_TOKEN": "tok-dry-run"}, clear=True),
            mock.patch.multiple(
                finder,
                LANGUAGES=["python"],
                SEARCH_LABELS=["good first issue"],
                LANGUAGE_WEIGHTS={},
                LANGUAGE_LEVELS={},
                KEYWORDS_POSITIVE=[],
                KEYWORDS_NEGATIVE=[],
                AVOID_DOCS_ONLY=False,
                VERIFICATION=dict(finder.DEFAULT_VERIFICATION),
            ),
            mock.patch("finder.GitHubClient", side_effect=make_clocked_client),
            mock.patch("finder.requests.get", side_effect=fake_get),
            mock.patch("finder.requests.post") as mock_post,
            mock.patch("finder.time.sleep", side_effect=lambda s: clock.__setitem__(0, clock[0] + s)),
            mock.patch("verifier.time.monotonic", side_effect=lambda: clock[0]),
            contextlib.redirect_stdout(stdout),
        ):
            for search_item, repo, expected_score in expected_scores:
                self.assertEqual(
                    finder.score_issue(
                        search_item,
                        {"stargazers_count": repo_stars[repo]},
                        "beginner",
                        "python",
                    ),
                    expected_score,
                )
            finder.main(["--dry-run"])

        # Nothing posted
        mock_post.assert_not_called()

        # Skipped issues (#104, #105 by max_per_repo=3; #302 by policy_conflict) were never verified
        self.assertNotIn(("acme/alpha", 104), fetched_issue_details)
        self.assertNotIn(("acme/alpha", 105), fetched_issue_details)
        self.assertNotIn(("acme/gamma", 302), fetched_issue_details)

        out = stdout.getvalue()
        # Exact stats line values
        self.assertIn(
            "Stats: found=12, checked=9, eligible=5, uncertain=1, blocked=3, "
            "skipped=3, incomplete=0, errors=0, scan_state=complete",
            out,
        )

        # Exact 5 recommended issues in score order (max 3 from acme/alpha)
        expected_titles = [
            "1. Alpha issue 101 (acme/alpha)",
            "2. Alpha issue 102 (acme/alpha)",
            "3. Alpha issue 103 (acme/alpha)",
            "4. Beta issue 203 (acme/beta)",
            "5. Delta issue 402 (acme/delta)",
        ]
        positions = [out.index(line) for line in expected_titles]
        self.assertEqual(positions, sorted(positions))

        # Excluded issues do not appear in the recommended output
        for excluded in (
            "Alpha issue 104",
            "Alpha issue 105",
            "Beta issue 201",
            "Beta issue 202",
            "Gamma issue 301",
            "Gamma issue 302",
            "Delta issue 401",
        ):
            self.assertNotIn(excluded, out)


if __name__ == "__main__":
    unittest.main()
