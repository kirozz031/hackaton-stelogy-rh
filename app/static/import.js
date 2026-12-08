(() => {
  const card = document.querySelector('.card.import');
  const box = card.querySelector('.alert.error');
  const status = card.querySelector('.import-status');
  const buttons = card.querySelectorAll('button');

  function show(messages) {
    const list = document.createElement('ul');
    for (const m of messages) list.append(Object.assign(document.createElement('li'), { textContent: m }));
    box.replaceChildren(list);
    box.hidden = false;
  }

  async function send(kind, file) {
    if (kind === 'docx') {
      const body = new FormData();
      body.append('file', file);
      return fetch('/templates/import-docx', { method: 'POST', body });
    }
    const text = await file.text();
    JSON.parse(text);
    return fetch('/templates/import', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: text });
  }

  for (const form of card.querySelectorAll('form[data-import]')) {
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      const kind = form.dataset.import;
      box.hidden = true;
      buttons.forEach((b) => { b.disabled = true; });
      status.hidden = kind !== 'docx';
      let res;
      try {
        res = await send(kind, form.querySelector('input[type="file"]').files[0]);
      } catch (err) {
        show([err instanceof SyntaxError ? `Fichier JSON illisible : ${err.message}` : `Envoi impossible : ${err.message}`]);
        return;
      } finally {
        buttons.forEach((b) => { b.disabled = false; });
        status.hidden = true;
      }
      const body = await res.json().catch(() => ({}));
      if (res.ok) {
        const ids = body.template_ids;
        window.location.href = ids.length === 1 ? `/rh/templates/${ids[0]}` : '/rh';
        return;
      }
      show(body.errors || [`Erreur du serveur (code ${res.status}).`]);
    });
  }
})();
