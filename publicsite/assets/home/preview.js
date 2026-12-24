(() => {
  const dialog = document.querySelector('#preview');
  const keys = [...document.querySelectorAll('#plugins [data-plugin]')];
  const caption = dialog.querySelector('#caption');
  const close = dialog.querySelector('button');
  const link = dialog.querySelector('a');
  const image = link.querySelector('img');
  const portrait = matchMedia('(max-aspect-ratio: 4/5)');
  let index = 0;

  caption.setAttribute('aria-live', 'polite');
  caption.insertAdjacentHTML('beforebegin', '<i class="stripes"></i>');
  caption.insertAdjacentHTML('afterend', `
    <span class="position"></span>
    <button aria-label="${dialog.dataset.previous}" aria-keyshortcuts="ArrowLeft"><svg><use href="#arrow"/></svg></button>
    <button aria-label="${dialog.dataset.next}" aria-keyshortcuts="ArrowRight"><svg><use href="#arrow"/></svg></button>
  `);
  const [previous, next] = dialog.querySelectorAll('[aria-keyshortcuts]');

  function show(i) {
    index = (i + keys.length) % keys.length;
    const key = keys[index];
    const name = key.dataset.plugin;
    caption.textContent = name;
    dialog.querySelector('.position').textContent = `${index + 1} / ${keys.length}`;
    // ArchiveBox publishes actual phone captures alongside the desktop images.
    // Use the matching layout so the archived page stays readable when rotated.
    link.href = portrait.matches ? key.href.replace('-desktop.png', '-mobile.png') : key.href;
    link.setAttribute('aria-label', name);
    image.alt = name;
    image.src = link.href;
  }

  keys.forEach((key, i) => {
    key.setAttribute('aria-haspopup', 'dialog');
    key.addEventListener('click', event => {
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      show(i);
      // WebKit does not focus clicked links, so give the dialog a return target.
      key.focus({ preventScroll: true });
      dialog.showModal();
    });
  });

  portrait.addEventListener('change', () => {
    if (dialog.open) show(index);
  });
  close.addEventListener('click', () => dialog.close());
  previous.addEventListener('click', () => show(index - 1));
  next.addEventListener('click', () => show(index + 1));

  // A horizontal swipe changes the capture. Leave scrolling and pinch zoom native.
  let start;
  link.addEventListener('touchstart', event => {
    start = event.touches.length === 1 ? event.touches[0] : null;
  }, { passive: true });
  link.addEventListener('touchend', event => {
    if (!start) return;
    const end = event.changedTouches[0];
    const dx = end.clientX - start.clientX;
    if (Math.abs(dx) > Math.max(48, Math.abs(end.clientY - start.clientY))) {
      show(index - Math.sign(dx));
    }
  });

  dialog.addEventListener('keydown', event => {
    if (event.metaKey || event.ctrlKey || event.altKey) return;
    if (event.key === 'ArrowLeft') show(index - 1);
    else if (event.key === 'ArrowRight') show(index + 1);
    else if (event.key === 'Home') show(0);
    else if (event.key === 'End') show(keys.length - 1);
    else return;
    event.preventDefault();
    event.stopPropagation();
  });
})();
