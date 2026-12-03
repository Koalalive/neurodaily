(() => {
  const host = document.getElementById('nd-report-feedback');
  if (!host || !/^[1-9][0-9]{0,17}$/.test(host.dataset.runId) || location.protocol === 'file:') return;
  const labels = {
    zh: ['星标', '不相关', '保存反馈失败，请重试。', '用 Agent 核验条目', '用 Agent 排查来源', '加载失败，请重试。'],
    en: ['Star', 'Not relevant', 'Could not save feedback. Try again.', 'Review record with Agent', 'Diagnose source with Agent', 'Could not load more records. Try again.'],
    ru: ['В избранное', 'Не релевантно', 'Не удалось сохранить отзыв. Повторите попытку.', 'Проверить запись с агентом', 'Проверить источник с агентом', 'Не удалось загрузить записи. Повторите попытку.']
  };
  const label = labels[document.documentElement.lang] || labels.en;
  const route = '/api/history/' + host.dataset.runId + '/feedback';
  const reportRecords = `/api/history/${host.dataset.runId}/records`;

  function contextLink(field, value, text) {
    const link = document.createElement('a');
    const parameters = new URLSearchParams({history_run_id: host.dataset.runId, [field]: value});
    link.href = '/agent?' + parameters;
    link.textContent = text;
    link.className = 'minibtn';
    link.style.marginInlineStart = '.5em';
    return link;
  }
  for (const row of document.querySelectorAll('tr[data-agent-source]')) {
    if (row.dataset.agentSource && row.dataset.agentSource.length <= 160) {
      row.cells[0]?.append(contextLink('source', row.dataset.agentSource, label[4]));
    }
  }
  const controls = new Map();
  const saving = new Set();
  const choices = new Map();
  let loadedChoices = false;

  function select(key, choice) {
    choices.set(key, choice);
    for (const buttons of controls.get(key)) {
      for (const [index, button] of buttons.entries()) {
        const pressed = choice === (index === 0);
        button.setAttribute('aria-pressed', String(pressed));
        button.style.borderColor = pressed ? 'var(--accent)' : '';
        button.style.color = pressed ? 'var(--accent)' : '';
      }
      buttons[0].firstChild.textContent = choice === true ? '★ ' : '☆ ';
    }
  }

  function addControls(card) {
    const key = card.dataset.reportRecord;
    if (!/^[0-9a-f]{64}$/.test(key)) return;
    const status = document.createElement('span');
    status.setAttribute('role', 'status');
    status.className = 'byline';
    const buttons = label.slice(0, 2).map((text, index) => {
      const button = document.createElement('button');
      button.type = 'button';
      button.disabled = !loadedChoices;
      button.className = 'minibtn';
      button.setAttribute('aria-pressed', 'false');
      if (index === 0) {
        const icon = document.createElement('span');
        icon.setAttribute('aria-hidden', 'true');
        icon.textContent = '☆ ';
        button.append(icon);
      }
      button.append(text);
      button.addEventListener('click', async () => {
        if (saving.has(key)) return;
        saving.add(key);
        status.textContent = '';
        try {
          const relevant = index === 0;
          const response = await fetch(route, {
            method: 'POST', credentials: 'same-origin',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({record_key: key, relevant})
          });
          if (!response.ok) throw new Error('Feedback rejected');
          select(key, relevant);
        } catch {
          status.textContent = label[2];
        } finally {
          saving.delete(key);
        }
      });
      return button;
    });
    if (!controls.has(key)) controls.set(key, []);
    controls.get(key).push(buttons);
    card.append(...buttons, status, contextLink('record', key, label[3]));
    card.hidden = false;
    select(key, choices.get(key));
  }

  document.querySelectorAll('[data-report-record]').forEach(addControls);
  fetch(route, {credentials: 'same-origin', cache: 'no-store'})
    .then(response => response.ok ? response.json() : Promise.reject())
    .then(data => {
      for (const [key, choice] of Object.entries(data.feedback || {})) choices.set(key, choice);
      for (const key of controls.keys()) select(key, choices.get(key));
    })
    .catch(() => {})
    .finally(() => {
      loadedChoices = true;
      for (const groups of controls.values()) {
        for (const buttons of groups) for (const button of buttons) button.disabled = false;
      }
    });

  for (const link of document.querySelectorAll('[data-report-page]')) {
    const pager = link.parentElement;
    const status = pager.querySelector('[role="status"]');
    let pending = false;
    link.addEventListener('click', async event => {
      if (event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return;
      event.preventDefault();
      if (pending) return;
      pending = true;
      link.setAttribute('aria-disabled', 'true');
      try {
        const query = new URLSearchParams({section: link.dataset.reportPage, offset: link.dataset.offset});
        const response = await fetch(`${reportRecords}?${query}`, {cache: 'no-store'});
        if (!response.ok) throw new Error('Report page unavailable');
        const page = await response.json();
        const template = document.createElement('template');
        template.innerHTML = page.html;
        template.content.querySelectorAll('[data-report-record]').forEach(addControls);
        const added = Array.from(template.content.querySelectorAll('details.card'));
        pager.before(template.content);
        document.dispatchEvent(new CustomEvent('nd-report-records', {detail: added}));
        link.dataset.offset = page.next_offset;
        status.textContent = `${page.next_offset} / ${page.total}`;
        if (page.next_offset >= page.total) link.hidden = true;
      } catch {
        status.textContent = label[5];
      } finally {
        pending = false;
        link.removeAttribute('aria-disabled');
      }
    });
  }

  if (host.dataset.enriching && window.parent === window) {
    const revision = Number(host.dataset.revision);
    async function refreshWhenReady() {
      if (!document.hidden) {
        try {
          const response = await fetch(`/api/history/${host.dataset.runId}?summary=1`, {cache: 'no-store'});
          if (response.status === 404) return;
          if (response.ok) {
            const report = await response.json();
            if (report.report_revision > revision) { location.reload(); return; }
            if (report.status !== 'running') return;
          }
        } catch { /* The static report remains readable during a service restart. */ }
      }
      setTimeout(refreshWhenReady, 5000);
    }
    setTimeout(refreshWhenReady, 5000);
  }
})();
