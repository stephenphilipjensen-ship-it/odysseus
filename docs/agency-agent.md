# GitHub Latest Agency Agent

A small, dependency-free automation that keeps a project's **GitHub-pinned
dependencies** at their **latest published release** — without giving up pinning
discipline. It is designed to be dropped into **any** repository: two files, no
configuration, no third-party actions.

- **Script:** [`scripts/agency_agent.py`](../scripts/agency_agent.py)
- **Workflow:** [`.github/workflows/agency-agent.yml`](../.github/workflows/agency-agent.yml)

## What it manages

Two kinds of GitHub-pinned dependency, each in its **native pinning style** — the
agent bumps the version but never changes *how* you pin.

### 1. GitHub Actions (`.github/workflows/*.yml`)

Actions pinned to a commit SHA with a version comment:

```yaml
- uses: actions/checkout@9c091bb21b7c1c1d1991bb908d89e4e9dddfe3e0  # v7.0.0
```

The agent resolves the action's latest release back to its commit SHA and
rewrites the pin + comment. **Only SHA-pinned actions are managed**; tag-pinned
refs (`@v4`, `@main`) are reported as *unmanaged* and left untouched, so the
agent never silently changes a project's pinning policy. Pin to a SHA to enable:

```yaml
# unmanaged                                   # managed
- uses: actions/setup-node@v4        →        - uses: actions/setup-node@<sha>  # v4.0.0
```

### 2. pre-commit hooks (`.pre-commit-config.yaml`)

Hooks pinned to a release tag — pre-commit's native convention:

```yaml
- repo: https://github.com/psf/black
  rev: 24.4.2
```

The agent bumps `rev:` to the latest release tag (the same thing
`pre-commit autoupdate` does). **Only tag-pinned revs are managed**; SHA-frozen
revs (`pre-commit autoupdate --freeze`) and non-GitHub repos (`repo: local`,
`repo: meta`, other hosts) are left untouched.

## What it does

Once a week (and on demand via **Run workflow**) the agent scans both sources,
asks the GitHub API for each dependency's latest stable release (**upgrade-only,
never pre-releases**), rewrites the pins that are behind, and opens a single,
reviewable pull request with a summary table. If everything is current, it does
nothing.

## Out of scope: Docker base images

Docker images (`FROM python:3.14-slim`) are **intentionally not** managed. They
are registry artifacts, not GitHub releases — a pinned major like `3.14` is a
policy choice, not a version to chase to "latest" — and Dependabot's `docker`
ecosystem already covers them. Keeping the agent GitHub-native keeps it simple
and dependency-free.

## Why not just Dependabot?

Dependabot does this well when it is configured. The agency agent is for the
common case where it **isn't**: it is one self-contained file pair you can copy
into any repo — including ones without a `dependabot.yml` — and it keeps the
security-preferred pinning styles intact. Run either or both; they do not
conflict.

## Drop it into another project

1. Copy `scripts/agency_agent.py` and `.github/workflows/agency-agent.yml` into
   the target repository.
2. In **Settings → Actions → General → Workflow permissions**, enable
   **“Allow GitHub Actions to create and approve pull requests.”** Opening a
   PR requires this toggle.
3. Add an **`AGENCY_AGENT_TOKEN`** repository secret: a fine-grained PAT
   scoped to the repo with **Contents**, **Workflows**, and **Pull requests**
   set to read/write. GitHub rejects any push that modifies
   `.github/workflows/` when it is authenticated with the built-in
   `GITHUB_TOKEN` — and workflow files are exactly what this agent updates.
   Without the secret the agent still handles non-workflow pins
   (`.pre-commit-config.yaml`) and fails with a clear message when workflow
   pins need a bump.
4. That's it. The token also authenticates the API calls (5,000
   requests/hour) and pushes the update branch.

## Running it locally

The script is standard-library-only (Python 3.9+) and safe to run by hand:

```bash
# Report what would change; exit 1 if updates are available (good for CI gates).
python3 scripts/agency_agent.py --check

# Apply the updates in place.
python3 scripts/agency_agent.py

# Skip specific repos (repeatable; also reads AGENCY_AGENT_IGNORE).
python3 scripts/agency_agent.py --ignore actions/checkout --ignore psf/black

# Write the Markdown summary somewhere (used as the PR body in CI).
python3 scripts/agency_agent.py --summary-file summary.md
```

Set `GITHUB_TOKEN` (or `GH_TOKEN`) in the environment to authenticate the API
calls and lift the unauthenticated rate limit.

## Security notes

The workflow follows the same hardening the rest of this repo's CI uses:

- **Default-deny permissions** at the top level; the job grants only
  `contents: write` and `pull-requests: write`.
- The one action it uses (`actions/checkout`) is itself **SHA-pinned**.
- `persist-credentials: false` on checkout; the push and PR are authenticated
  through `gh auth setup-git`, so the token never lands in the git remote URL.
- The `AGENCY_AGENT_TOKEN` PAT is scoped to a single repository and to the
  three permissions the job actually exercises (contents, workflows, pull
  requests) — it is used only in the final push/PR step.
- No untrusted `${{ … }}` values are interpolated into shell steps.

## Tests

The pure logic (parsing, tag selection, planning, rewriting) is covered by
[`tests/test_agency_agent.py`](../tests/test_agency_agent.py) — 25 tests, no
network required.
