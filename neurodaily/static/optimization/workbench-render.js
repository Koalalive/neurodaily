import {t} from './workbench-copy.js?v=5';

export const categories = ['all', 'paper', 'trial', 'news', 'industry', 'conference'];
const categoryMap = {
  paper: 'paper', literature: 'paper', trial: 'trial', clinical_trial: 'trial',
  news: 'news', policy: 'news', news_policy: 'news', funding: 'industry', industry: 'industry',
  drug: 'industry', device: 'industry', conference: 'conference',
};
export const evidenceCategory = kind => categoryMap[kind] || 'all';
const metrics = [
  ['relevant_records', 'relevantRecords'], ['recall', 'recall'], ['information_gain', 'novel'],
  ['false_positives', 'falsePositives'],
  ['cost', 'cost'], ['request_count', 'requests'], ['tokens', 'tokens'], ['elapsed_seconds', 'elapsed'],
];

export function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = String(text);
  if (className) node.className = className;
  return node;
}

function textLink(text, href) {
  try {
    if (typeof href !== 'string' || !/^https?:\/\//i.test(href)) return element('span', text);
    const url = new URL(href);
    if (url.username || url.password) return element('span', text);
    const anchor = element('a', text);
    anchor.href = url.href;
    anchor.target = '_blank';
    anchor.rel = 'noopener noreferrer';
    return anchor;
  } catch {
    return element('span', text);
  }
}

function detail(label, open = false) {
  const node = element('details');
  node.open = open;
  node.append(element('summary', label));
  return node;
}

let recentReport;

function readReportCards(id) {
  if (recentReport?.id === id) return recentReport.cards;
  const cards = fetch(`/history/${id}/report`, {cache: 'no-store'}).then(async response => {
    if (!response.ok) throw new Error('Report unavailable');
    const template = document.createElement('template');
    template.innerHTML = await response.text();
    return new Map(Array.from(template.content.querySelectorAll('[data-report-record]'),
      marker => [marker.dataset.reportRecord, marker.closest('details.card')]));
  });
  recentReport = {id, cards};
  cards.catch(() => { if (recentReport?.cards === cards) recentReport = undefined; });
  return cards;
}

function copyReportText(node) {
  if (node.nodeType === Node.TEXT_NODE) return document.createTextNode(node.textContent);
  if (node.nodeName === 'A') return textLink(node.textContent, node.getAttribute('href'));
  const tag = node.nodeName.toLowerCase();
  if (!['div', 'p', 'ul', 'li', 'span', 'b', 'strong', 'br'].includes(tag)) return '';
  const copy = element(tag);
  copy.append(...Array.from(node.childNodes, copyReportText));
  return copy;
}

function recordDisclosure(row) {
  const id = row.report_run_id;
  const key = row.report_record_key;
  const fromReport = Number.isSafeInteger(id) && id > 0 && /^[0-9a-f]{64}$/.test(key || '');
  const values = row.details || {};
  const local = element('div');
  const summary = values.summary || row.summary;
  if (summary) local.append(element('p', summary));
  const fields = [['authors', values.authors], ['corresponding', values.corresponding],
    ['affiliations', values.affiliations], ['journal', values.journal || row.journal],
    ['trialStatus', values.trial_status || row.trial_status], ['date', row.date], ['source', row.source],
    ['matchedRules', row.matched_rules?.join(' · ')]];
  for (const [label, value] of fields) {
    if (value) {
      const line = element('p');
      line.append(element('strong', t(label) + ' · '), String(value));
      local.append(line);
    }
  }
  const identifiers = [values.doi && `DOI ${values.doi}`, ...(values.tags || row.tags || [])].filter(Boolean);
  if (identifiers.length) local.append(element('p', identifiers.join(' · ')));
  if (!fromReport && !local.childNodes.length) return null;
  const disclosure = detail(t('recordDetails'));
  disclosure.className = 'optimization-record-details';
  disclosure.dataset.recordDetail = key || row.ids?.[0] || row.title;
  if (!local.childNodes.length) local.append(element('p', t('recordDetailsUnavailable'), 'optimization-muted'));
  disclosure.append(local);
  const caption = disclosure.firstChild;
  let loaded = false;
  disclosure.addEventListener('toggle', async () => {
    caption.textContent = t(disclosure.open ? 'hideRecordDetails' : 'recordDetails');
    if (!disclosure.open || !fromReport || loaded) return;
    loaded = true;
    try {
      const card = (await readReportCards(id)).get(key);
      if (!card) return;
      const metadata = Array.from(card.querySelectorAll('summary .meta > *'), node => node.textContent.trim());
      const body = card.querySelectorAll('.card-body > .summary, .card-body > .byline, .card-body > .evidence');
      if (metadata.length || body.length) {
        local.replaceChildren(element('p', metadata.join(' · '), 'optimization-muted'), ...Array.from(body, copyReportText));
      }
    } catch {
      loaded = false; // Cached metadata stays readable. Reopening retries the saved report.
    }
  });
  return disclosure;
}

function setRecordLabel(controls, label) {
  const [relevant, irrelevant] = controls.children;
  relevant.setAttribute('aria-pressed', String(label === true));
  irrelevant.setAttribute('aria-pressed', String(label === false));
}

export function refreshRecordLabels(container, labels) {
  for (const controls of container.querySelectorAll('[data-record-ids]')) {
    const ids = JSON.parse(controls.dataset.recordIds);
    setRecordLabel(controls, ids.map(id => labels[id]).find(value => typeof value === 'boolean'));
  }
}

function recordList(rows, mark, labels) {
  const list = element('ul', null, 'optimization-records');
  for (const row of rows) {
    const item = element('li');
    item.append(textLink(row.title || row.ids?.[0] || t('record'), row.url));
    const status = [row.date, row.status ? t(row.status) : '', ...(row.missing_fields || [])].filter(Boolean);
    if (status.length) item.append(element('div', status.join(' · '), 'optimization-muted'));
    if (row.label_requirement) item.append(element('div', t(row.label_requirement), 'optimization-muted'));
    if (mark && Array.isArray(row.ids) && row.ids.length) {
      const controls = element('div', null, 'optimization-actions');
      controls.dataset.recordIds = JSON.stringify(row.ids);
      let saving = false;
      for (const relevant of [true, false]) {
        const button = element('button', t(relevant ? 'relevant' : 'irrelevant'));
        button.type = 'button';
        button.addEventListener('click', async () => {
          if (saving) return;
          saving = true;
          for (const control of controls.children) control.setAttribute('aria-disabled', 'true');
          try {
            const date = (row.available_on || row.date || '').slice(0, 10);
            const saved = await mark(row.ids, relevant, /^\d{4}-\d{2}-\d{2}$/.test(date) ? date : undefined, button);
            if (saved) setRecordLabel(controls, relevant);
          } finally {
            saving = false;
            for (const control of controls.children) control.removeAttribute('aria-disabled');
          }
        });
        controls.append(button);
      }
      setRecordLabel(controls, row.ids.map(id => labels?.[id]).find(value => typeof value === 'boolean'));
      item.append(controls);
    }
    const disclosure = recordDisclosure(row);
    if (disclosure) item.append(disclosure);
    list.append(item);
  }
  return list;
}

function sourceCategories(source) {
  if (categoryMap[source.category || source.kind]) return [categoryMap[source.category || source.kind]];
  const byExample = (source.examples || []).map(row => categoryMap[row.kind]).filter(Boolean);
  if (byExample.length) return byExample;
  const name = source.source || '';
  if (/trial/i.test(name)) return ['trial'];
  if (/conference|meeting/i.test(name)) return ['conference'];
  if (/fda|device|fund|fierce|industry/i.test(name)) return ['industry'];
  if (/rss|news|policy|gdelt|nih_brain/i.test(name)) return ['news'];
  if (/med|rxiv|journal|crossref|openalex|arxiv/i.test(name)) return ['paper'];
  return [];
}

function matchesCategory(category, values) {
  return category === 'all' || values.includes(category);
}

function pluralCount(count, key) {
  return count == null ? '' : t(key, {count});
}

export function renderEvidence(evidence, attributions, checks, category, mark, labels, selectedRecord) {
  const fragment = document.createDocumentFragment();
  if (selectedRecord) {
    const selected = detail(t('selectedReportRecord'), true);
    selected.append(recordList([selectedRecord], mark, labels));
    fragment.append(selected);
  }
  for (const source of evidence) {
    if (!matchesCategory(category, sourceCategories(source))) continue;
    const name = source.source || source.title || t('source');
    const node = detail([name, t(source.status || 'unknown')].join(' · '));
    const citation = source.citation;
    const link = citation?.url || (typeof citation === 'string' ? citation : source.url);
    if (link) {
      const reference = element('p');
      reference.append(textLink(citation?.title || name, link));
      node.append(reference);
    }
    for (const [label, probe] of [[t('publicationProbe'), source.publication], [t('configuredProbe'), source.configured]]) {
      if (!probe) continue;
      const counts = [probe.status ? t(probe.status) : '', pluralCount(probe.captured, 'recordsCount'),
        pluralCount(probe.fetched, 'recordsFetched'), pluralCount(probe.matches ?? probe.count, 'matches'),
        pluralCount(probe.excluded, 'recordsExcluded'), pluralCount(probe.unknown, 'recordsUncertain'),
        probe.coverage ? t(probe.coverage) : ''].filter(Boolean);
      node.append(element('p', [label, ...counts].join(' · '), 'optimization-health'));
      if (probe.reason) node.append(element('p', probe.reason, 'optimization-muted'));
      if (probe.dated_records) {
        const dated = Object.entries(probe.dated_records).filter(([, dates]) => Array.isArray(dates) && dates.length);
        if (dated.length) {
          const days = detail(dated.map(([key, dates]) => t(key + 'Count', {count: dates.length})).join(' · '));
          for (const [key, dates] of dated) {
            days.append(element('p', `${t(key + 'Count', {count: dates.length})} · ${dates.join(', ')}`, 'optimization-muted'));
          }
          node.append(days);
        }
      }
    }
    for (const [phase, probes] of Object.entries(source.windows || {})) {
      const counts = [probes.configured?.status && t(probes.configured.status),
        pluralCount(probes.publication?.captured, 'recordsCount'), pluralCount(probes.configured?.matches, 'matches')];
      node.append(element('p', [t(phase), ...counts].filter(Boolean).join(' · '), 'optimization-muted'));
    }
    const examples = (source.examples || []).filter(row => matchesCategory(category, [categoryMap[row.kind]]));
    if (examples.length) node.append(recordList(examples, mark, labels));
    fragment.append(node);
  }

  const records = checks.filter(row =>
    matchesCategory(category, [/(^|:)nct/i.test(row.id) ? 'trial' : 'paper'])
  ).map(row => ({title: row.id, url: row.citation, status: row.status}));
  if (records.length) {
    const node = detail(t('knownIdentifiers'));
    node.append(recordList(records));
    fragment.append(node);
  }

  for (const attribution of attributions) {
    const rows = attribution.items || attribution.examples || [];
    const tagged = categoryMap[attribution.category || attribution.kind];
    if (!matchesCategory(category, [tagged, ...rows.map(row => categoryMap[row.kind])])) continue;
    const node = detail([attribution.rule || attribution.source || t('query'),
      pluralCount(attribution.count, 'matches')].filter(Boolean).join(' · '));
    if (attribution.status) node.append(element('p', t(attribution.status), 'optimization-muted'));
    const examples = rows.filter(row => matchesCategory(category, [categoryMap[row.kind] || tagged]));
    if (examples.length) node.append(recordList(examples, mark, labels));
    fragment.append(node);
  }
  if (!fragment.childNodes.length) fragment.append(element('p', t('noEvidence'), 'optimization-muted'));
  return fragment;
}

export function renderTrialDiagnostics(trials, category, mark, labels, readPage, pages, needsLabel, redraw) {
  const fragment = document.createDocumentFragment();
  for (const trial of trials) {
    const needsLabels = needsLabel(trial);
    const node = detail([t(trial.phase), trial.title].filter(Boolean).join(' · '), needsLabels);
    if (needsLabels) node.dataset.labelTrial = 'true';
    if (trial.reasons?.length) node.append(element('p', trial.reasons.map(reason => t(reason)).join(' '), 'optimization-muted'));
    const directions = needsLabels ? [['needed', 'labelsNeeded'], ['added', 'added'], ['lost', 'removed']]
      : [['added', 'added'], ['lost', 'removed']];
    for (const [direction, label] of directions) {
      const total = trial[direction === 'needed' ? 'unjudged_count' : direction + '_count'];
      if (!total) continue;
      const key = [trial.phase, trial.id, direction].join(':');
      const page = pages.get(key) || {rows: [], total, loading: false};
      const records = element('div');
      const button = element('button');
      button.type = 'button';
      button.dataset.direction = direction;
      button.disabled = page.loading;
      function renderRows() {
        const visible = page.rows.filter(row => direction === 'needed' ||
          matchesCategory(category, [categoryMap[row.kind]]));
        records.replaceChildren(...(visible.length ? [recordList(visible, mark, labels)] : []));
        button.textContent = t(page.rows.length ? 'moreRecords' : 'showRecords');
        button.hidden = page.rows.length >= page.total;
      }
      button.addEventListener('click', async () => {
        if (page.loading) return;
        page.loading = true;
        pages.set(key, page);
        button.disabled = true;
        try {
          const result = await readPage(trial, direction, page.rows.length);
          if (result && pages.get(key) === page) {
            page.rows.push(...result.records);
            page.total = result.total ?? total;
          }
        } finally {
          page.loading = false;
          if (pages.get(key) === page) redraw(button);
        }
      });
      renderRows();
      const heading = element('p', `${t(label)} · ${page.total}`);
      node.append(heading, records, button);
    }
    fragment.append(node);
  }
  return fragment;
}

// The plan is a server-compiled preview. Display only its public fields.
export function renderPlan(plan) {
  const fragment = document.createDocumentFragment();
  const constraints = plan.locked_constraints || {};
  const windowRange = plan.evidence_window || {};
  const formal = plan.formal_windows || {};
  const budget = plan.budget || {};
  const list = element('dl', null, 'optimization-plan-list');
  const row = (label, value) => { if (value) list.append(element('dt', t(label)), element('dd', value)); };
  row('planGoal', plan.objective);
  row('baseline', [plan.profile, (plan.profile_revision || plan.base_version || '').slice(0, 12)].filter(Boolean).join(' · '));
  row('planLocked', (constraints.protected_settings || []).map(key => t(`locked_${key}`)).join(' · '));
  row('planJournals', (constraints.journals || []).join(' · '));
  row('planSources', (plan.sources || []).map(source => source.name + (source.enabled ? '' : ` (${t('sourceComparisonOnly')})`)).join(' · '));
  row('planExcluded', (plan.uncaptured_sources || []).join(' · '));
  row('planBudget', t('planBudgetValues', {rounds: budget.rounds, sources: budget.source_limit,
    requests: budget.online_requests, seconds: budget.online_seconds}));
  row('modelOutputLimit', budget.model_max_tokens == null ? t('modelOutputProviderDefault') :
    t('modelOutputTokens', {tokens: budget.model_max_tokens}));
  row('useReportFeedback', plan.report_feedback?.enabled ?
    t('reportFeedbackCount', {count: plan.report_feedback.count}) : t('reportFeedbackOff'));
  row('planAssessment', windowRange.start && windowRange.end && `${windowRange.start} → ${windowRange.end}`);
  row('development', windowRange.start && windowRange.development_end && `${windowRange.start} → ${windowRange.development_end}`);
  row('holdout', windowRange.holdout_start && windowRange.end && `${windowRange.holdout_start} → ${windowRange.end}`);
  const formatHours = windows => Object.entries(windows || {}).map(([kind, hours]) =>
    t(kind) + ' ' + t('planHours', {hours})).join(' · ');
  row('planFormalDaily', formatHours(formal.daily_hours));
  row('planFormalManual', formatHours(formal.manual_hours));
  row('planOtherLookback', formal.other_lookback_hours != null && t('planHours', {hours: formal.other_lookback_hours}));
  row('tradeoffs', t(plan.allow_tradeoffs ? 'tradeoffsAllowed' : 'tradeoffsDisabled'));
  if (plan.handoff) row('handoffLabel', [plan.handoff.history_run_id, plan.handoff.source, plan.handoff.record_title].filter(Boolean).join(' · '));
  fragment.append(list, element('p', t('planConfirmation'), 'optimization-muted'));
  return fragment;
}

function formatMetric(value, key, delta = false) {
  if (value == null || value === '') return '—';
  if (typeof value !== 'number' || !Number.isFinite(value)) return String(value);
  const formatter = new Intl.NumberFormat(document.documentElement.lang, {
    style: key === 'recall' && !delta ? 'percent' : 'decimal',
    maximumFractionDigits: 2,
    signDisplay: delta ? 'exceptZero' : 'auto',
  });
  if (key === 'recall' && delta) return formatter.format(value * 100) + ' ' + t('percentagePoints');
  return formatter.format(value);
}

function candidateSources(rows, candidateKey) {
  const group = detail(t('sourceBreakdown'));
  group.dataset.reviewSection = `${candidateKey}:sources`;
  for (const [index, row] of rows.entries()) {
    const block = detail(row.source || t('source'));
    block.dataset.reviewSection = `${candidateKey}:sources:${index}`;
    const reference = row.citation?.url || row.citation;
    if (reference) block.append(textLink(row.citation?.title || row.source || t('source'), reference));
    for (const side of ['baseline', 'candidate']) {
      const report = row[side];
      if (!report) continue;
      const counts = [pluralCount(report.matched, 'matches'), pluralCount(report.filtered, 'recordsExcluded'),
        pluralCount(report.unknown, 'recordsUncertain'), pluralCount(report.undated, 'recordsUndated'),
        pluralCount(report.request_count, 'actualRequests')].filter(Boolean);
      block.append(element('p', [t(side), report.status && t(report.status), report.coverage && t(report.coverage),
        ...counts].filter(Boolean).join(' · '), 'optimization-muted'));
    }
    group.append(block);
  }
  return group;
}

export function renderReview(run, onAccept, mark, labels, modelSummary) {
  const fragment = document.createDocumentFragment();
  if (run?.id && /^[0-9a-f]{32}$/.test(run.id)) {
    const billing = element('a', t('runBilling'));
    billing.href = '/billing?optimization_run_id=' + encodeURIComponent(run.id);
    billing.target = '_blank';
    billing.rel = 'noopener noreferrer';
    fragment.append(billing);
  }
  if (modelSummary?.calls > 0) {
    const number = new Intl.NumberFormat(document.documentElement.lang);
    const totals = t('modelSummaryCalls', {calls: number.format(modelSummary.calls)});
    const tokens = modelSummary.total_tokens > 0
      ? t('modelSummaryTokens', {tokens: number.format(modelSummary.total_tokens)}) : '';
    const estimate = Object.entries(modelSummary.cost_by_currency || {}).map(([currency, value]) =>
      value + ' ' + currency).join(' · ');
    const details = [
      totals, tokens, estimate && t('modelSummaryCost', {cost: estimate}),
      modelSummary.unknown_cost_calls > 0 && t('modelSummaryUnknown', {calls: number.format(modelSummary.unknown_cost_calls)}),
    ];
    fragment.append(element('p', details.filter(Boolean).join(' · '), 'optimization-muted'));
  }
  const candidates = (run?.candidates || []).filter(candidate => candidate.eligible !== false);
  if (run?.status === 'completed' && !candidates.length && !run.conclusion) {
    fragment.append(element('p', t('noQualified'), 'optimization-muted'));
    return fragment;
  }
  if (!candidates.length || !['review', 'applying', 'applied', 'rolling_back', 'rolled_back'].includes(run?.status)) {
    return fragment;
  }
  fragment.append(element('h4', t('reviewTitle')));
  if (run.status === 'review' && (run.labels_changed || run.evidence_outdated)) {
    fragment.append(element('p', t(run.evidence_outdated ? 'evidenceOutdated' : 'labelsChanged'), 'optimization-muted'));
  }
  for (const [index, candidate] of candidates.entries()) {
    const candidateKey = candidate.id || `candidate-${index}`;
    const card = element('article', null, 'optimization-card');
    card.append(element('h5', candidate.title || t('candidate')));
    if (candidate.description) card.append(element('p', candidate.description));
    const baseline = candidate.baseline_metrics || candidate.comparison?.baseline_metrics || run.baseline_metrics || {};
    const data = candidate.metrics || {};
    const delta = candidate.delta || {};
    const available = metrics.filter(([key]) => key in data);
    if (available.length) {
      const totals = element('dl', null, 'optimization-metrics');
      totals.append(element('dt', t('metric')), element('dd', t('baseline')), element('dd', t('candidate')),
        element('dd', t('delta')));
      const recallCount = (values) => values.relevant_records == null ? formatMetric(values.relevant_records, 'relevant_records')
        : [formatMetric(values.relevant_records, 'relevant_records'), values.known_relevant].filter(value => value != null).join('/');
      for (const [key, label] of available) {
        const original = baseline[key];
        const difference = delta[key] ?? (Number.isFinite(original) && Number.isFinite(data[key]) ? data[key] - original : null);
        const before = key === 'relevant_records' ? recallCount(baseline) : formatMetric(original, key);
        const after = key === 'relevant_records' ? recallCount(data) : formatMetric(data[key], key);
        totals.append(element('dt', t(label)), element('dd', before), element('dd', after),
          element('dd', formatMetric(difference, key, true)));
      }
      card.append(element('p', t('sampleOnly'), 'optimization-muted'), totals);
      if (candidate.details?.cost_basis) card.append(element('p', t('estimatedCost'), 'optimization-muted'));
    }
    const rowGroups = [
      ['added', candidate.comparison?.added || candidate.added, 'relevantAdds', 'relevant_added_count', 'added_count'],
      ['removed', candidate.comparison?.lost || candidate.comparison?.removed || candidate.lost,
        'criticalMisses', 'relevant_lost_count', 'lost_count'],
    ];
    for (const [, rows, title, countKey] of rowGroups) {
      const labeled = (rows || []).filter(row => row.ids?.some(id => labels?.[id] === true));
      const total = candidate.details?.[countKey];
      if (total == null && !labeled.length) continue;
      const count = total == null ? t('visibleExamples', {count: labeled.length}) : String(total);
      const summary = detail(t(title) + ' · ' + count);
      summary.dataset.reviewSection = `${candidateKey}:${title}`;
      if (labeled.length) summary.append(recordList(labeled, mark, labels));
      card.append(summary);
    }
    for (const [key, rows, , , countKey] of rowGroups) {
      if (!rows?.length) continue;
      const total = candidate.details?.[countKey] ?? rows.length;
      const changes = detail(t(key) + ' · ' + (total > rows.length ? `${rows.length}/${total}` : total));
      changes.dataset.reviewSection = `${candidateKey}:${key}`;
      changes.append(recordList(rows, mark, labels));
      card.append(changes);
    }
    if (candidate.details?.sources?.length) card.append(candidateSources(candidate.details.sources, candidateKey));
    if (candidate.diff) {
      const changes = detail(t('diff'));
      changes.dataset.reviewSection = `${candidateKey}:diff`;
      const text = typeof candidate.diff === 'string' ? candidate.diff : JSON.stringify(candidate.diff, null, 2);
      changes.append(element('pre', text));
      card.append(changes);
    }
    if (run.status === 'review' && candidate.id && !run.labels_changed && !run.evidence_outdated) {
      const accept = element('button', t('accept'));
      accept.type = 'button';
      accept.dataset.action = 'accept';
      accept.addEventListener('click', () => onAccept(candidate.id));
      card.append(accept);
    }
    fragment.append(card);
  }
  return fragment;
}
