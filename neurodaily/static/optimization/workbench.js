import {t} from './workbench-copy.js?v=5';
import {categories, element, evidenceCategory, refreshRecordLabels, renderEvidence, renderPlan, renderReview, renderTrialDiagnostics} from './workbench-render.js?v=6';

const api = '/api/optimization';
const workbench = document.getElementById('optimization-workbench');

if (workbench) setupWorkbench(workbench);

function labelsByIdentifier(groups = []) {
  return Object.fromEntries(groups.flatMap(({ids, relevant}) => ids.map(id => [id, relevant])));
}

function reviewDisclosureKey(node) {
  const section = node.closest('[data-review-section]')?.dataset.reviewSection;
  return node.dataset.recordDetail ? JSON.stringify([section, node.dataset.recordDetail]) : section;
}

function setupWorkbench(root) {
  const get = (id) => root.querySelector('#optimization-' + id);
  const historyRuns = get('history-runs');
  const [conversation, messages, text, send, status, error, retry, cancel, resume,
    rollback, review, findings, profile, newChat] =
    ['conversations', 'chat', 'text', 'send', 'status', 'error', 'retry', 'cancel', 'resume',
      'rollback', 'review', 'findings', 'profile', 'new'].map(get);
  let state = null;
  let selected = '';
  let selectedHistory = '';
  let category = 'all';
  let timer;
  let loading = false;
  let connectionFailed = false;
  let action = false;
  let labelAnchor;
  let snapshotSequence = 0;
  let pendingConfigSync = '';
  let componentReady = false;
  let lastTranscript = '';
  let lastEvidence = '';
  let lastReview = '';
  let lastConversations = '';
  let lastHistory = '';
  let trialRunId = '';
  let lastEvidenceLabels = '';
  const trialPages = new Map();
  const modelSummaries = new Map();
  let planned = null;
  let draftSequence = 0;
  let handoff = null;
  let handoffSequence = 0;
  let handoffKey = '';

  const needsLabel = (trial, phase) => trial.phase === phase && trial.blocked_on_labels === true && trial.unjudged_count > 0;

  for (const node of root.querySelectorAll('[data-opt-text]')) node.textContent = t(node.dataset.optText);
  if (root.dataset.workbenchVersion !== '5') {
    status.textContent = t('loadFailed');
    showError(t('workbenchVersionMismatch'));
    retry.hidden = false;
    retry.addEventListener('click', () => location.reload());
    return;
  }
  text.placeholder = t('prompt');
  conversation.setAttribute('aria-label', t('conversation'));
  historyRuns.setAttribute('aria-label', t('evidenceSelection'));
  get('categories').setAttribute('aria-label', t('categories'));

  for (const name of categories) {
    const button = element('button', t(name));
    button.type = 'button';
    button.dataset.category = name;
    button.setAttribute('aria-pressed', String(name === category));
    button.addEventListener('click', () => {
      category = name;
      for (const other of get('categories').children) other.setAttribute('aria-pressed', String(other === button));
      paintEvidence();
    });
    get('categories').append(button);
  }

  import('./deep-chat.js').then(() => {
    componentReady = true;
    paintTranscript();
  }).catch(() => {
    // Preserve the transcript with native elements if the optional renderer cannot load.
  });
  paintTranscript();

  function paintTranscript() {
    const rows = (state?.messages || []).map(row => ({
      role: row.role === 'user' ? 'user' : 'ai', text: String(row.text ?? row.content ?? ''),
    }));
    if (!rows.length) rows.push({role: 'ai', text: t('noConversation')});
    const key = JSON.stringify([componentReady, selected, rows]);
    if (key === lastTranscript) return;
    lastTranscript = key;
    if (componentReady) {
      const chat = element('deep-chat');
      // An explicit font stack prevents the component's default font download.
      chat.chatStyle = {backgroundColor: 'var(--panel)', color: 'var(--text)', border: 'none', fontFamily: 'inherit'};
      // The application handles submission through its separate composer.
      chat.demo = true;
      chat.textInput = {disabled: true};
      chat.inputAreaStyle = {display: 'none'};
      chat.auxiliaryStyle = '.nd-chat-text{white-space:pre-wrap;overflow-wrap:anywhere}';
      chat.messageStyles = {default: {
        shared: {bubble: {fontSize: '.85rem', color: 'var(--text)'}},
        user: {bubble: {backgroundColor: '#173145'}},
        ai: {bubble: {backgroundColor: 'var(--panel2)'}},
      }};
      chat.history = rows.map(row => ({
        role: row.role,
        // Using a text node keeps the model response and user input in plain text.
        html: element('span', row.text, 'nd-chat-text').outerHTML,
      }));
      messages.replaceChildren(chat);
    } else {
      const list = element('ol', null, 'optimization-transcript');
      for (const row of rows) {
        const item = element('li');
        item.append(element('strong', t(row.role === 'user' ? 'user' : 'assistant')), element('div', row.text));
        list.append(item);
      }
      messages.replaceChildren(list);
      list.scrollTop = list.scrollHeight;
    }
  }

  function paintEvidence() {
    const evidence = state?.evidence ?? state?.run?.evidence ?? [];
    const allAttributions = state?.attributions ?? state?.run?.attributions ?? [];
    const records = Array.isArray(evidence) ? evidence : (evidence.sources || []);
    const context = handoff && selectedHistory === String(handoff.history_run_id) ? handoff : null;
    const sources = context?.source ? records.filter(source => source.source === context.source) : records;
    const attributions = context?.source ? allAttributions.filter(row => !row.source || row.source === context.source)
      : allAttributions;
    const labels = labelsByIdentifier(state?.labels);
    const checks = selectedHistory ? [] : state?.run?.checks || [];
    const trials = selectedHistory ? [] : state?.trial_diagnostics || [];
    const runId = state?.run?.id || '';
    const neededPhase = !selectedHistory && state?.run?.status === 'awaiting_labels' ? state.run.label_gate?.phase : null;
    const feedback = selectedHistory || category !== 'all' ? [] : state?.report_feedback || [];
    const key = JSON.stringify([category, sources, attributions, checks, runId, neededPhase, trials, feedback, context?.entry]);
    const labelKey = JSON.stringify(labels);
    if (key === lastEvidence) {
      if (labelKey !== lastEvidenceLabels) refreshRecordLabels(findings, labels);
      lastEvidenceLabels = labelKey;
      return;
    }
    lastEvidence = key;
    lastEvidenceLabels = labelKey;
    const fromTrial = sources.some(source => source.publication);
    get('evidence-window').textContent = fromTrial ? t('evidenceWindow', {days: evidence.days || 30})
      : sources.length ? t('historicalEvidence') : '';
    const disclosureKey = node => node.dataset.recordDetail || node.firstElementChild.textContent;
    const open = new Set(Array.from(findings.querySelectorAll('details[open]'), disclosureKey));
    findings.replaceChildren(renderEvidence(sources, attributions, checks, category, mark, labels, context?.entry));
    if (runId !== trialRunId) {
      trialPages.clear();
      trialRunId = runId;
    }
    findings.append(renderTrialDiagnostics(trials, category, mark, labels, async (trial, direction, offset) => {
      const query = new URLSearchParams({phase: trial.phase, direction, offset});
      try {
        const page = await request(`/runs/${encodeURIComponent(runId)}/trials/${encodeURIComponent(trial.id)}/records?${query}`);
        return trialRunId === runId ? page : null;
      } catch (problem) {
        showError(problem.message);
        return null;
      }
    }, trialPages, trial => needsLabel(trial, neededPhase), button => {
      const restoreFocus = document.activeElement === button;
      const focusIndex = Array.from(findings.querySelectorAll('[data-direction]')).indexOf(button);
      lastEvidence = '';
      paintEvidence();
      if (restoreFocus) {
        const refreshed = findings.querySelectorAll('[data-direction]')[focusIndex];
        if (refreshed?.hidden) refreshed.closest('details')?.querySelector('summary')?.focus({preventScroll: true});
        else refreshed?.focus({preventScroll: true});
      }
    }));
    if (neededPhase) {
      const first = trials.find(trial => needsLabel(trial, neededPhase));
      if (first && !trialPages.has([neededPhase, first.id, 'needed'].join(':')))
        findings.querySelector('[data-direction="needed"]')?.click();
    }
    if (feedback.length) {
      const section = element('details');
      section.append(element('summary', t('recentReportFeedback')));
      const list = element('ul', null, 'optimization-records');
      for (const row of feedback) {
        list.append(element('li', [t(row.relevant ? 'starred' : 'irrelevant'), row.title, row.journal || row.source]
          .filter(Boolean).join(' · ')));
      }
      section.append(list);
      findings.append(section);
    }
    for (const disclosure of findings.querySelectorAll('details')) {
      if (open.has(disclosureKey(disclosure))) disclosure.open = true;
    }
  }

  function paintConversations() {
    const entries = state?.conversations || [];
    const key = JSON.stringify(entries);
    if (key !== lastConversations) {
      lastConversations = key;
      conversation.replaceChildren(...entries.map(row => {
        const option = element('option', row.title || row.created_at || t('conversation'));
        option.value = row.id;
        return option;
      }));
    }
    conversation.hidden = entries.length < 2;
    conversation.value = selected;
  }

  function paintBudget() {
    const node = get('budget-usage');
    const uses = state?.budget_usage || [];
    const text = uses.map(use => {
      const phase = use.phase.startsWith('round:') ? t('onlineRound', {round: use.phase.split(':')[1]})
        : t(use.phase === 'capture' ? 'onlineCapture' : 'onlineHoldout');
      return t('onlineUsage', {phase, requests: use.requests, requestLimit: use.request_limit,
        seconds: use.elapsed_seconds, secondsLimit: use.seconds_limit}) + (use.reason ? ' · ' + t(use.reason) : '');
    }).join(' | ');
    if (node.textContent !== text) node.textContent = text;
    node.hidden = !text;
  }

  function paint() {
    const anchor = labelAnchor?.();
    const before = anchor?.getBoundingClientRect();
    const restoreFocus = anchor && document.activeElement === anchor;
    const run = state?.run;
    const busy = ['queued', 'running', 'cancelling', 'applying', 'rolling_back'].includes(run?.status);
    newChat.disabled = !state || action || Boolean(pendingConfigSync);
    conversation.disabled = !state || action || Boolean(pendingConfigSync);
    const cannotSend = !state || action || busy;
    text.disabled = cannotSend;
    send.disabled = cannotSend || run?.status === 'awaiting_labels';
    get('confirm-plan').disabled = send.disabled || !planned;
    cancel.hidden = !['queued', 'running', 'awaiting_labels'].includes(run?.status);
    resume.hidden = !['interrupted', 'cancelled'].includes(run?.status);
    get('reject').hidden = run?.status !== 'review';
    get('reject').disabled = action;
    rollback.hidden = run?.status !== 'applied';
    const gate = run?.status === 'awaiting_labels' ? run.label_gate : null;
    get('label-gate').hidden = !gate;
    if (gate) {
      get('label-count').textContent = t('labelGateCount', {phase: t(gate.phase), count: gate.needed_count});
      const labelsChanged = gate.labels_changed || run.labels_changed;
      get('label-pending').hidden = !labelsChanged;
      get('reassess').disabled = action || !labelsChanged;
      get('view-needed').disabled = action;
    }
    get('handoff').hidden = !handoff;
    if (handoff) {
      get('handoff-text').textContent = [t('handoffRun', {id: handoff.history_run_id}), handoff.source,
        handoff.source_status && t(handoff.source_status), handoff.record_title, handoff.record_date].filter(Boolean).join(' · ');
    }
    const round = run?.stage === 'propose' ? (run.round || 0) + 1 : run?.round || 1;
    const activeStage = run?.status === 'running' && run.stage && run.stage !== run.status ? t(run.stage) : '';
    const nextStatus = run ? [t(run.status, {round}), activeStage]
      .filter(Boolean).join(' · ') : t(state ? 'noRuns' : 'loading');
    if (status.textContent !== nextStatus) status.textContent = nextStatus;
    paintBudget();
    const conclusion = get('conclusion');
    conclusion.textContent = run?.error || [run?.conclusion, ...(run?.blockers || []).map(reason => t(reason))]
      .filter(Boolean).join(' ');
    conclusion.hidden = !conclusion.textContent;
    profile.textContent = state?.profile ? t('profile', {profile: state.profile}) : '';
    paintConversations();
    const batches = state?.history_runs || [];
    const standaloneBatch = selectedHistory && !batches.some(batch => String(batch.id) === selectedHistory)
      ? selectedHistory : '';
    const historyKey = JSON.stringify([batches, standaloneBatch]);
    if (historyKey !== lastHistory) {
      lastHistory = historyKey;
      const latest = element('option', t('latestEvidence'));
      latest.value = '';
      const options = batches.map(batch => {
        const option = element('option', String(batch.date).slice(0, 16).replace('T', ' ') + ' · ' + batch.item_count);
        option.value = batch.id;
        return option;
      });
      if (standaloneBatch) {
        const option = element('option', t('handoffRun', {id: standaloneBatch}));
        option.value = standaloneBatch;
        options.unshift(option);
      }
      historyRuns.replaceChildren(latest, ...options);
    }
    historyRuns.hidden = !batches.length && !standaloneBatch;
    historyRuns.value = selectedHistory;
    paintTranscript();
    paintEvidence();
    if (run?.candidates?.length && /^[0-9a-f]{32}$/.test(run.id) && !modelSummaries.has(run.id)) {
      modelSummaries.set(run.id, null);
      const params = new URLSearchParams({optimization_run_id: run.id, days: '3650', limit: '1'});
      fetch('/api/billing?' + params, {cache: 'no-store'}).then(response => {
        if (!response.ok) return null;
        return response.json();
      }).then(billing => {
        if (billing?.totals) {
          modelSummaries.set(run.id, billing.totals);
          if (state?.run?.id === run.id) paint();
        }
      }).catch(() => { /* The detailed ledger is still available through its link. */ });
    }
    const modelSummary = modelSummaries.get(run?.id);
    const reviewKey = JSON.stringify([run?.id, run?.status, run?.candidates, run?.baseline_metrics,
      run?.labels_changed, run?.evidence_outdated, state?.labels, modelSummary]);
    if (lastReview !== reviewKey) {
      lastReview = reviewKey;
      const open = new Set(Array.from(review.querySelectorAll('details[open]'), reviewDisclosureKey));
      const content = renderReview(run, accept, mark, labelsByIdentifier(state?.labels), modelSummary);
      for (const node of content.querySelectorAll('details')) node.open = open.has(reviewDisclosureKey(node));
      review.replaceChildren(content);
    }
    for (const button of [cancel, resume, rollback, ...review.querySelectorAll('[data-action="accept"]')]) {
      button.disabled = action;
    }
    if (before) {
      const updated = labelAnchor();
      if (restoreFocus && updated !== anchor) updated?.focus({preventScroll: true});
      if (updated && before.bottom > 0 && before.top < window.innerHeight) {
        const shift = updated.getBoundingClientRect().top - before.top;
        if (shift) window.scrollBy({top: shift, behavior: 'instant'});
      }
    }
  }

  async function request(path, payload) {
    const controller = payload === undefined ? new AbortController() : null;
    const deadline = controller ? setTimeout(() => controller.abort(), 10000) : undefined;
    const options = controller ? {cache: 'no-store', signal: controller.signal} : {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload),
    };
    try {
      const response = await fetch(api + path, options);
      let result;
      try { result = await response.json(); } catch {
        throw Object.assign(new Error(t('requestError')), {status: response.status});
      }
      if (!response.ok) {
        const detail = result?.error || result?.detail;
        throw Object.assign(new Error(typeof detail === 'string' ? detail : t('requestError')), {status: response.status});
      }
      return result;
    } catch (error) {
      if (controller?.signal.aborted) throw new Error(t('workbenchTimeout'));
      throw error;
    } finally {
      clearTimeout(deadline);
    }
  }

  function showError(message = '') {
    error.textContent = message;
    error.hidden = !message;
  }

  function clearConnectionFailure() {
    if (connectionFailed) showError();
    connectionFailed = false;
    retry.hidden = true;
  }

  async function useSnapshot(snapshot) {
    clearConnectionFailure();
    state = snapshot;
    selected = state.conversation_id || selected;
    if (pendingConfigSync === state.run?.id && !['applying', 'rolling_back'].includes(state.run.status)) {
      pendingConfigSync = '';
      if (['applied', 'rolled_back'].includes(state.run.status)) {
        if (window.parent !== window) window.parent.postMessage({type:'nd-agent-config-changed'}, location.origin);
        await syncSettings();
      }
    }
    paint();
  }

  async function refresh(force = false) {
    const sequence = ++snapshotSequence;
    const parameters = new URLSearchParams();
    if (selected) parameters.set('conversation_id', selected);
    if (selectedHistory) parameters.set('history_run_id', selectedHistory);
    const query = parameters.size ? '?' + parameters.toString() : '';
    let snapshot;
    try {
      if (!force && state?.revision) {
        const statusQuery = selected ? '?conversation_id=' + encodeURIComponent(selected) : '';
        const progress = await request('/status' + statusQuery);
        if (snapshotSequence !== sequence) return;
        if (progress.revision === state.revision && progress.conversation_id === state.conversation_id) {
          state.budget_usage = progress.budget_usage;
          clearConnectionFailure();
          paintBudget();
          return;
        }
      }
      snapshot = await request(query);
    } catch (err) {
      if (snapshotSequence !== sequence) return;
      if (!query || err.status !== 404) throw err;
      selectedHistory = '';
      if (selected) {
        try { snapshot = await request('?conversation_id=' + encodeURIComponent(selected)); }
        catch (problem) { if (problem.status !== 404) throw problem; }
      }
      if (!snapshot) snapshot = await request('');
    }
    if (snapshotSequence !== sequence) return;
    await useSnapshot(snapshot);
  }

  function schedule() {
    clearTimeout(timer);
    const active = ['queued', 'running', 'cancelling', 'applying', 'rolling_back'].includes(state?.run?.status);
    timer = setTimeout(poll, active ? 1500 : 10000);
  }

  async function poll(force = false) {
    if (action || (loading && force !== true) || (document.hidden && state)) {
      schedule();
      return;
    }
    loading = true;
    try {
      await refresh(force === true);
    } catch (err) {
      connectionFailed = true;
      if (!state) status.textContent = t('loadFailed');
      showError(err.message);
      retry.hidden = false;
    } finally {
      loading = false;
      schedule();
    }
  }

  async function mutate(path, payload, onSuccess, onFailure) {
    if (action) return false;
    action = true;
    clearTimeout(timer);
    ++snapshotSequence;
    showError();
    paint();
    try {
      const result = await request(path, payload);
      if (result.conversation_id) selected = result.conversation_id;
      if (onSuccess) await onSuccess(result);
      if (result.revision && !selectedHistory) await useSnapshot(result);
      else await refresh(true);
      return true;
    } catch (err) {
      if (!onFailure || !onFailure(err)) showError(err.message);
      return false;
    } finally {
      action = false;
      paint();
      schedule();
    }
  }

  const runPath = (name) => '/runs/' + encodeURIComponent(state.run.id) + '/' + name;
  const mayApply = () => {
    if (!window.ndCanUpdateSearch || window.ndCanUpdateSearch()) return true;
    showError(t('needSave'));
    return false;
  };
  const syncSettings = async () => {
    if (window.ndRefreshSearchSettings && !await window.ndRefreshSearchSettings()) {
      showError(t('refreshNeeded'));
    }
  };
  const accept = (candidate_id) => {
    if (mayApply()) mutate(runPath('accept'), {candidate_id}, () => { pendingConfigSync = state.run.id; });
  };
  const mark = async (ids, relevant, date, button) => {
    if (action) return false;
    const section = button.closest('[data-review-section]')?.dataset.reviewSection;
    const recordKey = button.parentElement.dataset.recordIds;
    labelAnchor = () => {
      if (button.isConnected) return button;
      const disclosure = section && review.querySelector(`[data-review-section="${CSS.escape(section)}"]`);
      if (!disclosure?.open) return null;
      const controls = Array.from(disclosure.querySelectorAll('[data-record-ids]'))
        .find(node => node.dataset.recordIds === recordKey);
      return controls?.children[relevant ? 0 : 1];
    };
    try {
      return await mutate('/labels', {ids, relevant, date});
    } finally {
      labelAnchor = undefined;
    }
  };
  function clearPlan() {
    planned = null;
    ++draftSequence;
    get('plan').hidden = true;
    get('confirm-plan').disabled = true;
  }

  async function updateHandoff(pointer) {
    const id = Number(pointer?.history_run_id);
    if (!Number.isSafeInteger(id) || id <= 0) return;
    const query = new URLSearchParams();
    if (typeof pointer.source === 'string' && pointer.source.length <= 160 && pointer.source.trim()) query.set('source', pointer.source.trim());
    if (typeof pointer.record === 'string' && /^[0-9a-f]{64}$/.test(pointer.record)) query.set('record', pointer.record);
    const key = id + ':' + query.toString();
    if (key === handoffKey) return;
    const sequence = ++handoffSequence;
    handoffKey = key;
    clearPlan();
    try {
      const response = await fetch(`/api/history/${id}/agent-context?${query}`, {cache: 'no-store'});
      if (!response.ok) throw new Error();
      const context = await response.json();
      if (sequence !== handoffSequence) return;
      if (context.history_run_id !== id) throw new Error();
      handoff = context;
      selectedHistory = String(id);
      category = evidenceCategory(context.kind);
      for (const button of get('categories').children)
        button.setAttribute('aria-pressed', String(button.dataset.category === category));
      await poll(true);
    } catch (_) {
      if (sequence === handoffSequence) {
        handoffKey = '';
        showError(t('handoffUnavailable'));
      }
    }
  }

  function removeHandoff(clearParent = false) {
    ++handoffSequence;
    handoffKey = '';
    handoff = null;
    selectedHistory = '';
    clearPlan();
    if (clearParent) {
      if (window.parent !== window) window.parent.postMessage({type:'nd-agent-clear-context'}, location.origin);
      const url = new URL(location.href);
      for (const key of ['history_run_id', 'source', 'record']) url.searchParams.delete(key);
      history.replaceState(history.state, '', url);
    }
    poll(true);
  }

  function draftPayload() {
    const modelLimit = get('model-max-tokens');
    return {
      text: text.value.trim(), conversation_id: selected || undefined, rounds: get('rounds').valueAsNumber,
      max_sources: get('max-sources').valueAsNumber, allow_tradeoffs: get('tradeoffs').checked,
      online_requests: get('online-requests').valueAsNumber, online_seconds: get('online-seconds').valueAsNumber,
      model_max_tokens: modelLimit.value ? modelLimit.valueAsNumber : null,
      use_report_feedback: get('use-report-feedback').checked,
      history_run_id: handoff?.history_run_id, source: handoff?.source || undefined, record: handoff?.record || undefined,
    };
  }

  async function previewPlan(event) {
    event.preventDefault();
    if (send.disabled || !text.value.trim() || !mayApply()) return;
    clearPlan();
    const sequence = draftSequence;
    const draft = draftPayload();
    action = true;
    clearTimeout(timer);
    ++snapshotSequence;
    showError();
    paint();
    try {
      const plan = await request('/plan', draft);
      if (sequence !== draftSequence) return;
      if (![plan.base_version, plan.plan_fingerprint].every(value => /^[0-9a-f]{64}$/.test(value || '')))
        throw new Error(t('requestError'));
      planned = {plan, draft};
      get('plan-details').replaceChildren(renderPlan(plan));
      get('plan').hidden = false;
    } catch (problem) {
      if (sequence === draftSequence) showError(problem.message);
    } finally {
      action = false;
      paint();
      schedule();
      if (planned) get('confirm-plan').focus();
    }
  }
  newChat.addEventListener('click', () => { clearPlan(); mutate('/conversations', {}); });
  conversation.addEventListener('change', () => {
    clearPlan();
    selected = conversation.value;
    poll(true);
  });
  historyRuns.addEventListener('change', () => {
    selectedHistory = historyRuns.value;
    poll(true);
  });
  get('clear-handoff').addEventListener('click', () => removeHandoff(true));
  get('view-needed').addEventListener('click', async () => {
    if (selectedHistory) {
      selectedHistory = '';
      await poll(true);
    }
    const node = findings.querySelector('[data-label-trial]');
    node?.scrollIntoView({block:'nearest'});
    (node?.querySelector('[data-direction="needed"]:not([hidden]):not([disabled])')
      || node?.querySelector('.optimization-records button, summary'))?.focus();
  });
  get('reassess').addEventListener('click', () => mutate(runPath('reassess'), {}, () => {
    for (const key of trialPages.keys()) if (key.endsWith(':needed')) trialPages.delete(key);
    lastEvidence = '';
  }));
  retry.addEventListener('click', () => {
    if (!state) status.textContent = t('loading');
    poll(true);
  });
  cancel.addEventListener('click', () => mutate(runPath('cancel'), {}));
  resume.addEventListener('click', () => mutate(runPath('resume'), {}));
  get('reject').addEventListener('click', () => mutate(runPath('reject'), {}));
  rollback.addEventListener('click', () => {
    if (mayApply() && confirm(t('rollbackConfirm'))) {
      mutate(runPath('rollback'), {}, () => { pendingConfigSync = state.run.id; });
    }
  });
  get('form').addEventListener('submit', previewPlan);
  get('form').addEventListener('input', clearPlan);
  get('edit-plan').addEventListener('click', () => { clearPlan(); text.focus(); });
  get('confirm-plan').addEventListener('click', () => {
    if (!planned || !mayApply()) return;
    const {draft, plan} = planned;
    mutate('/messages', {...draft, expected_base_version: plan.base_version,
      expected_plan_fingerprint: plan.plan_fingerprint}, () => {
      clearPlan();
      if (text.value.trim() === draft.text) text.value = '';
    }, problem => {
      if (![409, 412].includes(problem.status)) return false;
      clearPlan();
      showError([t('planOutdated'), problem.message].filter(Boolean).join(' '));
      return true;
    });
  });
  document.addEventListener('visibilitychange', () => { if (!document.hidden) poll(); });
  document.addEventListener('nd:search-profile-changed', () => {
    selected = '';
    removeHandoff();
  });
  window.addEventListener('message', event => {
    if (window.parent !== window && event.source === window.parent && event.origin === location.origin &&
        event.data?.type === 'nd-agent-context') updateHandoff(event.data.context);
  });
  paint();
  const initial = new URLSearchParams(location.search);
  if (initial.has('history_run_id')) updateHandoff(Object.fromEntries(initial));
  poll();
}
