const phase = document.querySelector('#phase');
const progress = document.querySelector('#progress');
const search = document.querySelector('input[name=q]');
const byId = id => document.getElementById(id);
let retryDeadline = 0;
let retryReason = '';
function duration(seconds) {
  if (seconds < 60) return `${seconds}s`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
  return `${Math.floor(seconds / 3600)}h ${Math.floor(seconds / 60) % 60}m`;
}
function countdown() {
  const left = Math.ceil((retryDeadline - performance.now()) / 1000);
  byId('retry').hidden = left <= 0;
  if (left > 0) byId('retry').textContent = `${retryReason} · retry in ${duration(left)}`;
}
setInterval(countdown, 1000);
function diagnostics(d) {
  if (!d) return;
  byId('diagnostics').hidden = false;
  byId('rps').textContent = d.requests_per_second.toFixed(1);
  byId('cap').textContent = d.limit;
  byId('limits').textContent = d.rate_limits.toLocaleString();
  byId('speed').textContent = d.indexed_last_minute.toLocaleString();
  byId('eta').textContent = d.eta_seconds ? `~${duration(d.eta_seconds)}` : '—';
  retryDeadline = performance.now() + d.retry_in * 1000;
  retryReason = d.retry_reason;
  countdown();
  const rows = d.errors.map(event => {
    const li = document.createElement('li');
    const when = new Date(event.time * 1000).toLocaleString();
    const wait = event.delay ? ` · wait ${duration(Math.ceil(event.delay))}` : '';
    li.textContent = `${when} · ${event.label}${wait}`;
    return li;
  });
  byId('errors').replaceChildren(...(rows.length ? rows : ['No errors recorded.']));
}
async function refresh() {
  let delay = 15000;
  try {
    const response = await fetch('/gmail/status', {cache: 'no-store'});
    if (!response.ok) throw Error();
    const status = await response.json();
    if (!status.connected) return location.replace('/');
    if (status.running || status.phase === 'Queued') delay = 3000;
    diagnostics(status.diagnostics);
    if (status.paused) {
      retryDeadline = 0;
      countdown();
    }
    byId('originals').textContent = status.originals == null ? '' :
      `Private archive: ${status.originals.toLocaleString()} original messages saved · older mail remains searchable`;
    const count = status.processed ?? 0;
    const total = status.total ? ` of about ${status.total.toLocaleString()}` : '';
    phase.textContent = status.phase + (count ? ` · ${count.toLocaleString()}${total} checked` : '');
    progress.hidden = !status.running;
    if (status.total) {
      progress.max = status.total;
      progress.value = count;
    } else progress.removeAttribute('value');
    byId('sync').disabled = status.running || status.paused;
    byId('sync-control').action = status.paused ? '/gmail/resume' : '/gmail/pause';
    byId('sync-toggle').textContent = status.paused ? 'Resume sync' : 'Pause sync';
    document.querySelector('#last').textContent = status.last ? `Last successful sync: ${new Date(status.last).toLocaleString()}` : '';
    if (status.indexed != null) {
      document.querySelector('#index-counts').textContent = `${status.indexed.toLocaleString()} messages · ${status.passages.toLocaleString()} passages`;
      if (status.indexed && search.disabled) location.replace('/');
    }
  } catch {
    phase.textContent = 'Status unavailable. Retrying…';
  }
  setTimeout(refresh, delay);
}
refresh();
