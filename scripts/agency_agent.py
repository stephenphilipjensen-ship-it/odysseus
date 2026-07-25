#!/usr/bin/env python3
"""GitHub Latest Agency Agent -- keep GitHub-pinned dependencies at their latest release.

This is a small, dependency-free "agency agent": a script any project can drop
in (paired with .github/workflows/agency-agent.yml) to stay current with the
latest versions published on GitHub, without giving up pinning discipline.

It manages two kinds of GitHub-pinned dependency, each in its native style:

1. **GitHub Actions** in ``.github/workflows/*.yml``. The secure convention is a
   commit-SHA pin with the human-readable version in a trailing comment::

       - uses: actions/checkout@9c091bb21b7c1c1d1991bb908d89e4e9dddfe3e0  # v7.0.0

   Only SHA-pinned actions are touched; tag-pinned refs (``@v4``) are reported
   as unmanaged and left alone.

2. **pre-commit hooks** in ``.pre-commit-config.yaml``. pre-commit's native
   convention is a tag pin::

       - repo: https://github.com/psf/black
         rev: 24.4.2

   Only tag-pinned ``rev:`` values are bumped (to the latest release tag, the
   same thing ``pre-commit autoupdate`` would do); SHA-frozen revs are left
   alone.

The shared principle: never change a project's *pinning style*, only bump the
version within it.

For each dependency the agent asks GitHub for the latest stable release, rewrites
the pin when a newer release exists, and (via the companion workflow) opens a
single reviewable PR. Docker base images are intentionally out of scope -- they
are registry artifacts, not GitHub releases, and are better handled by
Dependabot's ``docker`` ecosystem.

Design: pure, network-free helpers (parsing, planning, rewriting, tag selection)
are kept separate from the thin IO layer (``github_get`` / ``resolve_latest`` /
``main``) so the logic is unit-testable without the network. Standard library
only -- it runs anywhere Python 3.9+ does.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional, Union

GITHUB_API = "https://api.github.com"

# Matches a workflow `uses:` line that references a published action
# (owner/repo[/subpath]@ref), with an optional trailing `# comment`. Local
# (`./...`) and docker (`docker://...`) actions do not match, which is what we
# want -- they are not versioned on the GitHub releases API.
USES_RE = re.compile(
    r"^(?P<prefix>\s*(?:-\s*)?uses:\s*)"
    r"(?P<quote>['\"]?)"
    r"(?P<owner>[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)/"
    r"(?P<repo>[A-Za-z0-9._-]+?)"
    r"(?P<path>(?:/[A-Za-z0-9._-]+)*)"
    r"@(?P<ref>[A-Za-z0-9._/-]+?)"
    r"(?P=quote)"
    r"(?P<trailer>(?:[ \t]+#[ \t]*(?P<comment>\S.*?))?)[ \t]*$"
)

# A pre-commit `- repo: <url>` line. The URL is captured raw and classified
# separately (only github.com repos are managed).
PRECOMMIT_REPO_RE = re.compile(r"^\s*-?\s*repo:\s*(?P<quote>['\"]?)(?P<url>\S+?)(?P=quote)\s*(?:#.*)?$")

# A pre-commit `rev: <value>` line, preserving any trailing comment.
PRECOMMIT_REV_RE = re.compile(
    r"^(?P<prefix>\s*rev:\s*)"
    r"(?P<quote>['\"]?)"
    r"(?P<rev>[^\s'\"#]+)"
    r"(?P=quote)"
    r"(?P<trailer>(?:[ \t]+#.*?)?)[ \t]*$"
)

_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_SEMVER_RE = re.compile(r"^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?P<pre>[-+].*)?$")
_GITHUB_URL_RE = re.compile(r"^(?:https?://|git@)github\.com[/:](?P<owner>[^/]+)/(?P<repo>[^/]+?)(?:\.git)?/?$")


@dataclass(frozen=True)
class ActionRef:
    """One `uses:` reference discovered in a workflow file."""

    file: str
    lineno: int  # 1-based
    owner: str
    repo: str
    path: str  # subpath after repo, e.g. "/upload-sarif"; "" if none
    ref: str  # the pinned SHA or tag
    comment: Optional[str]  # trailing version comment, if any
    raw_line: str  # original line, sans trailing newline
    kind: str = "action"

    @property
    def slug(self) -> str:
        return f"{self.owner}/{self.repo}"

    @property
    def is_sha_pinned(self) -> bool:
        return is_sha(self.ref)

    def rewrite(self, new_ref: str, new_version: str) -> str:
        """Return this line re-pinned to *new_ref* with a `# new_version`.

        Only the ref and the trailing comment change; indentation, list dash,
        quoting, and the action slug are preserved exactly.
        """
        m = USES_RE.match(self.raw_line)
        if not m:  # pragma: no cover - callers only pass matched lines
            return self.raw_line
        quote = m.group("quote")
        value = f"{self.owner}/{self.repo}{self.path}@{new_ref}"
        return f"{m.group('prefix')}{quote}{value}{quote}  # {new_version}"


@dataclass(frozen=True)
class PrecommitRef:
    """One pre-commit hook `rev:` pinned to a GitHub repo."""

    file: str
    lineno: int  # 1-based, the `rev:` line
    owner: str
    repo: str
    ref: str  # the pinned tag or SHA
    comment: Optional[str]  # not used by pre-commit convention; kept for the summary
    raw_line: str  # original `rev:` line, sans trailing newline
    path: str = ""  # interface parity with ActionRef (pre-commit has no subpath)
    kind: str = "precommit"

    @property
    def slug(self) -> str:
        return f"{self.owner}/{self.repo}"

    @property
    def is_sha_pinned(self) -> bool:
        return is_sha(self.ref)

    def rewrite(self, new_ref: str, new_version: str) -> str:
        """Return this `rev:` line re-pinned to *new_ref*, preserving comments."""
        m = PRECOMMIT_REV_RE.match(self.raw_line)
        if not m:  # pragma: no cover - callers only pass matched lines
            return self.raw_line
        quote = m.group("quote")
        return f"{m.group('prefix')}{quote}{new_ref}{quote}{m.group('trailer')}"


Ref = Union[ActionRef, PrecommitRef]


@dataclass(frozen=True)
class Update:
    """A planned rewrite of a single line."""

    ref: Ref
    new_ref: str
    new_version: str
    new_line: str


@dataclass
class Resolution:
    """Latest release info resolved for one GitHub repository."""

    tag: str
    sha: str


@dataclass
class RunResult:
    updates: list[Update] = field(default_factory=list)
    unmanaged: list[ActionRef] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# Pure helpers (no network, no filesystem writes) -- unit-tested directly.
# --------------------------------------------------------------------------- #


def is_sha(ref: str) -> bool:
    """True if *ref* looks like a full 40-hex commit SHA."""
    return bool(_SHA_RE.match(ref))


def find_action_uses(text: str, filename: str = "<workflow>") -> list[ActionRef]:
    """Parse every published-action `uses:` reference in *text*."""
    refs: list[ActionRef] = []
    for idx, line in enumerate(text.splitlines(), start=1):
        m = USES_RE.match(line)
        if not m:
            continue
        refs.append(
            ActionRef(
                file=filename,
                lineno=idx,
                owner=m.group("owner"),
                repo=m.group("repo"),
                path=m.group("path") or "",
                ref=m.group("ref"),
                comment=m.group("comment"),
                raw_line=line,
            )
        )
    return refs


def _parse_github_url(url: str) -> Optional[tuple[str, str]]:
    """Return (owner, repo) if *url* points at a github.com repo, else None."""
    m = _GITHUB_URL_RE.match(url.strip())
    if not m:
        return None
    return m.group("owner"), m.group("repo")


def find_precommit_repos(text: str, filename: str = "<pre-commit>") -> list[PrecommitRef]:
    """Parse every GitHub-hosted hook `rev:` in a .pre-commit-config.yaml.

    Each ``rev:`` is paired with the nearest preceding ``- repo:`` URL. Non-
    GitHub repos (``repo: local``, ``repo: meta``, other hosts) are skipped.
    """
    refs: list[PrecommitRef] = []
    current: Optional[tuple[str, str]] = None
    for idx, line in enumerate(text.splitlines(), start=1):
        repo_m = PRECOMMIT_REPO_RE.match(line)
        if repo_m:
            current = _parse_github_url(repo_m.group("url"))
            continue
        rev_m = PRECOMMIT_REV_RE.match(line)
        if rev_m and current is not None:
            refs.append(
                PrecommitRef(
                    file=filename,
                    lineno=idx,
                    owner=current[0],
                    repo=current[1],
                    ref=rev_m.group("rev"),
                    comment=None,
                    raw_line=line,
                )
            )
            current = None  # one rev per repo block
    return refs


def parse_semver(tag: str) -> Optional[tuple[int, int, int]]:
    """Parse a lenient ``v1.2.3`` tag into a comparable tuple.

    Returns ``None`` for non-numeric tags and for pre-releases (``v1.2.3-rc1``),
    which we never want to auto-adopt.
    """
    m = _SEMVER_RE.match(tag.strip())
    if not m or m.group("pre"):
        return None
    major = int(m.group(1))
    minor = int(m.group(2) or 0)
    patch = int(m.group(3) or 0)
    return (major, minor, patch)


def pick_latest_tag(tags: Iterable[str]) -> Optional[str]:
    """Choose the highest stable semver tag from *tags* (releases fallback)."""
    best_tag: Optional[str] = None
    best_key: Optional[tuple[int, int, int]] = None
    for tag in tags:
        key = parse_semver(tag)
        if key is None:
            continue
        if best_key is None or key > best_key:
            best_key, best_tag = key, tag
    return best_tag


def is_upgrade(current: Optional[str], candidate: str) -> bool:
    """True if *candidate* is a strictly newer semver than *current*.

    Unknown/unparsable current versions are treated as "upgradeable" so a stale
    or missing comment does not block a refresh.
    """
    cand = parse_semver(candidate)
    if cand is None:
        return False
    cur = parse_semver(current) if current else None
    if cur is None:
        return True
    return cand > cur


def rewrite_line(ref: Ref, new_ref: str, new_version: str) -> str:
    """Rewrite *ref*'s line (delegates to the ref's own rewrite)."""
    return ref.rewrite(new_ref, new_version)


def plan_updates(
    refs: Iterable[ActionRef],
    resolutions: dict[str, Resolution],
) -> RunResult:
    """Plan action-pin rewrites: SHA-pinned actions bumped to the latest release."""
    result = RunResult()
    for ref in refs:
        if not ref.is_sha_pinned:
            result.unmanaged.append(ref)
            continue
        res = resolutions.get(ref.slug)
        if res is None:
            continue  # resolution failed/skipped; warning emitted elsewhere
        sha_changed = res.sha.lower() != ref.ref.lower()
        comment_changed = (ref.comment or "") != res.tag
        if not sha_changed and not comment_changed:
            continue
        # Never rewrite to an older release, even if the SHA differs (e.g. a
        # force-push to an existing tag). Refreshing a stale comment is allowed.
        if sha_changed and not is_upgrade(ref.comment, res.tag):
            continue
        result.updates.append(
            Update(
                ref=ref,
                new_ref=res.sha,
                new_version=res.tag,
                new_line=ref.rewrite(res.sha, res.tag),
            )
        )
    return result


def plan_precommit_updates(
    refs: Iterable[PrecommitRef],
    resolutions: dict[str, Resolution],
) -> list[Update]:
    """Plan pre-commit `rev:` rewrites: tag-pinned revs bumped to the latest tag.

    SHA-frozen revs are left untouched so the agent never unfreezes a project
    that deliberately pins hooks by commit.
    """
    updates: list[Update] = []
    for ref in refs:
        if ref.is_sha_pinned:
            continue  # leave frozen revs alone
        res = resolutions.get(ref.slug)
        if res is None:
            continue
        if res.tag == ref.ref:
            continue  # already latest
        # Upgrade-only when both parse as semver; adopt the latest tag when the
        # current rev is non-semver. Never adopt a non-semver "latest".
        if parse_semver(res.tag) is None:
            continue
        if not is_upgrade(ref.ref, res.tag):
            continue
        updates.append(
            Update(
                ref=ref,
                new_ref=res.tag,
                new_version=res.tag,
                new_line=ref.rewrite(res.tag, res.tag),
            )
        )
    return updates


def _from_label(ref: Ref) -> str:
    """How a pin's current version reads in the summary's 'From' column."""
    if ref.comment:
        return ref.comment
    if is_sha(ref.ref):
        return f"`{ref.ref[:12]}`"
    return ref.ref


def render_summary(result: RunResult) -> str:
    """Render a Markdown summary suitable for a PR body / step summary."""
    lines: list[str] = ["## GitHub Latest Agency Agent", ""]
    if result.updates:
        lines.append(f"Updated **{len(result.updates)}** pinned dependency(ies) to their latest release:")
        lines.append("")
        lines.append("| Kind | Dependency | From | To |")
        lines.append("| --- | --- | --- | --- |")
        for up in result.updates:
            kind = "action" if up.ref.kind == "action" else "pre-commit"
            to = f"{up.new_version} (`{up.new_ref[:12]}`)" if up.ref.kind == "action" else up.new_version
            lines.append(
                f"| {kind} | `{up.ref.slug}{up.ref.path}` | {_from_label(up.ref)} | {to} |"
            )
    else:
        lines.append("All managed GitHub pins are already at their latest release. :white_check_mark:")
    if result.unmanaged:
        slugs = sorted({f"`{r.slug}{r.path}@{r.ref}`" for r in result.unmanaged})
        lines += ["", f"<sub>Not managed (pin to a SHA to enable): {', '.join(slugs)}</sub>"]
    if result.warnings:
        lines += ["", "> [!NOTE]", "> Some dependencies could not be resolved:"]
        lines += [f"> - {w}" for w in result.warnings]
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- #
# IO layer (network + filesystem).
# --------------------------------------------------------------------------- #


def github_get(path: str, token: Optional[str], accept: str = "application/vnd.github+json") -> object:
    """GET a GitHub API resource and return the decoded JSON body."""
    url = path if path.startswith("http") else f"{GITHUB_API}{path}"
    req = urllib.request.Request(url, headers={"Accept": accept, "User-Agent": "agency-agent"})
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - fixed https host
        return json.loads(resp.read().decode("utf-8"))


def resolve_latest(owner: str, repo: str, token: Optional[str]) -> Resolution:
    """Resolve *owner/repo*'s latest stable release to a (tag, commit-SHA) pair.

    Uses the published "latest release" when available, otherwise the highest
    stable semver tag. The tag is then dereferenced to the commit it points at
    (annotated tags are followed by the commits endpoint).
    """
    tag: Optional[str] = None
    try:
        latest = github_get(f"/repos/{owner}/{repo}/releases/latest", token)
        if isinstance(latest, dict):
            tag = latest.get("tag_name")
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
    if not tag:
        tags = github_get(f"/repos/{owner}/{repo}/tags?per_page=100", token)
        names = [t.get("name", "") for t in tags] if isinstance(tags, list) else []
        tag = pick_latest_tag(names)
    if not tag:
        raise LookupError(f"no stable release or semver tag for {owner}/{repo}")
    commit = github_get(f"/repos/{owner}/{repo}/commits/{tag}", token)
    sha = commit.get("sha") if isinstance(commit, dict) else None
    if not sha:
        raise LookupError(f"could not resolve tag {tag} to a commit for {owner}/{repo}")
    return Resolution(tag=tag, sha=sha)


def discover_workflow_files(root: Path) -> list[Path]:
    wf_dir = root / ".github" / "workflows"
    if not wf_dir.is_dir():
        return []
    return sorted(p for p in wf_dir.iterdir() if p.suffix in (".yml", ".yaml") and p.is_file())


def discover_precommit_files(root: Path) -> list[Path]:
    return [p for p in (root / ".pre-commit-config.yaml", root / ".pre-commit-config.yml") if p.is_file()]


def _parse_ignore(values: Iterable[str]) -> set[str]:
    out: set[str] = set()
    for value in values:
        for part in value.replace(",", " ").split():
            if part.strip():
                out.add(part.strip())
    return out


def run(root: Path, token: Optional[str], ignore: set[str]) -> RunResult:
    """Discover, resolve, and plan updates for every managed pin under *root*."""
    action_refs: list[ActionRef] = []
    for path in discover_workflow_files(root):
        rel = str(path.relative_to(root))
        action_refs.extend(find_action_uses(path.read_text(encoding="utf-8"), rel))

    precommit_refs: list[PrecommitRef] = []
    for path in discover_precommit_files(root):
        rel = str(path.relative_to(root))
        precommit_refs.extend(find_precommit_repos(path.read_text(encoding="utf-8"), rel))

    # Resolve each distinct repo once, across both sources.
    slugs: set[str] = set()
    for ref in action_refs:
        if ref.is_sha_pinned and ref.slug not in ignore:
            slugs.add(ref.slug)
    for ref in precommit_refs:
        if not ref.is_sha_pinned and ref.slug not in ignore:
            slugs.add(ref.slug)

    resolutions: dict[str, Resolution] = {}
    warnings: list[str] = []
    for slug in sorted(slugs):
        owner, repo = slug.split("/", 1)
        try:
            resolutions[slug] = resolve_latest(owner, repo, token)
        except (urllib.error.URLError, LookupError, ValueError, json.JSONDecodeError) as exc:
            warnings.append(f"{slug}: {exc}")

    result = plan_updates(action_refs, resolutions)
    result.updates.extend(plan_precommit_updates(precommit_refs, resolutions))
    result.warnings = warnings
    return result


def apply_updates(root: Path, result: RunResult) -> None:
    """Write planned line rewrites back to disk, grouped per file."""
    by_file: dict[str, list[Update]] = {}
    for up in result.updates:
        by_file.setdefault(up.ref.file, []).append(up)
    for rel, updates in by_file.items():
        path = root / rel
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        for up in updates:
            i = up.ref.lineno - 1
            newline = "\n" if lines[i].endswith("\n") else ""
            lines[i] = up.new_line + newline
        path.write_text("".join(lines), encoding="utf-8")


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", default=".", help="Repository root to scan (default: cwd).")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Report only; do not write. Exit 1 if updates are available.",
    )
    parser.add_argument(
        "--ignore",
        action="append",
        default=[],
        metavar="owner/repo",
        help="Repo to skip (repeatable; also reads AGENCY_AGENT_IGNORE).",
    )
    parser.add_argument("--summary-file", help="Write a Markdown summary to this path.")
    args = parser.parse_args(argv)

    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    ignore = _parse_ignore(list(args.ignore) + [os.environ.get("AGENCY_AGENT_IGNORE", "")])
    root = Path(args.root).resolve()

    result = run(root, token, ignore)

    summary = render_summary(result)
    print(summary, end="")
    if args.summary_file:
        Path(args.summary_file).write_text(summary, encoding="utf-8")

    for warning in result.warnings:
        print(f"::warning::agency-agent could not resolve {warning}", file=sys.stderr)

    if args.check:
        return 1 if result.updates else 0

    if result.updates:
        apply_updates(root, result)
        print(f"agency-agent: rewrote {len(result.updates)} pin(s).", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
