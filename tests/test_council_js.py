"""Pin the pure council helpers in compare/councilCore.js — prompt building,
vote parsing, and tallying. Driven through `node --input-type=module` like
tests/test_compare_js.py; councilCore.js is deliberately DOM-free so the
judging logic stays testable without a browser. Skips when node is missing.
"""

import json
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
_HAS_NODE = shutil.which("node") is not None


@pytest.fixture(scope="module")
def node_available():
    if not _HAS_NODE:
        pytest.skip("node binary not on PATH")


def _run_node(script: str) -> dict:
    res = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        cwd=_REPO,
        capture_output=True,
        timeout=15,
        text=True,
    )
    if res.returncode != 0:
        raise AssertionError(f"node failed:\n{res.stderr}")
    out_lines = [ln for ln in res.stdout.splitlines() if ln.strip()]
    if not out_lines:
        raise AssertionError("node produced no stdout")
    return json.loads(out_lines[-1])


# ── labels ─────────────────────────────────────────────────────────


def test_council_labels_match_compare_slots(node_available):
    """Judge labels must match compare's pane titles — letters in parallel
    mode ('Model A'), numbers in sequential mode ('Model 1') — or the user
    can't map votes to panes."""
    script = textwrap.dedent("""
        const { councilLabel } = await import('./static/js/compare/councilCore.js');
        console.log(JSON.stringify({
          parallel: [0, 1, 2].map(i => councilLabel(i, true)),
          sequential: [0, 1, 2].map(i => councilLabel(i, false)),
        }));
    """)
    out = _run_node(script)
    assert out == {"parallel": ["A", "B", "C"], "sequential": ["1", "2", "3"]}


# ── judge prompt ───────────────────────────────────────────────────


def test_judge_prompt_marks_self_and_excludes_it_from_options(node_available):
    """The prompt must contain every answer, tag the judge's own answer, and
    offer only the OTHER labels as vote options — a self-vote instruction
    would let every judge pick itself."""
    script = textwrap.dedent("""
        const { buildJudgePrompt } = await import('./static/js/compare/councilCore.js');
        const answers = [
          { label: 'A', text: 'alpha answer' },
          { label: 'B', text: 'beta answer' },
          { label: 'C', text: 'gamma answer' },
        ];
        const p = buildJudgePrompt('What is the answer?', answers, 'B');
        console.log(JSON.stringify({
          has_question: p.includes('What is the answer?'),
          has_all: ['alpha answer', 'beta answer', 'gamma answer'].every(t => p.includes(t)),
          self_tagged: p.includes('ANSWER B (your own answer)'),
          others_tagged: !p.includes('ANSWER A (your own answer)'),
          options_line: p.includes('where X is one of: A, C.'),
        }));
    """)
    out = _run_node(script)
    assert out == {
        "has_question": True,
        "has_all": True,
        "self_tagged": True,
        "others_tagged": True,
        "options_line": True,
    }


def test_judge_prompt_truncates_long_answers(node_available):
    """Every judge's prompt embeds ALL answers, so unbounded answers would
    blow small local-model context windows. Pin the cap + marker."""
    script = textwrap.dedent("""
        const { buildJudgePrompt, truncateAnswer, COUNCIL_ANSWER_CHAR_LIMIT } =
          await import('./static/js/compare/councilCore.js');
        const long = 'x'.repeat(COUNCIL_ANSWER_CHAR_LIMIT + 500);
        const t = truncateAnswer(long);
        const p = buildJudgePrompt('q', [
          { label: 'A', text: long },
          { label: 'B', text: 'short' },
          { label: 'C', text: 'short' },
        ], 'B');
        console.log(JSON.stringify({
          truncated_len_ok: t.length < long.length,
          marker: t.includes('[... answer truncated for length]'),
          prompt_truncates: p.includes('[... answer truncated for length]'),
          short_untouched: truncateAnswer('short') === 'short',
        }));
    """)
    out = _run_node(script)
    assert out == {
        "truncated_len_ok": True,
        "marker": True,
        "prompt_truncates": True,
        "short_untouched": True,
    }


# ── vote parsing ───────────────────────────────────────────────────


def test_parse_vote_formats(node_available):
    """Models phrase votes loosely — 'VOTE: B', 'vote for b', 'VOTE: ANSWER C',
    markdown-wrapped, digits in sequential mode. Self-votes and unknown labels
    are abstentions; the LAST valid vote wins (models change their minds while
    reasoning)."""
    script = textwrap.dedent("""
        const { parseCouncilVote } = await import('./static/js/compare/councilCore.js');
        const L = ['A', 'B', 'C'];
        console.log(JSON.stringify({
          plain: parseCouncilVote('Reasoning...\\nVOTE: B', L, 'A'),
          lowercase_for: parseCouncilVote('I vote for b', L, 'A'),
          answer_form: parseCouncilVote('VOTE: ANSWER C', L, 'A'),
          markdown: parseCouncilVote('**VOTE: C**', L, 'A'),
          digits: parseCouncilVote('VOTE: 2', ['1', '2', '3'], '1'),
          last_wins: parseCouncilVote('VOTE: B ... on reflection VOTE: C', L, 'A'),
          self_vote: parseCouncilVote('VOTE: A', L, 'A'),
          self_then_valid: parseCouncilVote('VOTE: A no wait VOTE: C', L, 'A'),
          unknown: parseCouncilVote('VOTE: Z', L, 'A'),
          missing: parseCouncilVote('great answers all around', L, 'A'),
          empty: parseCouncilVote('', L, 'A'),
        }));
    """)
    out = _run_node(script)
    assert out == {
        "plain": "B",
        "lowercase_for": "B",
        "answer_form": "C",
        "markdown": "C",
        "digits": "2",
        "last_wins": "C",
        "self_vote": None,
        "self_then_valid": "C",
        "unknown": None,
        "missing": None,
        "empty": None,
    }


# ── tallying ───────────────────────────────────────────────────────


def test_tally_winner_tie_and_abstain(node_available):
    """winnerIdx semantics: winning pane index, -1 for a tie between leaders,
    null when nobody cast a valid vote. Defensive: self-votes and out-of-range
    votes in the verdict list must not count."""
    script = textwrap.dedent("""
        const { tallyCouncilVotes } = await import('./static/js/compare/councilCore.js');
        const win = tallyCouncilVotes(
          [{judge: 0, vote: 1}, {judge: 1, vote: 2}, {judge: 2, vote: 1}], 3);
        const tie = tallyCouncilVotes(
          [{judge: 0, vote: 1}, {judge: 1, vote: 0}, {judge: 2, vote: null}], 3);
        const abstain = tallyCouncilVotes(
          [{judge: 0, vote: null}, {judge: 1, vote: null}], 3);
        const defensive = tallyCouncilVotes(
          [{judge: 0, vote: 0}, {judge: 1, vote: 9}, {judge: 2, vote: 1}], 3);
        console.log(JSON.stringify({
          win: { idx: win.winnerIdx, counts: win.counts, top: win.top },
          tie_idx: tie.winnerIdx,
          abstain_idx: abstain.winnerIdx,
          defensive: { idx: defensive.winnerIdx, counts: defensive.counts },
        }));
    """)
    out = _run_node(script)
    assert out["win"] == {"idx": 1, "counts": [0, 2, 1], "top": 2}
    assert out["tie_idx"] == -1
    assert out["abstain_idx"] is None
    # Self-vote (judge 0 -> pane 0) and out-of-range (9) are discarded; only
    # judge 2's vote for pane 1 counts.
    assert out["defensive"] == {"idx": 1, "counts": [0, 1, 0]}
