const overview = document.querySelector('#overview');
const freshness = document.querySelector('#freshness');
async function refreshDashboard() {
  if (document.hidden || overview.contains(document.activeElement)) return;
  try {
    const response = await fetch('/dashboard', {cache: 'no-store'});
    if (!response.ok) throw Error();
    const page = new DOMParser().parseFromString(await response.text(), 'text/html');
    const next = page.querySelector('#overview');
    if (!next) throw Error();
    if (overview.contains(document.activeElement)) return;
    overview.replaceChildren(...next.childNodes);
    freshness.textContent = `Updated at ${new Date().toLocaleTimeString()} · checks every 15 seconds`;
  } catch {
    freshness.textContent = 'Could not refresh. Showing the last report.';
  }
}
setInterval(refreshDashboard, 15000);
