/* Accelerator dark mode (v1) — universal inversion with media re-inversion.
   One include per page: <script src="/static/dark.js" defer></script>.
   Persists in localStorage('ap-theme'); defaults to the OS preference.
   v1 note: root-filter inversion is the pragmatic whole-app approach (the
   design system hardcodes light hexes across ~10 templates); photos, video,
   canvases and iframes are re-inverted so they render true. */
(function () {
  var KEY = 'ap-theme';
  var css = [
    'html.ap-dark{filter:invert(1) hue-rotate(180deg);background:#0E0E10}',
    'html.ap-dark body{background:#0E0E10}',
    /* media renders true colours */
    'html.ap-dark img,html.ap-dark video,html.ap-dark iframe,html.ap-dark canvas,',
    'html.ap-dark [data-nodark]{filter:invert(1) hue-rotate(180deg)}',
    /* the toggle itself */
    '#ap-darkbtn{position:fixed;right:14px;bottom:14px;z-index:99999;width:38px;height:38px;',
    'border-radius:50%;border:1px solid #D8D8D8;background:#fff;color:#444;font-size:17px;',
    'cursor:pointer;box-shadow:0 2px 10px rgba(0,0,0,.18);line-height:1;padding:0}',
    '#ap-darkbtn:hover{border-color:#57068C}'
  ].join('\n');
  var style = document.createElement('style');
  style.textContent = css;
  document.documentElement.appendChild(style);

  function on() { return document.documentElement.classList.contains('ap-dark'); }
  function apply(dark) {
    document.documentElement.classList.toggle('ap-dark', dark);
    var b = document.getElementById('ap-darkbtn');
    if (b) { b.textContent = dark ? '☀' : '☾'; b.title = dark ? 'Light mode' : 'Dark mode'; }
  }
  var saved = null;
  try { saved = localStorage.getItem(KEY); } catch (e) {}
  apply(saved ? saved === 'dark'
              : !!(window.matchMedia && matchMedia('(prefers-color-scheme: dark)').matches));

  function mount() {
    if (document.getElementById('ap-darkbtn') || !document.body) return;
    var b = document.createElement('button');
    b.id = 'ap-darkbtn'; b.type = 'button'; b.setAttribute('aria-label', 'Toggle dark mode');
    b.addEventListener('click', function () {
      var dark = !on();
      apply(dark);
      try { localStorage.setItem(KEY, dark ? 'dark' : 'light'); } catch (e) {}
    });
    document.body.appendChild(b);
    apply(on());
  }
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', mount);
  } else { mount(); }
})();
