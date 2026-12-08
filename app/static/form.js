(() => {
  const form = document.querySelector('form[data-dynamic]');
  if (!form) return;
  const preview = 'preview' in form.dataset;
  const fields = [...form.querySelectorAll('.field[data-key]')];
  const byKey = new Map(fields.map((el) => [el.dataset.key, el]));
  const conditions = new Map(
    fields.filter((el) => el.dataset.visibleIf).map((el) => [el.dataset.key, JSON.parse(el.dataset.visibleIf)]),
  );

  const text = (input) => (input.value.trim() === '' ? null : input.value.trim());
  const num = (input) => (input.value === '' || Number.isNaN(input.valueAsNumber) ? null : input.valueAsNumber);

  function cellValue(input) {
    switch (input.dataset.colType) {
      case 'yes_no': return input.checked ? true : null;
      case 'number': case 'amount': return num(input);
      case 'choice': return input.value || null;
      default: return text(input);
    }
  }

  function value(el) {
    switch (el.dataset.type) {
      case 'yes_no': {
        const checked = el.querySelector('input:checked');
        return checked ? checked.value === 'true' : null;
      }
      case 'single_choice': return el.querySelector('input:checked')?.value ?? null;
      case 'multiple_choice': {
        const values = [...el.querySelectorAll('input:checked')].map((i) => i.value);
        return values.length ? values : null;
      }
      case 'number': case 'amount': return num(el.querySelector('input'));
      case 'table':
        return [...el.querySelectorAll('tbody tr')].map((tr) =>
          Object.fromEntries([...tr.querySelectorAll('[data-col]')].map((i) => [i.dataset.col, cellValue(i)])));
      case 'attachment': return null;
      default: return text(el.querySelector('input, textarea'));
    }
  }

  function met(cond, v) {
    if (v === null) return false;
    if (cond.op === 'eq') return v === cond.value;
    if (cond.op === 'in') return cond.value.includes(v);
    return Array.isArray(v) && v.includes(cond.value);
  }

  function refresh() {
    const memo = new Map();
    const visible = (key) => {
      if (!memo.has(key)) {
        const cond = conditions.get(key);
        memo.set(key, !cond || (visible(cond.field) && met(cond, value(byKey.get(cond.field)))));
      }
      return memo.get(key);
    };
    for (const el of fields) {
      const show = visible(el.dataset.key);
      el.hidden = !show;
      for (const input of el.querySelectorAll('input, textarea, select, button')) input.disabled = !show;
    }
    for (const group of form.querySelectorAll('fieldset.group')) {
      group.hidden = ![...group.querySelectorAll('.field[data-key]')].some((el) => !el.hidden);
    }
  }

  const clearRow = (row) => row.querySelectorAll('input, select').forEach((i) => { i.value = ''; i.checked = false; });

  form.addEventListener('click', (e) => {
    const add = e.target.closest('[data-add-row]');
    if (add) {
      const tbody = add.closest('.field').querySelector('tbody');
      const row = tbody.rows[0].cloneNode(true);
      clearRow(row);
      tbody.append(row);
      return;
    }
    const remove = e.target.closest('[data-remove-row]');
    if (remove) {
      const tbody = remove.closest('tbody');
      if (tbody.rows.length > 1) remove.closest('tr').remove();
      else clearRow(tbody.rows[0]);
    }
  });

  function showError(key, message) {
    const p = form.querySelector(`[data-error-for="${CSS.escape(key)}"]`);
    if (!p) return false;
    p.textContent = message;
    p.hidden = false;
    return true;
  }

  function collect(withFiles) {
    const answers = {};
    const data = new FormData();
    for (const el of fields) {
      if (el.hidden) continue;
      if (el.dataset.type === 'attachment') {
        const file = withFiles && el.querySelector('input[type=file]').files[0];
        if (file) data.append(`file:${el.dataset.key}`, file);
      } else {
        const v = value(el);
        if (v !== null) answers[el.dataset.key] = v;
      }
    }
    data.append('requester_name', form.elements.requester_name.value);
    data.append('requester_email', form.elements.requester_email.value);
    data.append('answers', JSON.stringify(answers));
    return data;
  }

  async function send(url, data, button) {
    form.querySelectorAll('[data-error-for]').forEach((p) => { p.hidden = true; p.textContent = ''; });
    button.disabled = true;
    let res;
    try {
      res = await fetch(url, { method: 'POST', body: data });
    } catch (err) {
      showError('_', `Envoi impossible : ${err.message}`);
      button.disabled = false;
      return;
    }
    const body = await res.json().catch(() => ({}));
    if (res.ok && body.redirect) {
      window.location.href = body.redirect;
      return;
    }
    button.disabled = false;
    const errors = body.errors || { _: `Erreur du serveur (code ${res.status}).` };
    for (const [key, message] of Object.entries(errors)) {
      if (!showError(key, message)) showError('_', message);
    }
    form.querySelector('[data-error-for]:not([hidden])')
      ?.closest('.field, .general')
      ?.scrollIntoView({ behavior: 'smooth', block: 'center' });
  }

  form.addEventListener('submit', (e) => {
    e.preventDefault();
    if (!preview) send(form.action, collect(true), form.querySelector('button[type=submit]'));
  });

  const saveDraft = form.querySelector('[data-save-draft]');
  saveDraft?.addEventListener('click', () => {
    if (!preview) send(form.dataset.draftAction, collect(false), saveDraft);
  });

  function setCell(input, v) {
    if (input.dataset.colType === 'yes_no') input.checked = v === true;
    else input.value = v ?? '';
  }

  function fill(answers) {
    for (const el of fields) {
      const v = answers[el.dataset.key];
      if (v === undefined || v === null) continue;
      switch (el.dataset.type) {
        case 'yes_no': case 'single_choice':
          for (const i of el.querySelectorAll('input[type=radio]')) i.checked = i.value === String(v);
          break;
        case 'multiple_choice':
          for (const i of el.querySelectorAll('input[type=checkbox]')) i.checked = v.includes(i.value);
          break;
        case 'table': {
          const tbody = el.querySelector('tbody');
          if (el.querySelector('[data-add-row]')) {
            while (tbody.rows.length < v.length) {
              const row = tbody.rows[0].cloneNode(true);
              clearRow(row);
              tbody.append(row);
            }
          }
          v.forEach((cells, i) => tbody.rows[i]?.querySelectorAll('[data-col]')
            .forEach((input) => setCell(input, cells[input.dataset.col])));
          break;
        }
        case 'attachment': break;
        default: {
          const input = el.querySelector('input, textarea');
          if (input) input.value = v;
        }
      }
    }
  }

  const saved = document.getElementById('draft-answers');
  if (saved) fill(JSON.parse(saved.textContent));

  form.addEventListener('input', refresh);
  form.addEventListener('change', refresh);
  refresh();
})();
