# GitHub Latest Agency Agent

A small, dependency-free automation that keeps a project's pinned GitHub Actions
at their **latest published release** — without giving up commit-pinning. It is
designed to be dropped into **any** repository: two files, no configuration, no
third-party actions.

- **Script:** [`scripts/agency_agent.py`](../scripts/agency_agent.py)
- **Workflow:** [`.github/workflows/agency-agent.yml`](../.github/workflows/agency-agent.yml)

## What it does

Once a week (and on demand via **Run workflow**) the agent:

1. Scans every file in `.github/workflows/`.
2. Finds each action pinned to a commit SHA with a version comment, e.g.

   ```yaml
   - uses: actions/checkout@9c091bb21b7c1c1d1991bb908d89e4e9dddfe3e0  # v7.0.0
   ```

3. Asks the GitHub API for that action's latest stable release, and resolves
   the release tag back to the commit it points at.
4. Rewrites the pin and the comment when a newer release exists, upgrading only
   (never downgrading, never adopting pre-releases).
5. Opens a single, reviewable pull request with all the bumps and a summary
   table.

If everything is already current, it does nothing.

## Why not just Dependabot?

Dependabot does this well when it is configured. The agency agent is for the
common case where it **isn't**: it is one self-contained file pair you can copy
into any repo — including ones without a `dependabot.yml` — and it keeps the
security-preferred *pin-to-SHA + human-readable comment* style intact. Run
either or both; they do not conflict.

## Scope: SHA-pinned actions only

Only actions already pinned to a commit SHA are updated. Tag-pinned refs
(`@v4`, `@main`) are reported as **unmanaged** and left untouched, so the agent
never silently changes a project's pinning policy. To bring an action under
management, pin it to a SHA:

```yaml
# before — unmanaged
- uses: actions/setup-node@v4
# after — managed, tracked to the latest release
- uses: actions/setup-node@1a4442ca2c25e4f6b8b0b0b1b1b1b1b1b1b1b1b1  # v4.0.0
```

Local actions (`./…`) and Docker actions (`docker://…`) are ignored — they are
not versioned through the GitHub releases API.

## Drop it into another project

1. Copy `scripts/agency_agent.py` and `.github/workflows/agency-agent.yml` into
   the target repository.
2. In **Settings → Actions → General → Workflow permissions**, enable
   **“Allow GitHub Actions to create and approve pull requests.”** The workflow
   uses the built-in `GITHUB_TOKEN` (no PAT or secret to manage), but opening a
   PR requires this toggle.
3. That's it. The workflow's `GITHUB_TOKEN` already authenticates the API calls
   (5,000 requests/hour) and pushes the update branch.

## Running it locally

The script is standard-library-only (Python 3.9+) and safe to run by hand:

```bash
# Report what would change; exit 1 if updates are available (good for CI gates).
python3 scripts/agency_agent.py --check

# Apply the updates in place.
python3 scripts/agency_agent.py

# Skip specific actions (repeatable; also reads AGENCY_AGENT_IGNORE).
python3 scripts/agency_agent.py --ignore actions/checkout --ignore docker/login-action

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
- No untrusted `${{ … }}` values are interpolated into shell steps.

## Tests

The pure logic (parsing, tag selection, planning, rewriting) is covered by
[`tests/test_agency_agent.py`](../tests/test_agency_agent.py).
