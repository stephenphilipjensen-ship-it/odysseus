// compare/council.js — "Ask the Council": the compare-mode models judge each
// other's answers and vote for the best one.
//
// Runs entirely on top of compare's existing machinery: each judge streams
// its verdict through its own [CMP] session via /api/chat_stream, the vote
// is applied through vote.js's handleVote (reveal, crown, confetti), and the
// outcome is recorded to /api/council/record. Pure prompt/parse/tally logic
// lives in councilCore.js so it stays node-testable.
import state from './state.js';
import { handleVote } from './vote.js';
import { _modelDisplayNames } from './models.js';
import { VOTES_STORAGE_KEY, VOTES_MAX } from './icons.js';
import {
  COUNCIL_MIN, councilLabel, buildJudgePrompt, parseCouncilVote, tallyCouncilVotes,
} from './councilCore.js';
import Storage from '../storage.js';
import uiModule from '../ui.js';
import spinnerModule from '../spinner.js';
import markdownModule from '../markdown.js';

var escapeHtml = uiModule.esc;

// ── Lazy-registered functions from index.js (avoids circular imports) ──
let _setSendBtn = null;
let _buildVoteBar = null;

/** Register external functions that live in index.js/vote.js. */
function registerCouncilActions({ setSendBtn, buildVoteBar }) {
  _setSendBtn = setSendBtn;
  _buildVoteBar = buildVoteBar;
}

/** Header-button styling used by the compare header cluster. */
const _HEADER_BTNS = '#compare-shuffle-btn, #compare-check-btn, #compare-add-btn';

function _setHeaderBtnsDisabled(disabled) {
  document.querySelectorAll(_HEADER_BTNS).forEach(b => {
    b.disabled = disabled;
    b.style.opacity = disabled ? '0.25' : '0.7';
    b.style.pointerEvents = disabled ? 'none' : '';
  });
}

/** Stream one judge's deliberation into `bodyEl` over the pane's session.
 *  Returns {text, aborted, error}. */
async function _streamJudge(paneIdx, message, bodyEl, hist, spinner) {
  const ac = new AbortController();
  state._abortControllers[paneIdx] = ac;

  let timedOut = false;
  const timeoutSecs = state._timeout || 300;
  // Idle timeout, like stream.js — abort only when no data arrives for a while.
  let timeoutId = setTimeout(() => { timedOut = true; ac.abort(); }, timeoutSecs * 1000);
  const _resetIdle = () => {
    clearTimeout(timeoutId);
    timeoutId = setTimeout(() => { timedOut = true; ac.abort(); }, timeoutSecs * 1000);
  };

  const paneEl = document.querySelector(`.compare-pane[data-pane="${paneIdx}"]`);
  const stopBtn = paneEl && paneEl.querySelector('.pane-stop-btn');
  if (stopBtn) stopBtn.style.display = '';

  let accumulated = '';
  const _render = () => {
    if (markdownModule && accumulated.trim()) {
      bodyEl.innerHTML = markdownModule.processWithThinking(
        markdownModule.squashOutsideCode(accumulated)
      );
    } else {
      bodyEl.textContent = accumulated;
    }
    if (hist) hist.scrollTop = hist.scrollHeight;
  };

  try {
    const fd = new FormData();
    fd.append('message', message);
    fd.append('session', state._paneSessionIds[paneIdx]);
    // Judging is pure chat regardless of the compare mode — no tools, no RAG.
    fd.append('mode', 'chat');
    fd.append('use_rag', 'false');
    fd.append('no_documents', 'true');
    fd.append('no_memory', 'true');
    fd.append('compare_mode', 'true');
    const incognitoChk = document.getElementById('incognito-toggle');
    if (incognitoChk && incognitoChk.checked) fd.append('incognito', 'true');

    const response = await fetch(`${state.API_BASE}/api/chat_stream`, {
      method: 'POST', body: fd, signal: ac.signal,
    });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);

    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    let first = true;
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      _resetIdle();
      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split('\n');
      buffer = lines.pop() || '';
      for (const line of lines) {
        if (!line.startsWith('data: ')) continue;
        const data = line.slice(6);
        if (data === '[DONE]') break;
        try {
          const json = JSON.parse(data);
          if (json.delta) {
            if (first) { first = false; if (spinner) spinner.destroy(); bodyEl.innerHTML = ''; }
            accumulated += json.delta;
            // Verdicts are short — per-delta render is fine (same as synth).
            _render();
          }
        } catch (_) {}
      }
    }
    if (window.hljs) bodyEl.querySelectorAll('pre code:not(.hljs)').forEach(b => window.hljs.highlightElement(b));
    return { text: accumulated, aborted: false, error: null };
  } catch (error) {
    if (error.name === 'AbortError') {
      if (timedOut) {
        bodyEl.innerHTML = '<div style="color:#ff9800;font-size:0.85em;font-style:italic;">Deliberation timed out after ' + timeoutSecs + 's</div>';
        return { text: accumulated, aborted: false, error: 'timeout' };
      }
      bodyEl.innerHTML = '<div style="color:#f0ad4e;font-size:0.9em;">Cancelled.</div>';
      return { text: accumulated, aborted: true, error: null };
    }
    console.error('Council judge stream error:', error);
    bodyEl.innerHTML = '<span style="color:var(--color-error);">Error: ' + escapeHtml(error.message) + '</span>';
    return { text: accumulated, aborted: false, error: error.message };
  } finally {
    clearTimeout(timeoutId);
    if (spinner) { try { spinner.destroy(); } catch (_) {} }
    state._abortControllers[paneIdx] = null;
    if (stopBtn) stopBtn.style.display = 'none';
  }
}

/** Show (or replace) the verdict banner at the top of the vote bar. */
function _showVerdictBanner(children, split) {
  const bar = document.getElementById('compare-vote-bar');
  if (!bar) return;
  bar.classList.remove('hidden');
  const prev = bar.querySelector('.council-verdict-banner');
  if (prev) prev.remove();
  const banner = document.createElement('div');
  banner.className = 'council-verdict-banner' + (split ? ' split' : '');
  banner.innerHTML = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="flex-shrink:0;"><path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/></svg>';
  children.forEach(c => banner.appendChild(c));
  bar.insertBefore(banner, bar.firstChild);
}

function _bannerText(text) {
  const span = document.createElement('span');
  span.textContent = text;
  return span;
}

function _bannerStrong(text) {
  const strong = document.createElement('strong');
  strong.textContent = text;
  return strong;
}

/** Persist the verdict: localStorage (scoreboard) + fire-and-forget backend. */
function _saveCouncilRecord(verdicts, winnerIdx, displayNames) {
  const winner = winnerIdx === -1 ? 'tie' : displayNames[winnerIdx];

  const record = {
    models: displayNames,
    winner: winner,
    prompt: state._lastPrompt,
    blind: state._blindMode,
    mode: state._compareMode || 'chat',
    by: 'council',
    votes: verdicts.map(v => ({ judge: v.judge, vote: v.vote })),
    timestamp: Date.now(),
  };
  const votes = Storage.getJSON(VOTES_STORAGE_KEY, []);
  votes.push(record);
  if (votes.length > VOTES_MAX) votes.splice(0, votes.length - VOTES_MAX);
  Storage.setJSON(VOTES_STORAGE_KEY, votes);

  // Backend record carries the per-judge votes in pane order.
  const votesByPane = new Array(displayNames.length).fill(null);
  verdicts.forEach(v => { if (v.vote != null) votesByPane[v.judge] = v.vote; });
  try {
    fetch(`${state.API_BASE}/api/council/record`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        prompt: state._lastPrompt,
        members: displayNames,
        votes: votesByPane,
        winner: winner,
        is_blind: state._blindMode,
      }),
    }).catch(() => {});
  } catch (_) {}
}

/**
 * Run the council: every pane with a finished answer judges the anonymized
 * answers over its own session, votes are tallied, and the verdict is applied
 * through the standard vote path (reveal + crown + confetti).
 */
async function runCouncil() {
  if (!state.isActive || state._voted || state._councilRunning) return;
  if (state._streaming) {
    if (uiModule) uiModule.showToast('Wait for all answers to finish');
    return;
  }
  if (!state._lastPrompt) return;

  const n = state._selectedModels.length;
  const participants = [];
  for (let i = 0; i < n; i++) {
    if (state._paneSessionIds[i] && String(state._paneResponses[i] || '').trim()) {
      participants.push(i);
    }
  }
  if (participants.length < COUNCIL_MIN) {
    if (uiModule) uiModule.showError('The council needs at least ' + COUNCIL_MIN + ' finished answers');
    return;
  }

  state._councilRunning = true;
  state._streaming = true;  // submit button becomes Stop; stopAll() aborts the judges
  if (_setSendBtn) _setSendBtn('stop');
  _setHeaderBtnsDisabled(true);
  const councilBtn = document.getElementById('compare-council-btn');
  if (councilBtn) { councilBtn.disabled = true; councilBtn.style.opacity = '0.4'; }

  const displayNames = _modelDisplayNames(state._selectedModels);
  const answers = participants.map(i => ({
    label: councilLabel(i, state._parallel),
    text: state._paneResponses[i],
  }));
  const allowed = answers.map(a => a.label);
  let cancelled = false;

  const judgeOne = async (i) => {
    const selfLabel = councilLabel(i, state._parallel);
    const prompt = buildJudgePrompt(state._lastPrompt, answers, selfLabel);

    const hist = document.getElementById('cmp-history-' + i);
    const msg = document.createElement('div');
    msg.className = 'msg msg-ai council-verdict';
    msg.innerHTML = '<div class="role">Verdict</div><div class="body"></div>';
    const body = msg.querySelector('.body');
    let spinner = null;
    if (spinnerModule) {
      spinner = spinnerModule.create('Deliberating...', 'right');
      body.appendChild(spinner.createElement());
      spinner.start();
    }
    if (hist) { hist.appendChild(msg); hist.scrollTop = hist.scrollHeight; }

    const res = await _streamJudge(i, prompt, body, hist, spinner);
    if (res.aborted) { cancelled = true; return { judge: i, vote: null }; }

    const votedLabel = res.error ? null : parseCouncilVote(res.text, allowed, selfLabel);
    const votePane = votedLabel == null ? null : participants[allowed.indexOf(votedLabel)];

    // Stamp how this judge voted under its verdict.
    const footer = document.createElement('div');
    footer.className = 'msg-footer';
    const span = document.createElement('span');
    span.className = 'response-metrics council-vote-badge';
    span.textContent = votePane != null
      ? 'Voted ' + (state._blindMode ? votedLabel : displayNames[votePane])
      : 'Abstained';
    footer.appendChild(span);
    msg.appendChild(footer);
    if (hist) hist.scrollTop = hist.scrollHeight;
    return { judge: i, vote: votePane };
  };

  const verdicts = [];
  try {
    if (state._parallel) {
      verdicts.push(...await Promise.all(participants.map(judgeOne)));
    } else {
      // Sequential — one judge at a time, for single-GPU local serving.
      for (const i of participants) {
        verdicts.push(await judgeOne(i));
        if (cancelled) break;
      }
    }
  } catch (err) {
    console.error('Council error:', err);
    if (uiModule) uiModule.showError('Council failed: ' + err.message);
    cancelled = true;
  } finally {
    state._streaming = false;
    state._councilRunning = false;
    if (_setSendBtn) _setSendBtn('send');
    _setHeaderBtnsDisabled(false);
  }

  if (cancelled) {
    // Deliberation stopped — no verdict; the human can still vote.
    if (_buildVoteBar) _buildVoteBar(n);
    return;
  }

  const { counts, winnerIdx, top } = tallyCouncilVotes(verdicts, n);

  if (winnerIdx === null) {
    _showVerdictBanner([_bannerText('The council could not reach a verdict — every member abstained.')], true);
    return;
  }

  // Apply the verdict through the standard vote path (reveal names, crown the
  // winner, confetti). The council writes its own record, so skip _saveVote.
  handleVote(winnerIdx, { skipSave: true });
  _saveCouncilRecord(verdicts, winnerIdx, displayNames);

  // handleVote just revealed the names (blind or not), so the tally can
  // always use them.
  const tallyStr = participants
    .filter(i => counts[i] > 0)
    .sort((a, b) => counts[b] - counts[a])
    .map(i => displayNames[i] + ' ' + counts[i])
    .join(' · ');

  if (winnerIdx === -1) {
    _showVerdictBanner([_bannerText('The council is split — tie (' + tallyStr + ')')], true);
  } else {
    _showVerdictBanner([
      _bannerText('The council has spoken:'),
      _bannerStrong(displayNames[winnerIdx]),
      _bannerText('wins (' + tallyStr + ')'),
    ], false);
  }
}

export { runCouncil, registerCouncilActions };
