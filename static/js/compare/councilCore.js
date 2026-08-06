// compare/councilCore.js — pure council helpers (no DOM, no fetch)
//
// The council is a judging round layered on compare mode: once every pane
// has answered, each model reviews the anonymized answers and votes for the
// best one (never its own). These helpers build the judge prompt, parse a
// vote out of free-form model output, and tally the verdict. Kept free of
// browser globals so tests/test_council_js.py can drive them under plain
// `node --input-type=module` (same convention as state.js/icons.js).

// A council of 2 is degenerate — each judge may not vote for itself, so
// every round is a forced 1-1 tie. Three finished answers is the minimum.
export const COUNCIL_MIN = 3;

// Every judge's prompt embeds ALL answers, so N answers cost N x limit
// context per judge. Cap each answer so councils stay usable on small local
// models (the roadmap targets 4k/8k context windows).
export const COUNCIL_ANSWER_CHAR_LIMIT = 4000;

/** Pane label for index i, matching compare's slot naming: letters in
 *  parallel mode (A, B, C...), numbers in sequential mode (1, 2, 3...). */
export function councilLabel(i, parallel) {
  return parallel ? String.fromCharCode(65 + i) : String(i + 1);
}

/** Truncate an answer for prompt embedding. */
export function truncateAnswer(text, limit = COUNCIL_ANSWER_CHAR_LIMIT) {
  const t = String(text || '');
  if (t.length <= limit) return t;
  return t.slice(0, limit) + '\n[... answer truncated for length]';
}

/**
 * Build the deliberation prompt for one judge.
 * `answers` is [{label, text}] in pane order (finished answers only) and
 * includes the judge's own answer, labelled so it can't vote for itself.
 */
export function buildJudgePrompt(question, answers, selfLabel) {
  const others = answers.filter(a => a.label !== selfLabel).map(a => a.label);
  const blocks = answers.map(a => {
    const tag = a.label === selfLabel ? ' (your own answer)' : '';
    return '--- ANSWER ' + a.label + tag + ' ---\n' + truncateAnswer(a.text);
  }).join('\n\n');
  return (
    'You are council member ' + selfLabel + ' on a council of ' + answers.length +
    ' AI models. Every member answered the same question independently. Judge all' +
    ' answers on correctness, completeness, and clarity, then vote for the single' +
    ' best answer. You cannot vote for your own answer.\n\n' +
    'The question was:\n' + question + '\n\n' +
    blocks + '\n\n' +
    'Explain your choice in 2-3 sentences, then end your reply with the vote on' +
    ' its own final line in exactly this format:\nVOTE: X\n' +
    'where X is one of: ' + others.join(', ') + '.'
  );
}

/**
 * Parse a judge's vote out of its free-form reply. Returns the voted label,
 * or null when no valid vote is found — self-votes and unknown labels count
 * as abstentions. The LAST valid "VOTE: X" wins, so a model that changes its
 * mind while reasoning is scored on its final line.
 */
export function parseCouncilVote(text, allowedLabels, selfLabel) {
  const re = /\bVOTE\s*[:=\-]?\s*(?:FOR\s+)?(?:ANSWER\s+)?([A-Za-z0-9]+)\b/gi;
  const self = String(selfLabel).toUpperCase();
  let vote = null;
  let m;
  while ((m = re.exec(String(text || ''))) !== null) {
    const label = m[1].toUpperCase();
    if (label === self) continue;
    const match = allowedLabels.find(l => String(l).toUpperCase() === label);
    if (match !== undefined) vote = match;
  }
  return vote;
}

/**
 * Tally the verdict. `verdicts` is [{judge, vote}] where both are pane
 * indices (vote null = abstained). Returns {counts, winnerIdx, top}:
 * winnerIdx is the winning pane index, -1 for a tie between leaders, or
 * null when nobody cast a valid vote.
 */
export function tallyCouncilVotes(verdicts, paneCount) {
  const counts = new Array(paneCount).fill(0);
  let cast = 0;
  for (const v of verdicts) {
    if (v && typeof v.vote === 'number' && v.vote >= 0 && v.vote < paneCount && v.vote !== v.judge) {
      counts[v.vote]++;
      cast++;
    }
  }
  if (cast === 0) return { counts, winnerIdx: null, top: 0 };
  const top = Math.max.apply(null, counts);
  const leaders = [];
  counts.forEach((c, i) => { if (c === top) leaders.push(i); });
  return { counts, winnerIdx: leaders.length === 1 ? leaders[0] : -1, top };
}
