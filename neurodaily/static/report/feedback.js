(() => {
  const host = document.getElementById('nd-report-feedback');
  if (!host || !/^[1-9][0-9]{0,17}$/.test(host.dataset.runId) || location.protocol === 'file:') return;
  const labels = {
    zh: ['星标', '不相关', '保存反馈失败，请重试。', '用 Agent 核验条目', '用 Agent 排查来源'],
    en: ['Star', 'Not relevant', 'Could not save feedback. Try again.', 'Review record with Agent', 'Diagnose source with Agent'],
    ru: ['В избранное', 'Не релевантно', 'Не удалось сохранить отзыв. Повторите попытку.', 'Проверить запись с агентом', 'Проверить источник с агентом']
  };
  const label = labels[document.documentElement.lang] || labels.en;
  const route = '/api/history/' + host.dataset.runId + '/feedback';
  const cards = Array.from(document.querySelectorAll('[data-report-record]'))
    .filter(card => /^[0-9a-f]{64}$/.test(card.dataset.reportRecord));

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
  if (!cards.length) return;
  const controls = new Map();
  const saving = new Set();

  function select(key, choice) {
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

  for (const card of cards) {
    const key = card.dataset.reportRecord;
    const status = document.createElement('span');
    status.setAttribute('role', 'status');
    status.className = 'byline';
    const buttons = label.slice(0, 2).map((text, index) => {
      const button = document.createElement('button');
      button.type = 'button';
      button.disabled = true;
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
  }

  fetch(route, {credentials: 'same-origin', cache: 'no-store'})
    .then(response => response.ok ? response.json() : Promise.reject())
    .then(data => { for (const key of controls.keys()) select(key, data.feedback?.[key]); })
    .catch(() => {})
    .finally(() => {
      for (const groups of controls.values()) {
        for (const buttons of groups) for (const button of buttons) button.disabled = false;
      }
    });
})();
