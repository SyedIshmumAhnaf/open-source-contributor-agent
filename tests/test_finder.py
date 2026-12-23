"""Unit tests for finder.py (stdlib unittest, deterministic, no network/sleep)."""

import contextlib
from datetime import datetime, timezone
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import requests

import finder
from verifier import GitHubClient, SearchPacer, VerificationResult, Verifier


REPO_ROOT = Path(__file__).resolve().parent.parent
NEUTRAL_BODY_300 = "x" * 300


def _make_issue(
    *,
    issue_id: int = 1,
    number: int | None = None,
    title: str = "Neutral title",
    body: str = NEUTRAL_BODY_300,
    comments: int = 0,
    assignee=None,
    labels: list[str] | None = None,
    repo_full: str = "org/repo",
    html_url: str | None = None,
    created_at: str = "2026-12-01T00:00:00Z",
) -> dict:
    num = issue_id if number is None else number
    return {
        "id": issue_id,
        "number": num,
        "title": title,
        "body": body,
        "comments": comments,
        "assignee": assignee,
        "labels": [{"name": name} for name in (labels or [])],
        "repository_url": f"https://api.github.com/repos/{repo_full}",
        "html_url": html_url or f"https://github.com/{repo_full}/issues/{num}",
        "created_at": created_at,
    }


def _make_repo(
    *,
    stars: int = 2000,
    archived: bool = False,
    language: str = "Python",
) -> dict:
    return {
        "stargazers_count": stars,
        "archived": archived,
        "language": language,
    }


def _make_response(
    *,
    status_code: int = 200,
    json_data: dict | None = None,
    headers: dict | None = None,
    http_error: str | None = None,
) -> mock.Mock:
    resp = mock.Mock()
    resp.status_code = status_code
    resp.headers = headers or {}
    resp.json.return_value = json_data if json_data is not None else {}
    if http_error is not None:
        resp.raise_for_status.side_effect = requests.HTTPError(http_error)
    else:
        resp.raise_for_status.return_value = None
    return resp


class TestImportAndEnv(unittest.TestCase):
    def test_import_succeeds_without_credentials(self):
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("GITHUB_TOKEN", "RESEND_API_KEY", "TO_EMAIL")
        }
        proc = subprocess.run(
            [sys.executable, "-c", "import finder"],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)

    def test_require_env_succeeds_when_all_present(self):
        with mock.patch.dict(
            os.environ,
            {
                "GITHUB_TOKEN": "tok-123",
                "RESEND_API_KEY": "key-456",
                "TO_EMAIL": "dev@example.com",
            },
            clear=True,
        ):
            self.assertIsNone(
                finder.require_env(["GITHUB_TOKEN", "RESEND_API_KEY", "TO_EMAIL"])
            )

    def test_require_env_fails_when_missing_or_empty_without_printing_values(self):
        secret_value = "super-secret-token-value"
        with mock.patch.dict(
            os.environ,
            {
                "GITHUB_TOKEN": secret_value,
                "RESEND_API_KEY": "",
                "TO_EMAIL": "   ",
            },
            clear=True,
        ):
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                with self.assertRaises(SystemExit) as ctx:
                    finder.require_env(["GITHUB_TOKEN", "RESEND_API_KEY", "TO_EMAIL"])
            self.assertNotEqual(ctx.exception.code, 0)
            err_text = stderr.getvalue()
            self.assertIn("RESEND_API_KEY", err_text)
            self.assertIn("TO_EMAIL", err_text)
            self.assertNotIn("GITHUB_TOKEN", err_text)
            self.assertNotIn(secret_value, err_text)

    def test_require_env_fails_when_all_unset(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                with self.assertRaises(SystemExit) as ctx:
                    finder.require_env(["GITHUB_TOKEN", "RESEND_API_KEY", "TO_EMAIL"])
            self.assertNotEqual(ctx.exception.code, 0)
            err_text = stderr.getvalue()
            for name in ("GITHUB_TOKEN", "RESEND_API_KEY", "TO_EMAIL"):
                self.assertIn(name, err_text)

    def test_github_headers_with_and_without_token(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            headers = finder.github_headers()
            self.assertNotIn("Authorization", headers)
            self.assertEqual(headers["Accept"], "application/vnd.github+json")
            self.assertEqual(headers["X-GitHub-Api-Version"], "2022-11-28")

        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": ""}, clear=True):
            self.assertNotIn("Authorization", finder.github_headers())

        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "ghp_testtoken"}, clear=True):
            headers = finder.github_headers()
            self.assertEqual(headers["Authorization"], "Bearer ghp_testtoken")

    def test_send_email_reads_credentials_from_env(self):
        mock_resp = _make_response(json_data={"id": "email_123"})
        with (
            mock.patch.dict(
                os.environ,
                {"RESEND_API_KEY": "re_test_key", "TO_EMAIL": "dev@example.com"},
                clear=True,
            ),
            mock.patch("finder.requests.post", return_value=mock_resp) as mock_post,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            finder.send_email("<p>hi</p>")

        mock_post.assert_called_once()
        _, kwargs = mock_post.call_args
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer re_test_key")
        self.assertEqual(kwargs["json"]["to"], ["dev@example.com"])
        self.assertEqual(kwargs["timeout"], (5, 20))

    def test_main_makes_no_network_request_when_env_missing(self):
        cases = [
            {"RESEND_API_KEY": "rk", "TO_EMAIL": "a@example.com"},
            {"GITHUB_TOKEN": "gt", "TO_EMAIL": "a@example.com"},
            {"GITHUB_TOKEN": "gt", "RESEND_API_KEY": "rk"},
            {"GITHUB_TOKEN": "gt", "RESEND_API_KEY": "", "TO_EMAIL": "a@example.com"},
        ]
        for env in cases:
            with self.subTest(env=sorted(env.keys())):
                with (
                    mock.patch.dict(os.environ, env, clear=True),
                    mock.patch("finder.time.sleep"),
                    mock.patch("finder.requests.get") as mock_get,
                    mock.patch("finder.requests.post") as mock_post,
                    contextlib.redirect_stderr(io.StringIO()),
                ):
                    with self.assertRaises(SystemExit) as ctx:
                        finder.main([])
                    self.assertNotEqual(ctx.exception.code, 0)
                    mock_get.assert_not_called()
                    mock_post.assert_not_called()


class TestLoadSkills(unittest.TestCase):
    def _write_temp_yaml(self, content: str) -> str:
        tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False)
        try:
            tmp.write(content)
            return tmp.name
        finally:
            tmp.close()

    def _assert_fallback(self, result: dict):
        self.assertEqual(
            result,
            {
                "languages": finder.DEFAULT_LANGUAGES,
                "language_weights": {},
                "language_levels": {},
                "keywords_positive": [],
                "keywords_negative": [],
                "avoid_docs_only": False,
                "verification": finder.DEFAULT_VERIFICATION,
            },
        )
        self.assertTrue(result["verification"]["enabled"])

    def test_valid_file(self):
        path = self._write_temp_yaml(
            """
languages:
  python:
    level: advanced
    search: true
    weight: 1.4
  java:
    weight: 0.8
  rust:
    level: beginner
    search: false
keywords:
  positive:
    - cli
    - command line
  negative:
    - crypto
preferences:
  avoid_docs_only: true
"""
        )
        self.addCleanup(os.unlink, path)
        result = finder.load_skills(path)
        self.assertEqual(result["languages"], ["python", "java"])
        self.assertEqual(result["language_weights"], {"python": 1.4, "java": 0.8})
        self.assertEqual(
            result["language_levels"],
            {"python": "advanced", "java": "intermediate", "rust": "beginner"},
        )
        self.assertEqual(result["keywords_positive"], ["cli", "command line"])
        self.assertEqual(result["keywords_negative"], ["crypto"])
        self.assertTrue(result["avoid_docs_only"])

    def test_missing_file_falls_back(self):
        with contextlib.redirect_stdout(io.StringIO()):
            result = finder.load_skills("/nonexistent/path/to/skills.yaml")
        self._assert_fallback(result)

    def test_malformed_yaml_falls_back(self):
        path = self._write_temp_yaml("languages:\n  python: [unclosed\n")
        self.addCleanup(os.unlink, path)
        with contextlib.redirect_stdout(io.StringIO()):
            result = finder.load_skills(path)
        self._assert_fallback(result)

    def test_wrong_types_fall_back(self):
        invalid_docs = {
            "root_list": "- python\n- java\n",
            "languages_list": "languages:\n  - python\n",
            "language_entry_scalar": "languages:\n  python: true\n",
            "search_not_bool": "languages:\n  python:\n    search: 'yes'\n",
            "weight_string": "languages:\n  python:\n    weight: 'high'\n",
            "weight_bool": "languages:\n  python:\n    weight: true\n",
            "level_invalid": "languages:\n  python:\n    level: expert\n",
            "keywords_not_mapping": "languages:\n  python: {}\nkeywords:\n  - cli\n",
            "keywords_positive_not_str_list": (
                "languages:\n  python: {}\nkeywords:\n  positive:\n    - 123\n"
            ),
            "keywords_negative_not_list": (
                "languages:\n  python: {}\nkeywords:\n  negative: crypto\n"
            ),
            "preferences_not_mapping": (
                "languages:\n  python: {}\npreferences:\n  - avoid_docs_only\n"
            ),
            "avoid_docs_only_not_bool": (
                "languages:\n  python: {}\npreferences:\n  avoid_docs_only: 'true'\n"
            ),
        }
        for name, content in invalid_docs.items():
            with self.subTest(case=name):
                path = self._write_temp_yaml(content)
                self.addCleanup(os.unlink, path)
                with contextlib.redirect_stdout(io.StringIO()):
                    result = finder.load_skills(path)
                self._assert_fallback(result)

    def test_all_languages_disabled_falls_back(self):
        for name, content in (
            (
                "all_false",
                "languages:\n  python:\n    search: false\n  java:\n    search: false\n",
            ),
            ("empty_languages", "languages: {}\n"),
        ):
            with self.subTest(case=name):
                path = self._write_temp_yaml(content)
                self.addCleanup(os.unlink, path)
                with contextlib.redirect_stdout(io.StringIO()):
                    result = finder.load_skills(path)
                self._assert_fallback(result)


class TestContainsKeyword(unittest.TestCase):
    def test_word_boundaries_prevent_substring_false_positives(self):
        self.assertFalse(finder.contains_keyword("update http client behavior", "cli"))
        self.assertFalse(finder.contains_keyword("clickable button", "cli"))
        self.assertTrue(finder.contains_keyword("add cli flag for output", "cli"))
        self.assertTrue(finder.contains_keyword("cli", "cli"))
        self.assertFalse(finder.contains_keyword("capitalization rules", "api"))
        self.assertTrue(finder.contains_keyword("public api endpoint", "api"))

    def test_phrases_match_on_boundaries(self):
        self.assertTrue(
            finder.contains_keyword("improve command line parsing", "command line")
        )
        self.assertFalse(
            finder.contains_keyword("command linear algebra", "command line")
        )
        self.assertTrue(
            finder.contains_keyword("please add steps to reproduce here", "steps to reproduce")
        )


class TestScoreIssue(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.multiple(
            finder,
            LANGUAGE_WEIGHTS={},
            LANGUAGE_LEVELS={},
            KEYWORDS_POSITIVE=[],
            KEYWORDS_NEGATIVE=[],
            AVOID_DOCS_ONLY=False,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_anchor_beginner_and_general_tiers(self):
        issue = _make_issue(title="Neutral title", body=NEUTRAL_BODY_300, comments=0)
        repo = _make_repo(stars=2000)

        self.assertEqual(finder.score_issue(issue, repo, "beginner", "python"), 83)
        self.assertEqual(finder.score_issue(issue, repo, "general", "python"), 58)

    def test_comment_tiers(self):
        repo = _make_repo(stars=2000)
        expected = [
            (0, 83),
            (1, 80),
            (2, 80),
            (3, 70),
            (5, 70),
            (6, 60),
            (15, 60),
            (16, 50),
        ]
        for comments, expected_score in expected:
            with self.subTest(comments=comments):
                issue = _make_issue(comments=comments)
                self.assertEqual(
                    finder.score_issue(issue, repo, "beginner", "python"),
                    expected_score,
                )

    def test_body_length_tiers(self):
        repo = _make_repo(stars=2000)
        expected = [
            (0, 53),
            (199, 53),
            (200, 83),
            (1500, 83),
            (1501, 71),
        ]
        for length, expected_score in expected:
            with self.subTest(length=length):
                issue = _make_issue(body="x" * length)
                self.assertEqual(
                    finder.score_issue(issue, repo, "beginner", "python"),
                    expected_score,
                )

    def test_star_tiers(self):
        issue = _make_issue()
        expected = [
            (2000, 83),
            (1999, 79),
            (1000, 79),
            (999, 75),
            (500, 75),
            (499, 69),
            (200, 69),
            (199, 53),
        ]
        for stars, expected_score in expected:
            with self.subTest(stars=stars):
                repo = _make_repo(stars=stars)
                self.assertEqual(
                    finder.score_issue(issue, repo, "beginner", "python"),
                    expected_score,
                )

    def test_language_weight_and_level(self):
        issue = _make_issue()
        repo = _make_repo(stars=2000)

        with mock.patch.multiple(
            finder,
            LANGUAGE_WEIGHTS={"python": 1.2, "java": 0.7},
            LANGUAGE_LEVELS={"python": "advanced", "java": "beginner"},
        ):
            # python: +2 weight, +4 level (vs +2 intermediate) => 83 + 2 + 2 = 87
            self.assertEqual(finder.score_issue(issue, repo, "beginner", "python"), 87)
            # java: -3 weight, +0 level (vs +2 intermediate) => 83 - 3 - 2 = 78
            self.assertEqual(finder.score_issue(issue, repo, "beginner", "java"), 78)
            # unconfigured language: neutral 1.0 weight, intermediate (+2) => 83
            self.assertEqual(finder.score_issue(issue, repo, "beginner", "ruby"), 83)

    def test_positive_and_negative_keywords(self):
        repo = _make_repo(stars=2000)
        with mock.patch.multiple(
            finder,
            KEYWORDS_POSITIVE=["cli", "command line"],
            KEYWORDS_NEGATIVE=["blockchain", "ios"],
        ):
            pos_issue = _make_issue(title="Add cli flag")
            self.assertEqual(finder.score_issue(pos_issue, repo, "beginner", "python"), 91)

            # Multiple positive matches still add +8 once
            multi_pos = _make_issue(title="Add cli command line option")
            self.assertEqual(finder.score_issue(multi_pos, repo, "beginner", "python"), 91)

            # Substring non-match ("client" != "cli", "scenarios" != "ios")
            non_match = _make_issue(title="Client scenarios handling")
            self.assertEqual(finder.score_issue(non_match, repo, "beginner", "python"), 83)

            neg_issue = _make_issue(title="Support blockchain wallet")
            self.assertEqual(finder.score_issue(neg_issue, repo, "beginner", "python"), 71)

            both_issue = _make_issue(title="CLI tool for ios")
            self.assertEqual(finder.score_issue(both_issue, repo, "beginner", "python"), 79)

    def test_docs_only_penalty_and_exemptions(self):
        repo = _make_repo(stars=2000)
        doc_title_issue = _make_issue(title="Small typo in readme")
        doc_label_issue = _make_issue(title="Clarify section", labels=["documentation"])

        # Disabled -> no penalty
        self.assertEqual(
            finder.score_issue(doc_title_issue, repo, "beginner", "python"), 83
        )

        with mock.patch.object(finder, "AVOID_DOCS_ONLY", True):
            # Penalized via title keyword and via label
            self.assertEqual(
                finder.score_issue(doc_title_issue, repo, "beginner", "python"), 63
            )
            self.assertEqual(
                finder.score_issue(doc_label_issue, repo, "beginner", "python"), 63
            )

            # Exempted by technical signal keyword in title or body
            tech_in_title = _make_issue(title="Update docs for cli workflow")
            self.assertEqual(
                finder.score_issue(tech_in_title, repo, "beginner", "python"), 83
            )
            tech_in_body = _make_issue(
                title="Update readme",
                body=("x" * 290) + " migration",
            )
            self.assertEqual(
                finder.score_issue(tech_in_body, repo, "beginner", "python"), 83
            )

            # Exempted by bug/enhancement label (+5 type label bonus, no -20 penalty)
            code_label_issue = _make_issue(
                title="Update docs",
                labels=["documentation", "enhancement"],
            )
            self.assertEqual(
                finder.score_issue(code_label_issue, repo, "beginner", "python"), 88
            )

    def test_assignee_type_labels_and_body_quality(self):
        repo = _make_repo(stars=2000)

        assigned = _make_issue(assignee={"login": "someone"})
        self.assertEqual(finder.score_issue(assigned, repo, "beginner", "python"), 75)

        bug_labeled = _make_issue(labels=["bug"])
        self.assertEqual(finder.score_issue(bug_labeled, repo, "beginner", "python"), 88)

        rich_body = (
            "## Steps to reproduce\n"
            "This bug causes an error and crash.\n"
            + ("x" * 240)
        )
        rich_issue = _make_issue(body=rich_body)
        # +10 repro + 5 fix keywords + 5 markdown structure = +20
        self.assertEqual(finder.score_issue(rich_issue, repo, "beginner", "python"), 103)


class TestCollectIssues(unittest.TestCase):
    def setUp(self):
        patchers = [
            mock.patch.multiple(
                finder,
                LANGUAGES=["python"],
                SEARCH_LABELS=["good first issue", "help wanted"],
                LANGUAGE_WEIGHTS={},
                LANGUAGE_LEVELS={},
                KEYWORDS_POSITIVE=[],
                KEYWORDS_NEGATIVE=[],
                AVOID_DOCS_ONLY=False,
            ),
            mock.patch("finder.time.sleep"),
        ]
        for p in patchers:
            p.start()
            self.addCleanup(p.stop)

    def test_filters_duplicates_assigned_archived_and_low_stars_and_caches_repos(self):
        # Issue 1 appears in both queries (duplicate)
        iss_dup_1 = _make_issue(
            issue_id=1, title="Good issue 1", repo_full="org/shared", labels=["good first issue"]
        )
        iss_dup_1_again = _make_issue(
            issue_id=1, title="Good issue 1", repo_full="org/shared", labels=["help wanted"]
        )
        # Same repo as issue 1 -> should reuse repo cache
        iss_same_repo = _make_issue(
            issue_id=2, title="Good issue 2", repo_full="org/shared", comments=5, labels=["good first issue"]
        )
        iss_assigned = _make_issue(
            issue_id=3, title="Assigned", repo_full="org/shared", assignee={"login": "alice"}
        )
        iss_archived = _make_issue(
            issue_id=4, title="Archived", repo_full="org/old"
        )
        iss_low_stars = _make_issue(
            issue_id=5, title="Low stars", repo_full="org/small"
        )
        iss_borderline_stars = _make_issue(
            issue_id=6, title="Borderline 200 stars", repo_full="org/exact200", labels=["help wanted"]
        )

        repo_calls: dict[str, int] = {}

        def fake_get(url, headers=None, params=None, **kwargs):
            if url == "https://api.github.com/search/issues":
                q = params["q"]
                self.assertIn("no:assignee", q)
                if 'label:"good first issue"' in q:
                    return _make_response(
                        json_data={"items": [iss_dup_1, iss_assigned, iss_archived, iss_low_stars]}
                    )
                if 'label:"help wanted"' in q:
                    return _make_response(
                        json_data={"items": [iss_dup_1_again, iss_same_repo, iss_borderline_stars]}
                    )
                raise AssertionError(f"Unexpected query: {q}")

            prefix = "https://api.github.com/repos/"
            if url.startswith(prefix):
                full_name = url[len(prefix):]
                repo_calls[full_name] = repo_calls.get(full_name, 0) + 1
                repos = {
                    "org/shared": _make_repo(stars=2500, archived=False, language="Python"),
                    "org/old": _make_repo(stars=5000, archived=True, language="Python"),
                    "org/small": _make_repo(stars=199, archived=False, language="Python"),
                    "org/exact200": _make_repo(stars=200, archived=False, language="Python"),
                }
                return _make_response(json_data=repos[full_name])

            raise AssertionError(f"Unexpected URL: {url}")

        with (
            mock.patch("finder.requests.get", side_effect=fake_get),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            discovery = finder.collect_issues()

        results = discovery.candidates
        self.assertEqual(discovery.scan_state, "complete")
        self.assertEqual(discovery.searches_planned, 2)
        self.assertEqual(discovery.searches_failed, 0)
        self.assertEqual(discovery.repos_failed, 0)
        self.assertEqual([r["title"] for r in results], [
            "Good issue 1",
            "Good issue 2",
            "Borderline 200 stars",
        ])
        self.assertEqual([r["number"] for r in results], [1, 2, 6])
        self.assertEqual([r["score"] for r in results], [83, 70, 44])
        # Each repo fetched at most once (org/shared used by issues 1 & 2)
        self.assertEqual(repo_calls["org/shared"], 1)
        self.assertEqual(repo_calls["org/old"], 1)
        self.assertEqual(repo_calls["org/small"], 1)
        self.assertEqual(repo_calls["org/exact200"], 1)

    def test_sorts_by_score_returns_all_candidates_with_stable_ties(self):
        # 10 valid issues (including tied scores); all 10 are returned sorted with stable ties.
        specs = [
            ("Issue 0", "help wanted", 16, 200, NEUTRAL_BODY_300),
            ("Issue 1", "help wanted", 10, 200, NEUTRAL_BODY_300),
            ("Issue 2", "help wanted", 4, 500, NEUTRAL_BODY_300),
            ("Issue 3", "help wanted", 2, 1000, NEUTRAL_BODY_300),
            ("Issue 4", "good first issue", 16, 2000, NEUTRAL_BODY_300),
            ("Issue 5", "good first issue", 10, 2000, NEUTRAL_BODY_300),
            ("Issue 6", "good first issue", 4, 2000, NEUTRAL_BODY_300),
            ("Issue 7", "good first issue", 0, 2000, NEUTRAL_BODY_300),  # tie: 83 (first)
            ("Issue 8", "good first issue", 0, 2000, NEUTRAL_BODY_300),  # tie: 83 (second)
            ("Issue 9", "good first issue", 0, 2000, "Steps to reproduce:\n" + ("x" * 280)),  # 93
        ]
        items = []
        repos = {}
        for idx, (title, label, comments, stars, body) in enumerate(specs):
            repo_full = f"org/repo{idx}"
            items.append(
                _make_issue(
                    issue_id=100 + idx,
                    title=title,
                    comments=comments,
                    labels=[label],
                    body=body,
                    repo_full=repo_full,
                )
            )
            repos[repo_full] = _make_repo(stars=stars)

        def fake_get(url, headers=None, params=None, **kwargs):
            if url == "https://api.github.com/search/issues":
                return _make_response(json_data={"items": items})
            full_name = url.split("repos/")[-1]
            return _make_response(json_data=repos[full_name])

        with (
            mock.patch.object(finder, "SEARCH_LABELS", ["good first issue"]),
            mock.patch("finder.requests.get", side_effect=fake_get),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            discovery = finder.collect_issues()

        results = discovery.candidates
        self.assertEqual(len(results), 10)
        scores = [r["score"] for r in results]
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertEqual(results[0]["title"], "Issue 9")
        # Stable tie order: Issue 7 stays ahead of Issue 8
        self.assertEqual(results[1]["title"], "Issue 7")
        self.assertEqual(results[2]["title"], "Issue 8")

    def test_continues_when_one_search_fails_and_marks_partial(self):
        surviving_issue = _make_issue(
            issue_id=42,
            title="Surviving issue",
            repo_full="org/alive",
            labels=["help wanted"],
        )

        def fake_get(url, headers=None, params=None, **kwargs):
            if url == "https://api.github.com/search/issues":
                q = params["q"]
                if 'label:"good first issue"' in q:
                    return _make_response(status_code=500)
                if 'label:"help wanted"' in q:
                    return _make_response(json_data={"items": [surviving_issue]})
            if url == "https://api.github.com/repos/org/alive":
                return _make_response(json_data=_make_repo(stars=2000))
            raise AssertionError(f"Unexpected URL: {url}")

        with (
            mock.patch("finder.requests.get", side_effect=fake_get),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            discovery = finder.collect_issues()

        self.assertEqual(discovery.scan_state, "partial")
        self.assertEqual(discovery.searches_failed, 1)
        self.assertEqual(len(discovery.candidates), 1)
        self.assertEqual(discovery.candidates[0]["title"], "Surviving issue")

    def test_fixed_query_order_pause_no_assignee_timeout_and_failure_states(self):
        seen_queries: list[str] = []
        seen_per_pages: list[int] = []
        clock = [0.0]
        sleeps: list[float] = []

        def fake_sleep(s: float) -> None:
            sleeps.append(s)
            clock[0] += s

        def ok_get(url, headers=None, params=None, **kwargs):
            if url == "https://api.github.com/search/issues":
                seen_queries.append(params["q"])
                seen_per_pages.append(params["per_page"])
                return _make_response(json_data={"items": []})
            raise AssertionError(f"Unexpected URL: {url}")

        pacer = SearchPacer(monotonic=lambda: clock[0])
        with (
            mock.patch.object(finder, "LANGUAGES", ["python", "java"]),
            mock.patch.object(finder, "SEARCH_LABELS", ["good first issue", "help wanted"]),
            mock.patch("finder.time.sleep", side_effect=fake_sleep),
            mock.patch("finder.requests.get", side_effect=ok_get),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            discovery = finder.collect_issues(search_pacer=pacer)

        self.assertEqual(discovery.scan_state, "complete")
        self.assertEqual(len(seen_queries), 4)
        self.assertEqual(seen_per_pages, [100, 100, 100, 100])
        # Config order preserved and no:assignee included
        self.assertIn('label:"good first issue" language:python', seen_queries[0])
        self.assertIn('label:"help wanted" language:python', seen_queries[1])
        self.assertIn('label:"good first issue" language:java', seen_queries[2])
        self.assertIn('label:"help wanted" language:java', seen_queries[3])
        for q in seen_queries:
            self.assertIn("no:assignee", q)
        # Fixed 2.5s spacing between the 4 search queries (3 pauses)
        self.assertEqual(sleeps, [2.5, 2.5, 2.5])

        # Timeout on all searches does not crash and produces scan_state == "failed"
        def timeout_get(url, **kwargs):
            raise requests.exceptions.ReadTimeout("timed out")

        with (
            mock.patch("finder.requests.get", side_effect=timeout_get),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            failed_discovery = finder.collect_issues()
        self.assertEqual(failed_discovery.scan_state, "failed")
        self.assertEqual(failed_discovery.searches_failed, 2)
        self.assertEqual(failed_discovery.candidates, [])

        # Single repo failure produces partial and retains other issues
        iss_a = _make_issue(issue_id=10, title="Bad repo", repo_full="org/broken")
        iss_b = _make_issue(issue_id=11, title="Good repo", repo_full="org/ok")

        def repo_fail_get(url, headers=None, params=None, **kwargs):
            if url == "https://api.github.com/search/issues":
                return _make_response(json_data={"items": [iss_a, iss_b]})
            if url == "https://api.github.com/repos/org/broken":
                return _make_response(status_code=500)
            if url == "https://api.github.com/repos/org/ok":
                return _make_response(json_data=_make_repo(stars=1500))
            raise AssertionError(f"Unexpected URL: {url}")

        with (
            mock.patch.object(finder, "SEARCH_LABELS", ["good first issue"]),
            mock.patch("finder.requests.get", side_effect=repo_fail_get),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            partial_repo = finder.collect_issues()
        self.assertEqual(partial_repo.scan_state, "partial")
        self.assertEqual(partial_repo.repos_failed, 1)
        self.assertEqual([c["title"] for c in partial_repo.candidates], ["Good repo"])

        # Stopped discovery client stops early and keeps issues already found
        iss_first = _make_issue(issue_id=20, title="Kept issue", repo_full="org/kept")

        def rate_limit_second(url, headers=None, params=None, **kwargs):
            if url == "https://api.github.com/search/issues":
                if 'label:"good first issue"' in params["q"]:
                    return _make_response(json_data={"items": [iss_first]})
                return _make_response(status_code=429, headers={"Retry-After": "999"})
            if url == "https://api.github.com/repos/org/kept":
                return _make_response(json_data=_make_repo(stars=2000))
            raise AssertionError(f"Unexpected URL: {url}")

        with (
            mock.patch("finder.requests.get", side_effect=rate_limit_second),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            stopped_disc = finder.collect_issues()
        self.assertEqual(stopped_disc.scan_state, "partial")
        self.assertTrue(stopped_disc.stopped_early)
        self.assertEqual([c["title"] for c in stopped_disc.candidates], ["Kept issue"])

    def test_discovery_incomplete_results_and_stop_during_repo_lookups_mark_partial(self):
        # Search returning incomplete_results: true keeps its items and marks scan partial
        iss_inc = _make_issue(issue_id=30, title="Kept despite incomplete", repo_full="org/inc")

        def incomplete_search_get(url, headers=None, params=None, **kwargs):
            if url == "https://api.github.com/search/issues":
                return _make_response(
                    json_data={"incomplete_results": True, "items": [iss_inc]}
                )
            if url == "https://api.github.com/repos/org/inc":
                return _make_response(json_data=_make_repo(stars=1500))
            raise AssertionError(f"Unexpected URL: {url}")

        with (
            mock.patch.object(finder, "SEARCH_LABELS", ["good first issue"]),
            mock.patch("finder.requests.get", side_effect=incomplete_search_get),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            inc_disc = finder.collect_issues()
        self.assertEqual(inc_disc.scan_state, "partial")
        self.assertEqual(inc_disc.searches_incomplete, 1)
        self.assertEqual([c["title"] for c in inc_disc.candidates], ["Kept despite incomplete"])

        # Discovery client stopping during repo lookups keeps prior issues, stops early, and marks partial
        iss_ok = _make_issue(issue_id=31, title="Fetched first", repo_full="org/okrepo")
        iss_stop = _make_issue(issue_id=32, title="Stops on repo", repo_full="org/ratelimit")
        search_calls = 0

        def stop_during_repo_get(url, headers=None, params=None, **kwargs):
            nonlocal search_calls
            if url == "https://api.github.com/search/issues":
                search_calls += 1
                return _make_response(json_data={"items": [iss_ok, iss_stop]})
            if url == "https://api.github.com/repos/org/okrepo":
                return _make_response(json_data=_make_repo(stars=2000))
            if url == "https://api.github.com/repos/org/ratelimit":
                return _make_response(status_code=429, headers={"Retry-After": "999"})
            raise AssertionError(f"Unexpected URL: {url}")

        with (
            mock.patch("finder.requests.get", side_effect=stop_during_repo_get),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            repo_stop_disc = finder.collect_issues()
        self.assertEqual(repo_stop_disc.scan_state, "partial")
        self.assertTrue(repo_stop_disc.stopped_early)
        self.assertEqual(repo_stop_disc.repos_failed, 1)
        self.assertEqual(search_calls, 1)
        self.assertEqual([c["title"] for c in repo_stop_disc.candidates], ["Fetched first"])

    def test_malformed_search_item_is_skipped_and_marks_partial(self):
        good_issue = _make_issue(issue_id=50, title="Valid issue", repo_full="org/valid")
        malformed_missing_number = {"id": 51, "title": "No number", "repository_url": "https://api.github.com/repos/org/valid"}
        malformed_not_dict = "unexpected string item"

        def fake_get(url, headers=None, params=None, **kwargs):
            if url == "https://api.github.com/search/issues":
                return _make_response(
                    json_data={"items": [malformed_missing_number, malformed_not_dict, good_issue]}
                )
            if url == "https://api.github.com/repos/org/valid":
                return _make_response(json_data=_make_repo(stars=2000))
            raise AssertionError(f"Unexpected URL: {url}")

        with (
            mock.patch.object(finder, "SEARCH_LABELS", ["good first issue"]),
            mock.patch("finder.requests.get", side_effect=fake_get),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            disc = finder.collect_issues()

        self.assertEqual(disc.scan_state, "partial")
        self.assertEqual(disc.items_failed, 2)
        self.assertEqual([c["title"] for c in disc.candidates], ["Valid issue"])


class TestVerificationConfig(unittest.TestCase):
    def _write_temp_yaml(self, content: str) -> str:
        tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False)
        try:
            tmp.write(content)
            return tmp.name
        finally:
            tmp.close()

    def test_valid_explicit_verification_config_and_disable(self):
        path = self._write_temp_yaml(
            """
languages:
  python:
    search: true
verification:
  enabled: false
  max_candidates: 40
  max_requests: 300
  shortlist_size: 3
  max_per_repo: 2
  include_uncertain: true
"""
        )
        self.addCleanup(os.unlink, path)
        cfg = finder.load_skills(path)
        self.assertEqual(
            cfg["verification"],
            {
                "enabled": False,
                "max_candidates": 40,
                "max_requests": 300,
                "shortlist_size": 3,
                "max_per_repo": 2,
                "include_uncertain": True,
            },
        )

    def test_invalid_verification_keys_warn_and_fallback_per_key_only(self):
        path = self._write_temp_yaml(
            """
languages:
  python:
    search: true
    weight: 1.3
verification:
  enabled: "false"
  max_candidates: 41
  max_requests: true
  shortlist_size: 0
  max_per_repo: 6
  include_uncertain: "yes"
"""
        )
        self.addCleanup(os.unlink, path)
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            cfg = finder.load_skills(path)
        # Rest of config preserved; every invalid verification key uses its default (enabled stays True!)
        self.assertEqual(cfg["languages"], ["python"])
        self.assertEqual(cfg["language_weights"], {"python": 1.3})
        self.assertEqual(cfg["verification"], finder.DEFAULT_VERIFICATION)
        self.assertTrue(cfg["verification"]["enabled"])
        self.assertIn("verification.enabled", stdout.getvalue())
        self.assertIn("verification.max_per_repo", stdout.getvalue())

        # Partial invalid keeps valid siblings
        path2 = self._write_temp_yaml(
            """
languages:
  python:
    search: true
verification:
  max_candidates: 25
  max_requests: 301
  shortlist_size: 6
  max_per_repo: true
"""
        )
        self.addCleanup(os.unlink, path2)
        with contextlib.redirect_stdout(io.StringIO()):
            cfg2 = finder.load_skills(path2)
        self.assertEqual(cfg2["verification"]["max_candidates"], 25)
        self.assertEqual(cfg2["verification"]["max_requests"], 300)
        self.assertEqual(cfg2["verification"]["shortlist_size"], 5)
        self.assertEqual(cfg2["verification"]["max_per_repo"], 3)
        self.assertTrue(cfg2["verification"]["enabled"])

        # Non-mapping verification block warns and uses defaults without discarding languages
        path3 = self._write_temp_yaml(
            """
languages:
  java:
    search: true
verification:
  - enabled
"""
        )
        self.addCleanup(os.unlink, path3)
        with contextlib.redirect_stdout(io.StringIO()):
            cfg3 = finder.load_skills(path3)
        self.assertEqual(cfg3["languages"], ["java"])
        self.assertEqual(cfg3["verification"], finder.DEFAULT_VERIFICATION)

    def test_no_fallback_path_disables_verification(self):
        # Even when skills.yaml has enabled: false, a fallback due to invalid languages keeps verification ON
        path = self._write_temp_yaml(
            """
languages:
  python:
    search: false
verification:
  enabled: false
"""
        )
        self.addCleanup(os.unlink, path)
        with contextlib.redirect_stdout(io.StringIO()):
            cfg = finder.load_skills(path)
        self.assertTrue(cfg["verification"]["enabled"])


def _candidate(idx: int, *, repo: str = "org/repo", url: str | None = None, title: str | None = None) -> dict:
    return {
        "score": 100 - idx,
        "label_tier": "beginner",
        "number": idx,
        "title": title or f"Issue {idx}",
        "url": url or f"https://github.com/{repo}/issues/{idx}",
        "repo": repo,
        "stars": 2000,
        "language": "Python",
        "comments": 0,
        "labels": ["good first issue"],
        "body_preview": "Preview text",
        "created_at": "2026-12-01T00:00:00Z",
    }


def _ver_result(
    status: str,
    *,
    reasons: tuple[str, ...] = (),
    evidence_urls: tuple[str, ...] = (),
    limitations: tuple[str, ...] = ("Only CONTRIBUTING and README were inspected.",),
) -> VerificationResult:
    return VerificationResult(
        status=status,
        reasons=reasons,
        evidence_urls=evidence_urls,
        checks_completed=("issue", "timeline", "pr_search", "policy"),
        limitations=limitations,
        checked_at=datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc),
    )


class _FakeVerifier:
    def __init__(self, statuses: dict[int, VerificationResult], *, max_requests: int = 150, cost_per_call: int = 5):
        self.statuses = statuses
        self.client = GitHubClient(max_requests=max_requests, http_get=lambda *a, **kw: None, sleep=lambda s: None)
        self.cost_per_call = cost_per_call
        self.calls: list[tuple[str, int]] = []

    def verify_issue(self, repo: str, number: int) -> VerificationResult:
        self.calls.append((repo, number))
        self.client.requests_made = min(
            self.client.max_requests, self.client.requests_made + self.cost_per_call
        )
        return self.statuses[number]


class TestSelectionOutputAndDryRun(unittest.TestCase):
    def test_select_stops_at_5_eligible_and_never_pads(self):
        cands = [_candidate(i, repo=f"org/repo{i}") for i in range(1, 11)]
        statuses = {i: _ver_result("eligible") for i in range(1, 11)}
        fv = _FakeVerifier(statuses)
        sel = finder.select_issues(cands, fv, dict(finder.DEFAULT_VERIFICATION))
        self.assertEqual(sel.eligible_count, 5)
        self.assertEqual(sel.checked, 5)
        self.assertEqual([e["number"] for e in sel.eligible], [1, 2, 3, 4, 5])
        self.assertFalse(sel.stopped_early)

        # Never pads with uncertain issues
        statuses_no_pad = {
            1: _ver_result("eligible"),
            2: _ver_result("uncertain", reasons=("possible_claim",)),
            3: _ver_result("blocked", reasons=("closed",)),
            4: _ver_result("uncertain", reasons=("related_issue",)),
        }
        fv2 = _FakeVerifier(statuses_no_pad)
        sel2 = finder.select_issues(cands[:4], fv2, dict(finder.DEFAULT_VERIFICATION))
        self.assertEqual(sel2.eligible_count, 1)
        self.assertEqual(sel2.uncertain_count, 2)
        self.assertEqual(sel2.blocked_count, 1)
        self.assertEqual([e["number"] for e in sel2.eligible], [1])
        self.assertEqual([u["number"] for u in sel2.uncertain], [2, 4])

    def test_select_stops_at_max_candidates_and_on_budget(self):
        cands = [_candidate(i, repo=f"org/repo{i}") for i in range(1, 46)]
        statuses = {i: _ver_result("blocked", reasons=("closed",)) for i in range(1, 46)}
        fv = _FakeVerifier(statuses, max_requests=300, cost_per_call=1)
        sel = finder.select_issues(cands, fv, dict(finder.DEFAULT_VERIFICATION))
        self.assertEqual(sel.checked, 40)
        self.assertEqual(sel.blocked_count, 40)
        self.assertEqual(sel.eligible_count, 0)
        self.assertFalse(sel.stopped_early)

        # Budget exhaustion stops early
        fv_budget = _FakeVerifier(statuses, max_requests=10, cost_per_call=4)
        sel_b = finder.select_issues(cands, fv_budget, dict(finder.DEFAULT_VERIFICATION))
        self.assertTrue(sel_b.stopped_early)
        self.assertLess(sel_b.checked, 40)
        self.assertLessEqual(sel_b.requests_used, 10)

    def test_select_disabled_marks_unverified_and_skips_verifier(self):
        cands = [_candidate(i, repo=f"org/repo{i}") for i in range(1, 8)]
        fv = _FakeVerifier({})
        settings = {**finder.DEFAULT_VERIFICATION, "enabled": False, "shortlist_size": 5}
        sel = finder.select_issues(cands, fv, settings)
        self.assertEqual(fv.calls, [])
        self.assertFalse(sel.verification_enabled)
        self.assertEqual(sel.eligible, [])
        self.assertEqual(len(sel.unverified), 5)

        disc = finder.DiscoveryResult(cands, searches_planned=1, searches_failed=0, repos_failed=0, searches_succeeded=1)
        html_out = finder.build_html(disc, sel, "complete", settings)
        self.assertIn("Unverified", html_out)
        self.assertNotIn("No blockers found", html_out)

    def test_per_repo_cap_policy_skip_and_unexpected_verification_error(self):
        # 11 candidates from one repo -> at most 3 eligible, 8 skipped (no requests), later repos still reached
        big_repo = [_candidate(i, repo="org/big") for i in range(1, 12)]
        later_repos = [
            _candidate(12, repo="org/other1"),
            _candidate(13, repo="org/other2"),
        ]
        all_cands = big_repo + later_repos
        statuses = {c["number"]: _ver_result("eligible") for c in all_cands}
        fv = _FakeVerifier(statuses, max_requests=300, cost_per_call=5)
        sel = finder.select_issues(all_cands, fv, dict(finder.DEFAULT_VERIFICATION))

        self.assertEqual(sel.eligible_count, 5)
        self.assertEqual(sel.checked, 5)
        self.assertEqual(sel.skipped_count, 8)
        self.assertFalse(sel.stopped_early)
        self.assertEqual(
            [e["repo"] for e in sel.eligible],
            ["org/big", "org/big", "org/big", "org/other1", "org/other2"],
        )
        self.assertEqual(len(fv.calls), 5)

        # Same max_per_repo cap applies to "Needs your check" section
        unc_cands = [_candidate(i, repo="org/big") for i in range(1, 6)] + [
            _candidate(6, repo="org/other")
        ]
        unc_entries = [
            {**c, "verification": _ver_result("uncertain", reasons=("possible_claim",))}
            for c in unc_cands
        ]
        disc_u = finder.DiscoveryResult(unc_cands, 1, 0, 0, searches_succeeded=1)
        sel_u = finder.SelectionResult(
            eligible=[],
            uncertain=unc_entries,
            checked=6,
            eligible_count=0,
            uncertain_count=6,
            blocked_count=0,
            requests_used=30,
            stopped_early=False,
            skipped_count=0,
        )
        inc_settings = {**finder.DEFAULT_VERIFICATION, "include_uncertain": True, "max_per_repo": 3}
        html_u = finder.build_html(disc_u, sel_u, "complete", inc_settings)
        text_u = finder.build_text_digest(disc_u, sel_u, "complete", inc_settings)
        for out in (html_u, text_u):
            self.assertIn("Issue 1", out)
            self.assertIn("Issue 2", out)
            self.assertIn("Issue 3", out)
            self.assertNotIn("Issue 4", out)
            self.assertNotIn("Issue 5", out)
            self.assertIn("Issue 6", out)

        # Policy-restricted repo is checked ONCE and remaining candidates from it are skipped
        pol_cands = [
            _candidate(21, repo="org/restricted"),
            _candidate(22, repo="org/restricted"),
            _candidate(23, repo="org/restricted"),
            _candidate(24, repo="org/clean"),
        ]
        pol_statuses = {
            21: _ver_result("uncertain", reasons=("policy_restriction",)),
            22: _ver_result("uncertain", reasons=("policy_restriction",)),
            23: _ver_result("uncertain", reasons=("policy_restriction",)),
            24: _ver_result("eligible"),
        }
        fv_pol = _FakeVerifier(pol_statuses, max_requests=300, cost_per_call=5)
        sel_pol = finder.select_issues(pol_cands, fv_pol, dict(finder.DEFAULT_VERIFICATION))
        self.assertEqual(fv_pol.calls, [("org/restricted", 21), ("org/clean", 24)])
        self.assertEqual(sel_pol.checked, 2)
        self.assertEqual(sel_pol.skipped_count, 2)
        self.assertEqual(sel_pol.eligible_count, 1)
        self.assertFalse(sel_pol.stopped_early)

        # Unexpected error while checking one issue skips it, counts error, and leaves a partial digest
        class _ExplodingVerifier(_FakeVerifier):
            def verify_issue(self, repo: str, number: int) -> VerificationResult:
                if number == 1:
                    raise RuntimeError("unexpected parser crash")
                return super().verify_issue(repo, number)

        err_cands = [_candidate(1, repo="org/r1"), _candidate(2, repo="org/r2")]
        ev = _ExplodingVerifier({2: _ver_result("eligible")}, max_requests=300, cost_per_call=4)
        with contextlib.redirect_stdout(io.StringIO()):
            sel_err = finder.select_issues(err_cands, ev, dict(finder.DEFAULT_VERIFICATION))
        self.assertEqual(sel_err.errors_count, 1)
        self.assertEqual(sel_err.eligible_count, 1)
        self.assertEqual([e["number"] for e in sel_err.eligible], [2])

        # Verify main() sends partial digest when selection has errors_count > 0
        disc_err = finder.DiscoveryResult(err_cands, 1, 0, 0, searches_succeeded=1)
        post_resp = _make_response(json_data={"id": "msg_err"})
        stdout_err = io.StringIO()
        with (
            mock.patch.dict(
                os.environ,
                {"GITHUB_TOKEN": "gt", "RESEND_API_KEY": "rk", "TO_EMAIL": "a@example.com"},
                clear=True,
            ),
            mock.patch("finder.collect_issues", return_value=disc_err),
            mock.patch("finder.select_issues", return_value=sel_err),
            mock.patch("finder.requests.post", return_value=post_resp) as mock_post_err,
            contextlib.redirect_stdout(stdout_err),
        ):
            finder.main([])
        self.assertIn("scan_state=partial", stdout_err.getvalue())
        self.assertIn("errors=1", stdout_err.getvalue())
        sent_html = mock_post_err.call_args.kwargs["json"]["html"]
        self.assertIn("Partial scan warning", sent_html)
        self.assertIn("Errors: 1", sent_html)

        # KeyboardInterrupt and SystemExit are NOT caught by select_issues
        for exc_cls in (KeyboardInterrupt, SystemExit):
            with self.subTest(exc=exc_cls.__name__):
                class _FatalVerifier(_FakeVerifier):
                    def verify_issue(self, repo: str, number: int) -> VerificationResult:
                        raise exc_cls()

                with self.assertRaises(exc_cls):
                    finder.select_issues(
                        err_cands, _FatalVerifier({}), dict(finder.DEFAULT_VERIFICATION)
                    )

    def test_html_escapes_xss_and_blocks_javascript_urls_and_renders_sections(self):
        evil_cand = _candidate(
            1,
            repo='org/"evil<script>alert(1)</script>',
            title='Fix <script>alert("xss")</script> & "quotes"',
            url="javascript:alert(1)",
        )
        evil_cand["labels"] = ['<img src=x onerror=alert(1)>']
        evil_cand["body_preview"] = '<script>steal()</script> "quote"'
        eligible_entry = {
            **evil_cand,
            "verification": _ver_result(
                "eligible",
                limitations=('Only CONTRIBUTING <script>bad</script> inspected.',),
            ),
        }
        uncertain_cand = _candidate(2, title="Uncertain <b>item</b>")
        uncertain_entry = {
            **uncertain_cand,
            "verification": _ver_result(
                "uncertain",
                reasons=("possible_claim",),
                evidence_urls=(
                    "https://github.com/org/repo/issues/2#issuecomment-1",
                    "javascript:alert(2)",
                ),
            ),
        }
        disc = finder.DiscoveryResult([evil_cand, uncertain_cand], 2, 1, 0, searches_succeeded=1)
        sel = finder.SelectionResult(
            eligible=[eligible_entry],
            uncertain=[uncertain_entry],
            checked=2,
            eligible_count=1,
            uncertain_count=1,
            blocked_count=0,
            requests_used=12,
            stopped_early=False,
            verification_enabled=True,
        )
        settings = {**finder.DEFAULT_VERIFICATION, "include_uncertain": True}
        html_out = finder.build_html(disc, sel, "partial", settings)

        self.assertNotIn("<script>", html_out)
        self.assertNotIn("<img ", html_out)
        self.assertNotIn('href="javascript:', html_out)
        self.assertIn("&lt;script&gt;", html_out)
        self.assertIn("&quot;quotes&quot;", html_out)
        self.assertIn("No blockers found", html_out)
        self.assertIn("2026-12-23 12:00 UTC", html_out)
        self.assertIn("Needs your check", html_out)
        self.assertIn("Partial scan warning", html_out)
        self.assertIn("https://github.com/org/repo/issues/2#issuecomment-1", html_out)

    def test_dry_run_zero_eligible_failed_scan_and_unknown_cli_args(self):
        # Unknown CLI arg exits non-zero before any request
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch("finder.requests.get") as mock_get,
            mock.patch("finder.requests.post") as mock_post,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            with self.assertRaises(SystemExit) as ctx:
                finder.main(["--unknown-flag"])
            self.assertNotEqual(ctx.exception.code, 0)
            mock_get.assert_not_called()
            mock_post.assert_not_called()

        # Dry run with email vars unset prints text digest and never calls requests.post
        disc_ok = finder.DiscoveryResult(
            [_candidate(1)], searches_planned=1, searches_failed=0, repos_failed=0, searches_succeeded=1
        )
        sel_ok = finder.SelectionResult(
            eligible=[{**_candidate(1), "verification": _ver_result("eligible")}],
            uncertain=[],
            checked=1,
            eligible_count=1,
            uncertain_count=0,
            blocked_count=0,
            requests_used=6,
            stopped_early=False,
            verification_enabled=True,
        )
        stdout = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"GITHUB_TOKEN": "tok"}, clear=True),
            mock.patch("finder.collect_issues", return_value=disc_ok),
            mock.patch("finder.select_issues", return_value=sel_ok),
            mock.patch("finder.requests.post") as mock_post,
            contextlib.redirect_stdout(stdout),
        ):
            finder.main(["--dry-run"])
        mock_post.assert_not_called()
        out = stdout.getvalue()
        self.assertIn("found=1", out)
        self.assertIn("eligible=1", out)
        self.assertIn("No blockers found", out)

        # Complete run with zero eligible STILL sends short digest email with counts
        sel_zero = finder.SelectionResult(
            eligible=[],
            uncertain=[],
            checked=1,
            eligible_count=0,
            uncertain_count=0,
            blocked_count=1,
            requests_used=1,
            stopped_early=False,
            verification_enabled=True,
        )
        post_resp = _make_response(json_data={"id": "msg_zero"})
        with (
            mock.patch.dict(
                os.environ,
                {"GITHUB_TOKEN": "gt", "RESEND_API_KEY": "rk", "TO_EMAIL": "a@example.com"},
                clear=True,
            ),
            mock.patch("finder.collect_issues", return_value=disc_ok),
            mock.patch("finder.select_issues", return_value=sel_zero),
            mock.patch("finder.requests.post", return_value=post_resp) as mock_post_zero,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            finder.main([])
        mock_post_zero.assert_called_once()
        sent_html = mock_post_zero.call_args.kwargs["json"]["html"]
        self.assertIn("No eligible issues found", sent_html)
        self.assertIn("Blocked: 1", sent_html)

        # Failed scan sends nothing and exits non-zero
        disc_fail = finder.DiscoveryResult(
            [], searches_planned=2, searches_failed=2, repos_failed=0, searches_succeeded=0
        )
        stderr = io.StringIO()
        with (
            mock.patch.dict(
                os.environ,
                {"GITHUB_TOKEN": "gt", "RESEND_API_KEY": "rk", "TO_EMAIL": "a@example.com"},
                clear=True,
            ),
            mock.patch("finder.collect_issues", return_value=disc_fail),
            mock.patch("finder.requests.post") as mock_post_fail,
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(stderr),
        ):
            with self.assertRaises(SystemExit) as ctx_fail:
                finder.main([])
        self.assertNotEqual(ctx_fail.exception.code, 0)
        mock_post_fail.assert_not_called()
        self.assertIn("Scan failed", stderr.getvalue())

    def test_incomplete_verification_client_stopped_hide_uncertain_and_max_requests_wiring(self):
        cands = [_candidate(1), _candidate(2)]

        # 1. client.stopped during verification sets stopped_early and halts before next candidate
        class _StoppingVerifier(_FakeVerifier):
            def verify_issue(self, repo: str, number: int) -> VerificationResult:
                res = super().verify_issue(repo, number)
                self.client.stopped = True
                return res

        sv = _StoppingVerifier(
            {
                1: _ver_result("uncertain", reasons=("incomplete_timeline",)),
                2: _ver_result("eligible"),
            },
            max_requests=150,
            cost_per_call=2,
        )
        sel_stopped = finder.select_issues(cands, sv, dict(finder.DEFAULT_VERIFICATION))
        self.assertTrue(sel_stopped.stopped_early)
        self.assertEqual(sel_stopped.checked, 1)
        self.assertEqual(sel_stopped.incomplete_count, 1)

        # 2. include_uncertain: false hides "Needs your check" in both HTML and text even with uncertain items
        disc = finder.DiscoveryResult(cands, 1, 0, 0, searches_succeeded=1)
        hide_settings = {**finder.DEFAULT_VERIFICATION, "include_uncertain": False}
        html_hidden = finder.build_html(disc, sel_stopped, "partial", hide_settings)
        text_hidden = finder.build_text_digest(disc, sel_stopped, "partial", hide_settings)
        self.assertNotIn("Needs your check", html_hidden)
        self.assertNotIn("Needs your check", text_hidden)
        self.assertIn("Incomplete: 1", html_hidden)
        self.assertIn("incomplete=1", text_hidden)

        # 3. Verification outage (incomplete_count > 0, stopped_early=False) makes main() report partial in console & email
        sel_outage = finder.SelectionResult(
            eligible=[],
            uncertain=[
                {**cands[0], "verification": _ver_result("uncertain", reasons=("incomplete_issue",))},
                {**cands[1], "verification": _ver_result("uncertain", reasons=("incomplete_issue",))},
            ],
            checked=2,
            eligible_count=0,
            uncertain_count=2,
            blocked_count=0,
            requests_used=6,
            stopped_early=False,
            incomplete_count=2,
            verification_enabled=True,
        )
        post_resp = _make_response(json_data={"id": "msg_outage"})
        stdout_outage = io.StringIO()
        with (
            mock.patch.dict(
                os.environ,
                {"GITHUB_TOKEN": "gt", "RESEND_API_KEY": "rk", "TO_EMAIL": "a@example.com"},
                clear=True,
            ),
            mock.patch("finder.collect_issues", return_value=disc),
            mock.patch("finder.select_issues", return_value=sel_outage),
            mock.patch("finder.requests.post", return_value=post_resp) as mock_post_outage,
            contextlib.redirect_stdout(stdout_outage),
        ):
            finder.main([])
        console_outage = stdout_outage.getvalue()
        email_outage = mock_post_outage.call_args.kwargs["json"]["html"]
        self.assertIn("scan_state=partial", console_outage)
        self.assertIn("incomplete=2", console_outage)
        self.assertIn("WARNING: Partial scan", console_outage)
        self.assertIn("Partial scan warning", email_outage)
        self.assertIn("Incomplete: 2", email_outage)
        self.assertIn("<strong>Scan state:</strong> partial", email_outage)

        # 4. Selection stopped_early (with incomplete_count=0) makes main() report partial in console & email
        sel_early = finder.SelectionResult(
            eligible=[],
            uncertain=[],
            checked=1,
            eligible_count=0,
            uncertain_count=0,
            blocked_count=1,
            requests_used=10,
            stopped_early=True,
            incomplete_count=0,
            verification_enabled=True,
        )
        stdout_early = io.StringIO()
        with (
            mock.patch.dict(
                os.environ,
                {"GITHUB_TOKEN": "gt", "RESEND_API_KEY": "rk", "TO_EMAIL": "a@example.com"},
                clear=True,
            ),
            mock.patch("finder.collect_issues", return_value=disc),
            mock.patch("finder.select_issues", return_value=sel_early),
            mock.patch("finder.requests.post", return_value=post_resp) as mock_post_early,
            contextlib.redirect_stdout(stdout_early),
        ):
            finder.main([])
        self.assertIn("scan_state=partial", stdout_early.getvalue())
        self.assertIn("WARNING: Partial scan", stdout_early.getvalue())
        email_early = mock_post_early.call_args.kwargs["json"]["html"]
        self.assertIn("Partial scan warning", email_early)
        self.assertIn("<strong>Scan state:</strong> partial", email_early)

        # 5. main() passes configured max_requests to the verification client
        captured_max_requests: list[int] = []

        def spy_select(candidates, verifier, settings):
            captured_max_requests.append(verifier.client.max_requests)
            return sel_early

        custom_settings = {**finder.DEFAULT_VERIFICATION, "max_requests": 77}
        with (
            mock.patch.dict(os.environ, {"GITHUB_TOKEN": "gt"}, clear=True),
            mock.patch.object(finder, "VERIFICATION", custom_settings),
            mock.patch("finder.collect_issues", return_value=disc),
            mock.patch("finder.select_issues", side_effect=spy_select),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            finder.main(["--dry-run"])
        self.assertEqual(captured_max_requests, [77])

        # 6. main() shares one SearchPacer instance between discovery and verification clients
        seen_pacers: list = []

        def spy_collect(client=None, search_pacer=None):
            seen_pacers.append(client._search_pacer)
            return disc

        def spy_select_pacer(candidates, verifier, settings):
            seen_pacers.append(verifier.client._search_pacer)
            return sel_early

        with (
            mock.patch.dict(os.environ, {"GITHUB_TOKEN": "gt"}, clear=True),
            mock.patch("finder.collect_issues", side_effect=spy_collect),
            mock.patch("finder.select_issues", side_effect=spy_select_pacer),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            finder.main(["--dry-run"])
        self.assertEqual(len(seen_pacers), 2)
        self.assertIs(seen_pacers[0], seen_pacers[1])

        # 7. Discovery stopped_early alone (zero failures) makes scan_state == "partial"
        disc_stopped_clean = finder.DiscoveryResult(
            candidates=[cands[0]],
            searches_planned=2,
            searches_failed=0,
            repos_failed=0,
            stopped_early=True,
            searches_succeeded=1,
            searches_incomplete=0,
            items_failed=0,
        )
        self.assertEqual(disc_stopped_clean.scan_state, "partial")

        # Also exercise through collect_issues when client hits budget before 2nd search with 0 failures
        one_req_client = GitHubClient(
            max_requests=1,
            http_get=lambda url, **kw: _make_response(json_data={"items": []}),
            sleep=lambda s: None,
        )
        with (
            mock.patch.object(finder, "LANGUAGES", ["python"]),
            mock.patch.object(finder, "SEARCH_LABELS", ["good first issue", "help wanted"]),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            budget_stop_disc = finder.collect_issues(client=one_req_client)
        self.assertEqual(budget_stop_disc.searches_failed, 0)
        self.assertEqual(budget_stop_disc.repos_failed, 0)
        self.assertEqual(budget_stop_disc.items_failed, 0)
        self.assertTrue(budget_stop_disc.stopped_early)
        self.assertEqual(budget_stop_disc.scan_state, "partial")


if __name__ == "__main__":
    unittest.main()
