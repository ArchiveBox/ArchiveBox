/* Run before the homepage paints so old section links go straight to their pages. */
(() => {
  const script = document.currentScript;
  if (!script) return;
  const base = new URL('.', script.src);
  const languages = [
    ['en', '🇬🇧', 'English', 'Choose language'],
    ['es', '🇪🇸', 'Español', 'Elegir idioma'],
    ['fr', '🇫🇷', 'Français', 'Choisir la langue'],
    ['zh', '🇨🇳', '中文', '选择语言'],
    ['ru', '🇷🇺', 'Русский', 'Выбрать язык'],
    ['ar', '🇸🇦', 'العربية', 'اختر اللغة'],
  ];
  const codes = languages.map(([code]) => code);
  const path = location.pathname.slice(base.pathname.length).replace(/index\.html$/, '');
  const parts = path.split('/');
  const current = codes.includes(parts[0]) ? parts.shift() : 'en';
  const page = parts.join('/');
  const key = `archivebox-language:${base.pathname}`;
  const target = (code, destination = page) => {
    const url = new URL(location.href);
    url.pathname = base.pathname + (code === 'en' ? '' : `${code}/`) + destination;
    if (url.searchParams.has('lang')) url.searchParams.delete('lang');
    return url;
  };

  // A hash-only navigation reuses the document, so also handle old links
  // followed after the homepage has loaded. Keep all other home anchors local.
  function redirectSection(code) {
    let id;
    try { id = decodeURIComponent(location.hash.slice(1)); } catch { return false; }
    let section = id;
    if (id.startsWith('install') || id === 'apt' || id === 'pip-uv') section = 'install';
    if (id === 'marquee') section = 'features';
    if (!['features', 'use-cases', 'install', 'configuration', 'inputs-and-outputs', 'layout-security', 'background'].includes(section)) return false;
    location.replace(target(code, section + '/'));
    return true;
  }

  // Explicit language URLs always win; only the original entry page detects.
  let preferred = current;
  if (!path) {
    let saved;
    try { saved = localStorage.getItem(key); } catch { /* Storage is optional. */ }
    const detected = (navigator.languages || [navigator.language])
      .map(language => language.toLowerCase().split('-')[0])
      .find(language => codes.includes(language));
    const requested = new URL(location.href).searchParams.get('lang');
    preferred = codes.includes(requested) ? requested : codes.includes(saved) ? saved : detected || 'en';
  }
  if (!page) {
    if (redirectSection(preferred)) return;
    if (preferred !== current) return location.replace(target(preferred));
    window.addEventListener('hashchange', () => redirectSection(current));
  }
  const active = languages.find(([code]) => code === current);
  const style = document.createElement('style');
  style.textContent = `
    .abx-language{position:relative;flex:0 0 auto;direction:ltr;font:13px/1.4 system-ui,sans-serif;color:#4d424b;letter-spacing:normal}
    .abx-language>summary{display:flex;align-items:center;justify-content:center;gap:5px;min-width:52px;min-height:36px;padding:4px;cursor:pointer;list-style:none;border-radius:6px;white-space:nowrap}
    .abx-language>summary::-webkit-details-marker{display:none}
    .abx-language>summary:hover{background:#f4e8ed}
    .abx-language>summary:focus-visible,.abx-language a:focus-visible{outline:2px solid #9b2854;outline-offset:2px}
    .abx-language .abx-language-flag{font-size:18px;line-height:1}
    .abx-language .abx-language-options{position:absolute;right:0;top:100%;z-index:1100;min-width:160px;padding:6px;background:#fcfaf7;color:#28252a;border:1px solid #ded4d8;border-radius:8px;box-shadow:0 6px 24px #28252a20;text-align:left}
    .abx-language .abx-language-options a{display:flex;gap:9px;align-items:center;margin:0;padding:8px 10px;border-radius:4px;color:#4d424b;text-decoration:none;font:14px/1.4 system-ui,sans-serif;white-space:nowrap}
    .abx-language .abx-language-options a:hover,.abx-language a[aria-current=page]{background:#f4e8ed}
    .abx-language-fallback{position:fixed;right:12px;top:10px;z-index:1000;background:#fcfaf7;border:1px solid #ded4d8;border-radius:8px}
    html[dir=rtl] .abx-header{direction:ltr}
    html[dir=rtl] main{direction:rtl;text-align:right}
    html[dir=rtl] pre,html[dir=rtl] code{direction:ltr;unicode-bidi:isolate}
  `;
  document.head.append(style);
  const menu = document.createElement('details');
  menu.className = 'abx-language';
  const summary = document.createElement('summary');
  summary.setAttribute('aria-label', `${active[3]}: ${active[2]}`);
  summary.title = active[3];
  const flag = document.createElement('span');
  flag.className = 'abx-language-flag';
  flag.setAttribute('aria-hidden', 'true');
  flag.textContent = active[1];
  const codeLabel = document.createElement('span');
  codeLabel.textContent = current.toUpperCase();
  summary.append(flag, codeLabel);
  const options = document.createElement('div');
  options.className = 'abx-language-options';
  for (const [code, emoji, name] of languages) {
    const link = document.createElement('a');
    link.href = target(code).href;
    link.lang = code;
    link.hreflang = code;
    if (code === current) link.setAttribute('aria-current', 'page');
    link.textContent = `${emoji} ${name}`;
    link.addEventListener('click', () => {
      try { localStorage.setItem(key, code); } catch {
        const url = target(code);
        url.searchParams.set('lang', code);
        link.href = url.href;
      }
    });
    options.append(link);
  }
  menu.append(summary, options);
  const fitMenu = () => {
    if (!menu.open) return;
    options.style.transform = '';
    const bounds = options.getBoundingClientRect();
    const shift = Math.max(8 - bounds.left, Math.min(0, innerWidth - 8 - bounds.right));
    options.style.transform = `translateX(${shift}px)`;
  };
  summary.addEventListener('click', event => {
    event.preventDefault();
    menu.open = !menu.open;
    fitMenu();
  });
  menu.addEventListener('toggle', fitMenu);
  window.addEventListener('resize', fitMenu);
  // The header follows this script in the document.
  document.addEventListener('DOMContentLoaded', () => {
    const nav = document.querySelector('.abx-header .abx-nav');
    if (nav) nav.append(menu);
    else { menu.classList.add('abx-language-fallback'); document.body.append(menu); }
  });
  window.addEventListener('hashchange', () => {
    for (const link of options.children) link.href = target(link.lang).href;
  });
  document.addEventListener('click', event => { if (!menu.contains(event.target)) menu.open = false; });
  menu.addEventListener('keydown', event => {
    if (event.key === 'Escape') { menu.open = false; summary.focus(); }
  });
})();
