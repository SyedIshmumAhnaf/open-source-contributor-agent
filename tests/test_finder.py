"""Unit tests for finder.py (stdlib unittest, deterministic, no network/sleep)."""

import contextlib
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


REPO_ROOT = Path(__file__).resolve().parent.parent
NEUTRAL_BODY_300 = "x" * 300


def _make_issue(
    *,
    issue_id: int = 1,
    title: str = "Neutral title",
    body: str = NEUTRAL_BODY_300,
    comments: int = 0,
    assignee=None,
    labels: list[str] | None = None,
    repo_full: str = "org/repo",
    html_url: str | None = None,
    created_at: str = "2026-12-01T00:00:00Z",
) -> dict:
    return {
        "id": issue_id,
        "title": title,
        "body": body,
        "comments": comments,
        "assignee": assignee,
        "labels": [{"name": name} for name in (labels or [])],
        "repository_url": f"https://api.github.com/repos/{repo_full}",
        "html_url": html_url or f"https://github.com/{repo_full}/issues/{issue_id}",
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
                        finder.main()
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
            },
        )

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
                TOP_N=8,
            ),
            mock.patch("finder.time.sleep"),
            mock.patch("finder.random.shuffle"),
            mock.patch("finder.random.uniform", return_value=0),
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

        def fake_get(url, headers=None, params=None):
            if url == "https://api.github.com/search/issues":
                q = params["q"]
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
            results = finder.collect_issues()

        # Kept: issue 1 (beginner, 0 comments, 2500 stars = 83),
        #       issue 2 (beginner, 5 comments, 2500 stars = 70),
        #       issue 6 (general, 0 comments, 200 stars = 44)
        self.assertEqual([r["title"] for r in results], [
            "Good issue 1",
            "Good issue 2",
            "Borderline 200 stars",
        ])
        self.assertEqual([r["score"] for r in results], [83, 70, 44])
        # Each repo fetched at most once (org/shared used by issues 1 & 2)
        self.assertEqual(repo_calls["org/shared"], 1)
        self.assertEqual(repo_calls["org/old"], 1)
        self.assertEqual(repo_calls["org/small"], 1)
        self.assertEqual(repo_calls["org/exact200"], 1)

    def test_sorts_by_score_and_caps_at_top_n(self):
        # 10 valid issues with known scores; TOP_N (8) should keep the top 8 in descending order.
        specs = [
            ("Issue 0", "help wanted", 16, 200, NEUTRAL_BODY_300),       # 11
            ("Issue 1", "help wanted", 10, 200, NEUTRAL_BODY_300),       # 21
            ("Issue 2", "help wanted", 4, 500, NEUTRAL_BODY_300),        # 37
            ("Issue 3", "help wanted", 2, 1000, NEUTRAL_BODY_300),       # 51
            ("Issue 4", "good first issue", 16, 2000, NEUTRAL_BODY_300), # 50
            ("Issue 5", "good first issue", 10, 2000, NEUTRAL_BODY_300), # 60
            ("Issue 6", "good first issue", 4, 2000, NEUTRAL_BODY_300),  # 70
            ("Issue 7", "good first issue", 2, 2000, NEUTRAL_BODY_300),  # 80
            ("Issue 8", "good first issue", 0, 2000, NEUTRAL_BODY_300),  # 83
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

        def fake_get(url, headers=None, params=None):
            if url == "https://api.github.com/search/issues":
                return _make_response(json_data={"items": items})
            full_name = url.split("repos/")[-1]
            return _make_response(json_data=repos[full_name])

        with (
            mock.patch.object(finder, "SEARCH_LABELS", ["good first issue"]),
            mock.patch("finder.requests.get", side_effect=fake_get),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            results = finder.collect_issues()

        self.assertEqual(len(results), finder.TOP_N)
        scores = [r["score"] for r in results]
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertEqual(
            [r["title"] for r in results],
            ["Issue 9", "Issue 8", "Issue 7", "Issue 6", "Issue 5", "Issue 3", "Issue 4", "Issue 2"],
        )

    def test_continues_when_one_search_raises_http_error(self):
        surviving_issue = _make_issue(
            issue_id=42,
            title="Surviving issue",
            repo_full="org/alive",
            labels=["help wanted"],
        )

        def fake_get(url, headers=None, params=None):
            if url == "https://api.github.com/search/issues":
                q = params["q"]
                if 'label:"good first issue"' in q:
                    return _make_response(
                        status_code=500,
                        http_error="500 Server Error",
                    )
                if 'label:"help wanted"' in q:
                    return _make_response(json_data={"items": [surviving_issue]})
            if url == "https://api.github.com/repos/org/alive":
                return _make_response(json_data=_make_repo(stars=2000))
            raise AssertionError(f"Unexpected URL: {url}")

        with (
            mock.patch("finder.requests.get", side_effect=fake_get),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            results = finder.collect_issues()

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["title"], "Surviving issue")


if __name__ == "__main__":
    unittest.main()
