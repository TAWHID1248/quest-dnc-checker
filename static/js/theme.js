/* Light / dark mode. Loaded in <head> without defer, so the page never flashes the wrong colours.
   Follows the device until the visitor picks a mode; the pick is kept in this browser. */
(function () {
  const root = document.documentElement;
  const device = matchMedia('(prefers-color-scheme: dark)');
  let saved = null;
  try { saved = localStorage.getItem('theme'); } catch (e) { /* storage blocked */ }

  function apply() {
    const dark = saved ? saved === 'dark' : device.matches;
    root.setAttribute('data-bs-theme', dark ? 'dark' : 'light');
    document.querySelectorAll('.theme-toggle').forEach(b => b.setAttribute('aria-pressed', dark));
  }
  apply();
  device.addEventListener('change', apply);
  addEventListener('storage', e => { if (e.key === 'theme') { saved = e.newValue; apply(); } });
  document.addEventListener('DOMContentLoaded', apply);
  document.addEventListener('click', e => {
    if (!e.target.closest('.theme-toggle')) return;
    saved = root.getAttribute('data-bs-theme') === 'dark' ? 'light' : 'dark';
    try { localStorage.setItem('theme', saved); } catch (err) { /* lasts for this page only */ }
    apply();
  });
})();
