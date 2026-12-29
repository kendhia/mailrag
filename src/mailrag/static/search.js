(() => {
  const form = document.getElementById('mail-search');
  const input = form.elements.q;
  const button = form.querySelector('button');
  const status = document.getElementById('search-status');
  const results = document.getElementById('results');
  if (!window.fetch || !window.AbortController || input.disabled) return;

  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (button.disabled) return;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 90000);
    for (const panel of document.querySelectorAll('.search-tools > details')) panel.open = false;
    input.blur();
    input.readOnly = true;
    button.disabled = true;
    form.setAttribute('aria-busy', 'true');
    results.setAttribute('aria-busy', 'true');
    results.replaceChildren();
    status.textContent = 'Searching your archive…';
    try {
      const response = await fetch('/', {
        method: 'POST',
        headers: {'X-Mailrag-View': 'results'},
        body: new URLSearchParams(new FormData(form)),
        cache: 'no-store',
        signal: controller.signal,
      });
      if (!response.ok) throw Error();
      const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
      const next = doc.getElementById('results');
      if (!next) throw Error();
      results.replaceChildren(...next.childNodes);
    } catch (error) {
      const message = document.createElement('p');
      message.setAttribute('role', 'alert');
      message.textContent = error.name === 'AbortError'
        ? 'Search timed out. Try again or narrow your query.'
        : 'Search could not finish. Check your connection and try again.';
      results.replaceChildren(message);
    } finally {
      clearTimeout(timeout);
      status.textContent = '';
      input.readOnly = false;
      button.disabled = false;
      form.removeAttribute('aria-busy');
      results.removeAttribute('aria-busy');
      results.focus({preventScroll: true});
      const top = results.getBoundingClientRect().top;
      if (top < 0 || top > window.innerHeight - 220) {
        results.scrollIntoView({block: 'start'});
      }
    }
  });
})();
