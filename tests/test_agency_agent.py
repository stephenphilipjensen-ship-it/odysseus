"""Unit tests for scripts/agency_agent.py (the GitHub Latest Agency Agent).

These cover the pure, network-free core: discovering `uses:` refs, choosing the
latest tag, planning rewrites, and applying them to files. The IO layer
(``github_get`` / ``resolve_latest``) is not exercised here -- it only wires the
tested helpers to the GitHub API.
"""
import importlib.util
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = ROOT / "scripts" / "agency_agent.py"


def load_module():
    spec = importlib.util.spec_from_file_location("agency_agent", SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


agency = load_module()

SHA_OLD = "9c091bb21b7c1c1d1991bb908d89e4e9dddfe3e0"
SHA_NEW = "1111111111111111111111111111111111111111"


def test_is_sha_distinguishes_shas_from_tags():
    assert agency.is_sha(SHA_OLD)
    assert not agency.is_sha("v7.0.0")
    assert not agency.is_sha("main")
    assert not agency.is_sha(SHA_OLD.upper())  # SHAs are lowercase hex


def test_find_action_uses_parses_sha_pin_with_comment():
    text = f"      - uses: actions/checkout@{SHA_OLD}  # v7.0.0\n"
    (ref,) = agency.find_action_uses(text, "ci.yml")
    assert ref.slug == "actions/checkout"
    assert ref.path == ""
    assert ref.ref == SHA_OLD
    assert ref.comment == "v7.0.0"
    assert ref.lineno == 1
    assert ref.is_sha_pinned


def test_find_action_uses_handles_subpath_and_tag_pins():
    text = (
        f"        uses: github/codeql-action/upload-sarif@{SHA_OLD}  # v3.1.0\n"
        "        uses: actions/setup-node@v4\n"
    )
    refs = agency.find_action_uses(text)
    assert refs[0].slug == "github/codeql-action"
    assert refs[0].path == "/upload-sarif"
    assert refs[1].ref == "v4"
    assert not refs[1].is_sha_pinned


def test_find_action_uses_ignores_local_and_docker_actions():
    text = (
        "      - uses: ./.github/actions/local\n"
        "      - uses: docker://alpine:3.20\n"
        "        run: echo uses: not/an-action@v1\n"  # not a `uses:` key
    )
    assert agency.find_action_uses(text) == []


def test_parse_semver_and_pre_release_handling():
    assert agency.parse_semver("v1.2.3") == (1, 2, 3)
    assert agency.parse_semver("2") == (2, 0, 0)
    assert agency.parse_semver("v1.2.3-rc1") is None  # pre-releases excluded
    assert agency.parse_semver("nightly") is None


def test_pick_latest_tag_ignores_prereleases_and_junk():
    tags = ["v1.0.0", "v2.3.1", "v2.4.0-rc1", "latest", "v2.2.9"]
    assert agency.pick_latest_tag(tags) == "v2.3.1"


def test_is_upgrade_only_moves_forward():
    assert agency.is_upgrade("v7.0.0", "v7.1.0")
    assert not agency.is_upgrade("v7.1.0", "v7.0.0")
    assert not agency.is_upgrade("v7.0.0", "v7.0.0")
    assert agency.is_upgrade(None, "v1.0.0")  # missing comment -> refreshable


def test_rewrite_line_preserves_indent_dash_and_slug():
    (ref,) = agency.find_action_uses(f"      - uses: actions/checkout@{SHA_OLD}  # v7.0.0")
    out = agency.rewrite_line(ref, SHA_NEW, "v8.0.0")
    assert out == f"      - uses: actions/checkout@{SHA_NEW}  # v8.0.0"


def test_plan_updates_upgrades_sha_pin():
    (ref,) = agency.find_action_uses(f"  - uses: actions/checkout@{SHA_OLD}  # v7.0.0")
    resolutions = {"actions/checkout": agency.Resolution(tag="v8.0.0", sha=SHA_NEW)}
    result = agency.plan_updates([ref], resolutions)
    assert len(result.updates) == 1
    assert result.updates[0].new_ref == SHA_NEW
    assert result.updates[0].new_version == "v8.0.0"


def test_plan_updates_skips_when_already_latest():
    (ref,) = agency.find_action_uses(f"  - uses: actions/checkout@{SHA_OLD}  # v7.0.0")
    resolutions = {"actions/checkout": agency.Resolution(tag="v7.0.0", sha=SHA_OLD)}
    result = agency.plan_updates([ref], resolutions)
    assert result.updates == []


def test_plan_updates_never_downgrades_even_if_sha_differs():
    (ref,) = agency.find_action_uses(f"  - uses: actions/checkout@{SHA_OLD}  # v7.5.0")
    # Resolver reports an older tag pointing at a different SHA (e.g. a re-tag).
    resolutions = {"actions/checkout": agency.Resolution(tag="v7.0.0", sha=SHA_NEW)}
    result = agency.plan_updates([ref], resolutions)
    assert result.updates == []


def test_plan_updates_reports_tag_pins_as_unmanaged():
    (ref,) = agency.find_action_uses("  - uses: actions/setup-node@v4")
    result = agency.plan_updates([ref], {})
    assert result.updates == []
    assert result.unmanaged == [ref]


def test_discover_and_apply_updates_end_to_end(tmp_path):
    wf_dir = tmp_path / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    wf = wf_dir / "ci.yml"
    wf.write_text(
        "jobs:\n"
        "  build:\n"
        f"    steps:\n      - uses: actions/checkout@{SHA_OLD}  # v7.0.0\n",
        encoding="utf-8",
    )

    files = agency.discover_workflow_files(tmp_path)
    assert files == [wf]

    # apply_updates() resolves ref.file against root, so parse with the same
    # root-relative path that run() records.
    rel = str(wf.relative_to(tmp_path))
    refs = agency.find_action_uses(wf.read_text(encoding="utf-8"), rel)
    result = agency.plan_updates(
        refs, {"actions/checkout": agency.Resolution(tag="v8.0.0", sha=SHA_NEW)}
    )
    assert result.updates and result.updates[0].ref.file == rel
    agency.apply_updates(tmp_path, result)

    updated = wf.read_text(encoding="utf-8")
    assert f"actions/checkout@{SHA_NEW}  # v8.0.0" in updated
    assert SHA_OLD not in updated


def test_render_summary_lists_updates_and_unmanaged():
    (managed,) = agency.find_action_uses(f"  - uses: actions/checkout@{SHA_OLD}  # v7.0.0")
    (tagpin,) = agency.find_action_uses("  - uses: actions/setup-node@v4")
    result = agency.plan_updates(
        [managed, tagpin],
        {"actions/checkout": agency.Resolution(tag="v8.0.0", sha=SHA_NEW)},
    )
    summary = agency.render_summary(result)
    assert "actions/checkout" in summary
    assert "v8.0.0" in summary
    assert "actions/setup-node@v4" in summary  # listed as unmanaged


def test_parse_ignore_accepts_commas_and_spaces():
    assert agency._parse_ignore(["a/b, c/d", "e/f"]) == {"a/b", "c/d", "e/f"}
    assert agency._parse_ignore([""]) == set()


# --------------------------------------------------------------------------- #
# pre-commit (.pre-commit-config.yaml) support
# --------------------------------------------------------------------------- #

PRECOMMIT = (
    "repos:\n"
    "  - repo: https://github.com/psf/black\n"
    "    rev: 24.4.2\n"
    "    hooks:\n"
    "      - id: black\n"
    "  - repo: https://github.com/pre-commit/pre-commit-hooks\n"
    "    rev: v4.6.0\n"
    "    hooks:\n"
    "      - id: end-of-file-fixer\n"
    "  - repo: local\n"
    "    hooks:\n"
    "      - id: mypy\n"
)


def test_find_precommit_repos_pairs_rev_with_github_repo():
    refs = agency.find_precommit_repos(PRECOMMIT, ".pre-commit-config.yaml")
    assert [r.slug for r in refs] == ["psf/black", "pre-commit/pre-commit-hooks"]
    assert refs[0].ref == "24.4.2"
    assert refs[1].ref == "v4.6.0"
    assert refs[0].lineno == 3  # the `rev:` line, not the `repo:` line
    assert all(r.kind == "precommit" for r in refs)


def test_find_precommit_repos_skips_local_and_non_github():
    text = (
        "repos:\n"
        "  - repo: local\n"
        "    hooks: []\n"
        "    rev: 1.0.0\n"  # local repo -> not paired
        "  - repo: https://gitlab.com/owner/proj\n"
        "    rev: v2.0.0\n"  # non-github host -> skipped
    )
    assert agency.find_precommit_repos(text) == []


def test_find_precommit_repos_strips_dot_git_suffix():
    text = "  - repo: https://github.com/owner/proj.git\n    rev: v1.2.3\n"
    (ref,) = agency.find_precommit_repos(text)
    assert ref.slug == "owner/proj"
    assert ref.repo == "proj"


def test_precommit_rewrite_preserves_indent_and_comment():
    text = "    rev: v4.6.0  # keep me\n"
    (ref,) = agency.find_precommit_repos(
        "  - repo: https://github.com/a/b\n" + text
    )
    out = ref.rewrite("v4.7.0", "v4.7.0")
    assert out == "    rev: v4.7.0  # keep me"


def test_plan_precommit_updates_bumps_tag_to_latest():
    refs = agency.find_precommit_repos(PRECOMMIT)
    resolutions = {
        "psf/black": agency.Resolution(tag="24.10.0", sha=SHA_NEW),
        "pre-commit/pre-commit-hooks": agency.Resolution(tag="v5.0.0", sha=SHA_NEW),
    }
    updates = agency.plan_precommit_updates(refs, resolutions)
    bumped = {u.ref.slug: u.new_ref for u in updates}
    assert bumped == {"psf/black": "24.10.0", "pre-commit/pre-commit-hooks": "v5.0.0"}


def test_plan_precommit_updates_skips_when_current_and_downgrade():
    refs = agency.find_precommit_repos(PRECOMMIT)
    resolutions = {
        "psf/black": agency.Resolution(tag="24.4.2", sha=SHA_NEW),  # already latest
        "pre-commit/pre-commit-hooks": agency.Resolution(tag="v4.0.0", sha=SHA_NEW),  # older
    }
    assert agency.plan_precommit_updates(refs, resolutions) == []


def test_plan_precommit_updates_leaves_sha_frozen_revs_alone():
    text = f"  - repo: https://github.com/a/b\n    rev: {SHA_OLD}\n"
    refs = agency.find_precommit_repos(text)
    resolutions = {"a/b": agency.Resolution(tag="v9.9.9", sha=SHA_NEW)}
    assert agency.plan_precommit_updates(refs, resolutions) == []


def test_discover_precommit_files(tmp_path):
    assert agency.discover_precommit_files(tmp_path) == []
    cfg = tmp_path / ".pre-commit-config.yaml"
    cfg.write_text(PRECOMMIT, encoding="utf-8")
    assert agency.discover_precommit_files(tmp_path) == [cfg]


def test_apply_updates_rewrites_precommit_file(tmp_path):
    cfg = tmp_path / ".pre-commit-config.yaml"
    cfg.write_text(PRECOMMIT, encoding="utf-8")
    rel = str(cfg.relative_to(tmp_path))
    refs = agency.find_precommit_repos(cfg.read_text(encoding="utf-8"), rel)
    result = agency.RunResult()
    result.updates = agency.plan_precommit_updates(
        refs, {"psf/black": agency.Resolution(tag="24.10.0", sha=SHA_NEW)}
    )
    agency.apply_updates(tmp_path, result)
    updated = cfg.read_text(encoding="utf-8")
    assert "rev: 24.10.0" in updated
    assert "rev: v4.6.0" in updated  # untouched hook stays put


def test_render_summary_labels_action_and_precommit_kinds():
    (action,) = agency.find_action_uses(f"  - uses: actions/checkout@{SHA_OLD}  # v7.0.0")
    (hook,) = agency.find_precommit_repos(
        "  - repo: https://github.com/psf/black\n    rev: 24.4.2\n"
    )
    result = agency.RunResult()
    result.updates = agency.plan_updates(
        [action], {"actions/checkout": agency.Resolution(tag="v8.0.0", sha=SHA_NEW)}
    ).updates + agency.plan_precommit_updates(
        [hook], {"psf/black": agency.Resolution(tag="24.10.0", sha=SHA_NEW)}
    )
    summary = agency.render_summary(result)
    assert "action" in summary and "pre-commit" in summary
    assert "psf/black" in summary and "24.10.0" in summary
