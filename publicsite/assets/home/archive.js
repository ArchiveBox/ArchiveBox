(() => {
  const find = selector => document.querySelector(selector);
  const sections = [...document.querySelectorAll('main > section')];
  const pages = [...document.querySelectorAll('.timeline nav a')];
  const art = [...document.querySelectorAll('.art')];
  const [hero, monitor, disc] = art;
  const reel = find('.reel');
  const frames = [...reel.querySelectorAll('[aria-pressed]')];
  const orbit = find('.orbit');
  const snapshots = find('#snapshots');
  const restore = find('#restore');
  const motion = find('#motion');
  const full = find('#full');
  const next = find('#next');
  const lens = find('#lens');
  const ctx = lens.getContext('2d');
  // Keep the site usable on browsers that disable accelerated graphics.
  let render;
  try { render = createParticles(find('#particles')); }
  catch (error) { console.warn(error); }
  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  let paused, current = -1, selected = 0, elapsed = 0;
  let transition, pointer, lastTime, request, painted = false;

  const play = motion.dataset.alt, pause = motion.ariaLabel;
  const enter = full.ariaLabel, exit = full.dataset.alt;
  function setMotion(off) {
    paused = off;
    document.documentElement.classList.toggle('paused', off);
    document.documentElement.classList.toggle('playing', !off);
    motion.ariaLabel = off ? play : pause;
    motion.title = motion.ariaLabel;
    motion.querySelector('path').setAttribute('d', off ? 'M7 4L20 12L7 20Z' : 'M8 4v16m8-16v16');
    if (off) orbit.pauseAnimations();
    else orbit.unpauseAnimations();
    schedule();
  }
  motion.onclick = () => setMotion(!paused);
  reduced.onchange = () => setMotion(reduced.matches);
  full.hidden = !document.fullscreenEnabled;
  full.onclick = () => document.fullscreenElement ? document.exitFullscreen() : document.documentElement.requestFullscreen();
  document.onfullscreenchange = () => {
    const active = !!document.fullscreenElement;
    full.title = full.ariaLabel = active ? exit : enter;
    full.querySelector('path').setAttribute('d', active
      ? 'M9 3v6H3m18 0h-6V3m0 18v-6h6M3 15h6v6'
      : 'M3 9V3h6m6 0h6v6m0 6v6h-6m-6 0H3v-6');
  };

  for (const dialog of document.querySelectorAll('dialog')) {
    dialog.addEventListener('click', event => {
      if (event.target !== dialog) return;
      const box = dialog.getBoundingClientRect();
      if (event.clientX < box.left || event.clientX > box.right ||
          event.clientY < box.top || event.clientY > box.bottom) dialog.close();
    });
    dialog.addEventListener('close', schedule);
  }

  function change(img, update) {
    // Always settle the previous selection first, including rapid key presses.
    transition?.update?.();
    transition = null;
    pointer = null;
    if (paused) update();
    else transition = {img, update, start: performance.now()};
    schedule();
  }
  function select(i) {
    selected = (i + frames.length) % frames.length;
    const frame = frames[selected];
    const image = frame.querySelector('img');
    elapsed = 0;
    frames.forEach(item => item.ariaPressed = String(item === frame));
    if (image.src === hero.src && !transition) return;
    change(hero, () => {
      hero.src = image.getAttribute("src");
      hero.alt = image.alt;
      orbit.style.display = image === frames[0].querySelector("img") ? '' : 'none';
    });
  }
  frames.forEach((frame, i) => frame.onclick = () => select(i));
  reel.firstElementChild.onclick = () => select(selected - 1);
  reel.lastElementChild.onclick = () => select(selected + 1);
  document.addEventListener('keydown', event => {
    if (current || event.altKey || event.metaKey || event.ctrlKey || find('dialog[open]')) return;
    if (event.key === 'ArrowRight') select(selected + 1);
    if (event.key === 'ArrowLeft') select(selected - 1);
  });

  restore.onclick = () => change(monitor, () => {
    const lost = snapshots.classList.toggle('lost');
    restore.ariaPressed = String(!lost);
  });
  monitor.parentElement.onclick = () => restore.click();
  disc.parentElement.onclick = () => find('.keys a').click();
  let start, pressed;
  const gallery = hero.parentElement;
  gallery.addEventListener('pointerdown', e => { start = e.clientX; pressed = e.timeStamp; });
  gallery.addEventListener('pointerup', e => {
    if (e.target.closest('.reel') || (e.pointerType === 'touch' && e.timeStamp - pressed > 320)) return;
    const dx = e.clientX - start;
    select(selected + (dx > 32 ? -1 : 1));
  });

  // The loupe is a live crop, so its connector stays attached while the print
  // floats. Pixel sampling and scanlines echo a magnified CRT phosphor grid.
  for (const img of art) {
    function inspect(e) {
      pointer = e.target.closest('.reel') ? null :
        {img, x: e.clientX, y: e.clientY};
      schedule();
    }
    img.parentElement.addEventListener('pointerdown', inspect);
    img.parentElement.addEventListener('pointermove', inspect);
    img.parentElement.addEventListener('pointerleave', () => { pointer = null; schedule(); });
  }
  function magnify({img, x, y}) {
    const box = img.getBoundingClientRect();
    if (!img.naturalWidth || box.width < 190) return;
    const size = Math.min(155, box.width * .33, innerWidth * .255);
    const sample = size / 4;
    const dir = x < innerWidth / 2 ? 1 : -1;
    const left = x + dir * size * .84;
    const top = Math.min(innerHeight-size-42, Math.max(52, y-size*1.2));
    const scale = img.naturalWidth / box.width;
    ctx.save();
    ctx.lineWidth = 1;
    ctx.strokeStyle = '#fff9';
    ctx.strokeRect(x-sample/2, y-sample/2, sample, sample);
    ctx.beginPath();
    for (const sign of [-1, 1]) {
      ctx.moveTo(x+dir*sample/2, y+sign*sample/2);
      ctx.lineTo(left, top + (sign+1)*size/2);
    }
    ctx.stroke();
    const dx = dir > 0 ? left : left-size;
    ctx.fillStyle = '#100d16';
    ctx.fillRect(dx, top, size, size);
    ctx.imageSmoothingEnabled = false;
    ctx.filter = 'contrast(150%) saturate(180%)';
    ctx.drawImage(img, (x-box.x-sample/2)*scale, (y-box.y-sample/2)*scale, sample*scale, sample*scale, dx, top, size, size);
    ctx.filter = 'none';
    ctx.fillStyle = '#08031477';
    for (let i=0; i<size; i+=4) ctx.fillRect(dx, top+i, size, 1.6);
    ctx.strokeRect(dx, top, size, size);
    ctx.fillStyle = '#fff7e7';
    ctx.font = '11px monospace';
    ctx.fillText('4×', dx, top - 7);
    ctx.restore();
  }

  const video = find('#screens video');
  const screens = find('.switches');
  const desktop = find('.desktop'), phone = find('.phone');
  const assetsURL = new URL('.', video.poster);
  screens.addEventListener('click', event => {
    const choice = event.target.closest('button');
    if (!choice) return;
    for (const button of screens.children) button.ariaPressed = String(choice === button);
    const {video: clip, screen, phone: mobile} = choice.dataset;
    video.pause();
    video.hidden = !clip;
    desktop.hidden = phone.hidden = !!clip;
    if (clip) {
      video.poster = new URL(clip + '.jpg', assetsURL);
      video.src = new URL(clip + '.mp4', assetsURL);
      video.play().catch(() => video.focus());
    } else {
      // NASA captures live alongside the artwork. The admin views follow the restored gallery.
      for (const [frame, file] of [[desktop, screen], [phone, mobile]]) {
        frame.href = file;
        frame.firstElementChild.src = frame.href;
        frame.firstElementChild.alt = choice.textContent;
      }
    }
  });

  function navigate(index) {
    current = index;
    document.body.classList.toggle('light', current === 2);
    pages.forEach((page,i) => {
      if (i === index) page.setAttribute('aria-current','location');
      else page.removeAttribute('aria-current');
    });
    const last = index === sections.length - 1;
    const labels = next.querySelectorAll('span');
    labels[0].hidden = last;
    labels[1].hidden = !last;
    if (index !== 3) video.pause();
    next.href = pages[last ? 0 : index + 1].hash;
    next.ariaLabel = labels[Number(last)].textContent;
    next.querySelector('svg').style.rotate = last ? '-90deg' : '90deg';
  }

  const stars = Array.from({length: 210}, () => ({
    x: Math.random(), y: Math.random(), z: Math.random(), phase: Math.random() * 6.28
  }));
  let time = 0;
  // A golden-angle spiral avoids a visible tile seam. Travelling waves turn
  // the same points through nested stars and polygons, like a print rosette.
  const shapes = [3,4,5,6,7].map(sides => {
    const shape = new Path2D();
    for (let k = 0; k < sides*2; k++) {
      const a = k * Math.PI / sides;
      const r = k % 2 ? (sides === 3 ? .5 : .57) : 1;
      shape.lineTo(r * Math.cos(a), r * Math.sin(a));
    }
    shape.closePath();
    return shape;
  });
  let cursor;
  window.addEventListener('pointermove', event => {
    if (event.pointerType === 'mouse') cursor = {x:event.clientX, y:event.clientY, time};
  }, {passive:true});

  function texture() {
    const small = innerWidth < 740;
    const count = small ? 96 : 216;
    const radius = Math.min(innerWidth * (small ? .52 : .32), innerHeight * .53, 680);
    const scale = radius / Math.sqrt(count);
    const clock = time / 2100;
    ctx.save();
    // Keep the strongest contrast outside the reading area and the print.
    ctx.strokeStyle = ctx.fillStyle = ['#c3d3ff','#ffc8a8','#66371d','#e6cdff','#ffebad'][current];
    for (const mirror of [1,-1]) {
      const cx = mirror === 1 ? 0 : innerWidth;
      const cy = mirror === 1 ? innerHeight : 0;
      for (let n=1; n<=count; n++) {
        const d = Math.sqrt(n/count);
        const angle = (n * 2.39996323 % (Math.PI/2)) + Math.sin(clock*.45 + 4*d)*.085;
        const wave = Math.sin(d*14-clock*2 + Math.sin(3*angle+clock));
        const x = cx + mirror * Math.abs(Math.cos(angle)) * d * radius;
        const y = cy - mirror * Math.abs(Math.sin(angle)) * d * radius;
        const touch = cursor && !paused ? Math.max(0,1-(time-cursor.time)/1800) *
          Math.max(0,1-Math.hypot(cursor.x-x,cursor.y-y)/135) : 0;
        const r = scale * (.23 + .07*wave + .12*touch);
        const shape = shapes[n % shapes.length];
        ctx.save();
        ctx.translate(x,y);
        ctx.rotate(angle + wave*.8 + mirror*clock*.5 + touch*2);
        ctx.scale(r,r);
        ctx.lineWidth = 1/r;
        ctx.globalAlpha = ((1-d*d)**2 * (.125 + .054*wave) + .25*touch) * (small ? .77 : 1);
        ctx.stroke(shape);
        const inset = .48 + .28*Math.cos(13*d + clock*2.5);
        ctx.scale(inset,inset);
        if (wave > .28) ctx.fill(shape);
        else ctx.stroke(shape);
        ctx.restore();
      }
    }
    ctx.restore();
  }

  function dust() {
    for (const star of stars) {
      const x = (star.x * innerWidth + time * star.z * .002) % innerWidth;
      const y = (star.y * innerHeight + innerHeight - (time*.002+scrollY*.095)*star.z) % innerHeight;
      const bright = (Math.sin(time*.0014+star.phase)+1)*.25;
      const r = .48 + star.z * 1.3;
      ctx.fillStyle = current === 4 ? '#ffdb90' : '#e8ebff';
      ctx.globalAlpha = (.12 + bright) * star.z;
      ctx.fillRect(x,y,r,r);
      if (star.z > .96) {
        ctx.fillRect(x-3,y,7,1);
        ctx.fillRect(x,y-3,1,7);
      }
    }
    ctx.globalAlpha = 1;
  }


  // Place light on the actual glass and contact points in each print. The
  // highlights stay registered while the artwork moves and the window resizes.
  const highlights = {
    'globe.webp': [[.273,.17],[.82,.155],[.605,.845]],
    'forest.webp': [[.255,.381],[.734,.58],[.573,.786]],
    'floppy.webp': [[.455,.52],[.67,.708],[.18,.827]],
    'camera.webp': [[.49,.044],[.74,.24]],
    'book.webp': [[.404,.46],[.32,.636],[.729,.24]],
    'tape.webp': [[.3,.306],[.76,.24],[.91,.575]],
    'snapshot.webp': [[.63,.31],[.62,.45],[.397,.555]],
    'disc.webp': [[.234,.16],[.825,.48],[.314,.866]]
  };
  function glint(img) {
    const points = highlights[img.getAttribute('src').split('/').pop()];
    if (!points) return;
    const box = img.getBoundingClientRect();
    ctx.save();
    ctx.globalCompositeOperation = 'lighter';
    for (const [i,[x,y]] of points.entries()) {
      const pulse = Math.max(0, Math.sin(time * .0018 + i * 2.09)) ** 7;
      if (pulse < .05) continue;
      ctx.save();
      ctx.translate(box.x + x*box.width, box.y + y*box.height);
      ctx.rotate(.22 + pulse*.28);
      ctx.globalAlpha = pulse * .88;
      const r = box.width * .053;
      const light = ctx.createRadialGradient(0,0,0,0,0,r);
      light.addColorStop(0,'#fffbe2');
      light.addColorStop(.22,'#ffecb370');
      light.addColorStop(1,'#ffd4b100');
      ctx.fillStyle = light;
      ctx.fillRect(-r,-r,r*2,r*2);
      for (let j=0; j<4; j++) {
        ctx.rotate(Math.PI/2);
        ctx.beginPath();
        ctx.moveTo(-1.6,0);
        ctx.lineTo(0,r);
        ctx.lineTo(1.6,0);
        ctx.fillStyle = '#fffdf0ca';
        ctx.fill();
      }
      ctx.restore();
    }
    ctx.restore();
  }
  // Native scrolling owns the timeline. Use actual section bounds because a
  // narrow device, large type or short landscape screen can exceed one viewport.
  function draw(now) {
    request = null;
    // Limit the idle film grain to cinema cadence on high refresh rate displays.
    if (!paused && !transition && !pointer && now - lastTime < 32) { schedule(); return; }
    const dt = Math.min(now - (lastTime ?? now), 60);
    lastTime = now;
    const boxes = sections.map(s => s.getBoundingClientRect());
    const midpoint = innerHeight / 2;
    const index = boxes.findIndex(box => box.bottom > midpoint);
    if (index !== current && index >= 0) navigate(index);
    document.body.classList.toggle("at-footer", boxes.at(-1).bottom < innerHeight - 24);
    const idle = document.hidden || find('dialog[open]');
    if (!paused && !idle) {
      time += dt;
      if (!current && !pointer && !reel.matches(':hover, :focus-within')) {
        elapsed += dt;
        if (elapsed >= 11000) select(selected + 1);
      }
    }
    reel.style.setProperty('--time', (elapsed/110) + '%');
    ctx.clearRect(0,0,innerWidth,innerHeight);
    texture();
    if (current !== 2) dust();
    const cloud = [];
    for (const [i,img] of art.entries()) {
      const box = boxes[i];
      const distance = Math.min(0, box.bottom-Math.min(innerHeight,box.height)) + Math.max(box.top,0);
      let spread = paused ? 0 : Math.max(-1, Math.min(1, distance / (innerHeight*.7)));
      if (transition?.img === img) {
        const t = paused ? 1 : Math.min(1,(now-transition.start)/940);
        if (t >= .5 && transition.update) {
          transition.update();
          transition.update = null;
        }
        spread = (t < .5 ? 1 : -1) * .78 * Math.sin(t*Math.PI) ** 2;
        if (t === 1) transition = null;
      }
      const opacity = Math.max(0, 1 - Math.abs(spread) * (render ? 6 : 1));
      img.style.opacity = opacity;
      if (img === hero) orbit.style.opacity = opacity;
      if (img === monitor) find('.error').style.opacity = opacity;
      if (Math.abs(spread) > .001 && Math.abs(spread) < 1) {
        cloud.push({img,spread,box:img.getBoundingClientRect()});
      }
    }
    if (painted || cloud.length) render?.(cloud);
    painted = !!cloud.length;
    if (!paused && !transition && art[current] && (current !== 1 || !snapshots.classList.contains("lost")) && !painted) glint(art[current]);
    if (pointer && !transition && !idle) magnify(pointer);
    if (!paused && !idle) schedule();
  }
  function schedule() {
    if (!request) request = requestAnimationFrame(draw);
  }
  function resize() {
    const ratio = Math.min(devicePixelRatio, 2);
    lens.width = innerWidth * ratio;
    lens.height = innerHeight * ratio;
    ctx.scale(ratio, ratio);
    schedule();
  }
  window.addEventListener('resize', resize);
  window.addEventListener('scroll', () => { pointer = null; schedule(); }, {passive:true});
  document.addEventListener('visibilitychange', schedule);
  resize();
  setMotion(reduced.matches);
})();
