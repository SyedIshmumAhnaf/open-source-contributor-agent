# OSS Issue Finder

Automatically discovers, scores, and verifies beginner-friendly open source issues matched to your stack every Thursday at 10pm BDT (4pm UTC), and delivers a digest via Resend.

## How it works

1. **Search** — Queries the GitHub Search API for open, unassigned `good first issue` and `help wanted` issues created in the last 90 days in your configured languages (spaced 2.5 seconds apart and honoring GitHub rate-limit headers).
2. **Score** — Ranks candidates by repository health, comment count, description quality, language weights, keyword nudges, and optional docs-only deprioritization.
3. **Verify** — Runs bounded, read-only eligibility checks against top-ranked candidates before recommending them:
   - Current issue state, lock status, assignees, triage/design notices, umbrella markers, and reporter-ownership signals.
   - Timeline comments (claims and withdrawals), cross-referenced PRs, and related open issues.
   - Pull request search for competing or closed PRs referencing the issue.
   - Repository `CONTRIBUTING` and `README` contribution policy signals (cached once per repository).
4. **Email** — Prints a plain-text summary and sends an HTML digest via Resend (skipped when running with `--dry-run`).

### Verification statuses

- **Eligible ("No blockers found")** — All four checks completed and found no blocker, competing PR, active or tentative claim, triage/design hold, or policy restriction.
- **Uncertain ("Needs your check")** — One or more signals need a quick human look (for example, a tentative claim comment, a linked PR without a closing keyword, a closed PR, a related issue, a triage/design notice, a policy restriction, or an incomplete check). Excluded from recommendations by default unless `include_uncertain: true`.
- **Blocked** — A clear stop signal was found (closed, locked, assigned, not an issue, open competing PR with a closing keyword, recent strong claim within 30 days, or an unconditional policy conflict). Never recommended.

> **What "No blockers found" promises — and does not promise:**
> It is a point-in-time snapshot of public GitHub data at the UTC check timestamp shown on each pick. An issue can be claimed or receive a PR minutes later. Verification also inspects only `CONTRIBUTING` and `README` (up to 100 KB each) and uses best-effort phrase matching for comments, so always glance at recent comments and any linked contribution rules before starting.

### Run outcomes (`complete`, `partial`, `failed`)

- **`complete`** — All planned searches, repository lookups, and candidate verification checks finished without error. Sends the digest (or prints it in `--dry-run`) and exits `0`.
- **`partial`** — Some searches, repository lookups, or verification checks did not complete (for example due to transient HTTP errors, rate-limit wait caps, or reaching `max_requests`). Still sends/prints whatever was verified, shows a partial-scan warning banner and counts, and exits `0`.
- **`failed`** — Every GitHub search query failed. Prints an error summary to stderr, sends no email, and exits `1`.

---

## Setup

### 1. Fork or create a public repository

Push this code to a **public** GitHub repository so GitHub Actions can run on the free tier.

### 2. Create a read-only GitHub token (`GH_PAT`)

1. Open GitHub **Settings** → **Developer settings** → **Personal access tokens**.
2. Create a personal access token with **no scopes** (public read-only GitHub data needs no scopes; using a dedicated token avoids `GITHUB_TOKEN` search/rate-limit limits and keeps permissions minimal).
3. Copy the token.

### 3. Get a Resend API key

1. Sign up at [resend.com](https://resend.com) — the free tier allows 100 emails/day.
2. Go to **API Keys** → **Create API Key** and copy the key.

### 4. Add repository secrets

Go to your repo → **Settings** → **Secrets and variables** → **Actions** → **New repository secret** and add all **three** secrets:

| Secret name      | Value                                                                      |
|------------------|----------------------------------------------------------------------------|
| `GH_PAT`         | GitHub personal access token with **no scopes** (read-only public data)    |
| `RESEND_API_KEY` | Your Resend API key                                                        |
| `TO_EMAIL`       | The email address to send digests to                                       |

### 5. Test manually or locally

- **GitHub Actions:** Go to **Actions** → **Weekly OSS Issue Finder** → **Run workflow**. The job runs the unit tests first and then runs `finder.py`.
- **Local dry run (no email sent):**
  ```bash
  GITHUB_TOKEN=your_read_only_token python3 finder.py --dry-run
  ```
  `--dry-run` requires only `GITHUB_TOKEN`, runs discovery, scoring, and verification, prints the text digest and stats to stdout, and never posts to Resend.

### 6. Scheduled runs and GitHub's 60-day inactivity rule

The cron fires every Thursday at 4pm UTC (10pm BDT).

> **Important:** GitHub automatically disables scheduled workflows in a public repository after **60 days** without repository activity (commits). If scheduled runs stop, open your repository on GitHub → **Actions** → **Weekly OSS Issue Finder** → click **Enable workflow**.

---

## Running unit tests

All unit and regression tests use Python's standard `unittest` library and run offline without any secrets:

```bash
python3 -m unittest discover -s tests -v
```

---

## Customising `skills.yaml`

### Languages

Edit `languages` in `skills.yaml`. Set `search: true`/`false` to include or exclude a language, `level` to record comfort, and an optional `weight` (`1.0` = neutral) to nudge scoring:

```yaml
languages:
  python:
    level: advanced
    search: true
    weight: 1.2
  typescript:
    level: beginner
    search: false
```

If `skills.yaml` is missing, malformed, or disables every language, `finder.py` falls back to `["python", "javascript"]` and prints a warning.

### Keywords and preferences

Soft scoring modifiers nudge ranking without excluding issues:

```yaml
keywords:
  positive:
    - cli
    - api
  negative:
    - blockchain

preferences:
  avoid_docs_only: true   # deprioritize quick docs/readme/typo-only issues
                          # (skipped if bug/enhancement or technical signals are present)
```

### Verification settings

Configure eligibility checks under the `verification` block in `skills.yaml`:

```yaml
verification:
  enabled: true
  max_candidates: 40
  max_requests: 300
  shortlist_size: 5
  max_per_repo: 3
  include_uncertain: false
```

| Key                 | Default | Allowed range   | Purpose                                                                                  |
|---------------------|---------|-----------------|------------------------------------------------------------------------------------------|
| `enabled`           | `true`  | `true` / `false`| Run verification before selecting picks. When `false`, sends unverified top-ranked picks.|
| `max_candidates`    | `40`    | `1` – `40`      | Maximum ranked candidates verified per run.                                              |
| `max_requests`      | `300`   | `1` – `300`     | Maximum GitHub GET requests allowed during verification.                                 |
| `shortlist_size`    | `5`     | `1` – `5`       | Maximum recommended issues in the digest (and max under "Needs your check").             |
| `max_per_repo`      | `3`     | `1` – `5`       | Cap on picks from any single repository in recommendations and "Needs your check".       |
| `include_uncertain` | `false` | `true` / `false`| When `true`, adds a separate "Needs your check" section for uncertain candidates.        |

- **3-per-repo cap:** By default (`max_per_repo: 3`), at most 3 issues from any one repository can appear in the recommended list (and at most 3 in "Needs your check"). Once a repository reaches `max_per_repo` eligible picks, remaining candidates from that repository are skipped without spending extra API requests.
- Invalid or out-of-range settings log a warning and safely fall back to their defaults.

### Discovery thresholds in `finder.py`

```python
MIN_STARS    = 200   # Minimum repository stars
MAX_COMMENTS = 15    # Higher comment counts are deprioritized
RECENCY_DAYS = 90    # Only search issues created in the last 90 days
```

### Dependencies

Listed in `requirements.txt` (`requests` and `PyYAML`) and installed via `pip install -r requirements.txt`.

---

## Project structure

```
.
├── finder.py                     # Discovery, scoring, selection, digest builder, CLI (--dry-run)
├── verifier.py                   # Bounded read-only GitHub client and eligibility verifier
├── skills.yaml                   # Languages, keywords, preferences, and verification settings
├── requirements.txt              # Python dependencies
├── tests/
│   ├── test_finder.py            # Discovery, scoring, config, selection, HTML safety, CLI tests
│   ├── test_verifier.py          # GitHub client, rate-limit, claim, PR, and policy tests
│   └── test_regression.py        # Synthetic regression scenarios and end-to-end --dry-run test
└── .github/
    └── workflows/
        └── schedule.yml          # Weekly cron, manual trigger, unit test gate, and finder run
```

## Roadmap

- **Phase 1** — Language-filtered search, complexity scoring, and email digest.
- **Phase 2** — `skills.yaml` skill profile: language selection/weighting, positive/negative keyword scoring, comment-count rebalancing, and docs-only deprioritization.
- **Phase 3 (current)** — Bounded eligibility verification (`verifier.py`), rate-limit-aware GitHub client, per-repo cap, `--dry-run`, HTML-safe digest with scan stats, and offline unit/regression tests.
- **Future** — Track worked issues and learn from contribution outcomes.
