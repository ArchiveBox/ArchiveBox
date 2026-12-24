(() => {
  const find = selector => document.querySelector(selector);
  const buttons = document.querySelectorAll('[data-screen]');
  for (const button of buttons) {
    button.addEventListener('click', () => {
      for (const choice of buttons) choice.setAttribute('aria-pressed', choice === button);
      // Keep the full-resolution links paired with the two visible captures.
      for (const [selector, url] of [['.desktop', button.dataset.screen], ['.phone', button.dataset.phone]]) {
        const link = find('#screens ' + selector);
        link.href = url;
        const image = link.querySelector('img');
        image.alt = button.textContent;
        image.src = url;
      }
    });
  }

  for (const dialog of document.querySelectorAll('dialog')) {
    dialog.addEventListener('click', event => {
      if (event.target !== dialog) return;
      const box = dialog.getBoundingClientRect();
      if (event.clientX < box.left || event.clientX > box.right ||
          event.clientY < box.top || event.clientY > box.bottom) dialog.close();
    });
  }

  const orbit = find('.orbit');
  const motion = find('#motion');
  const lens = find('#lens');
  const ctx = lens.getContext('2d');
  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  let paused, request, lastTime = 0;
  const play = motion.dataset.alt, pause = motion.ariaLabel;
  function setMotion(off) {
    paused = off;
    motion.ariaLabel = off ? play : pause;
    motion.title = motion.ariaLabel;
    motion.querySelector('path').setAttribute('d', off ? 'M7 4L20 12L7 20Z' : 'M8 4v16m8-16v16');
    if (off) orbit.pauseAnimations();
    else orbit.unpauseAnimations();
    cancelAnimationFrame(request);
    if (!off) request = requestAnimationFrame(draw);
  }
  motion.onclick = () => setMotion(!paused);
  reduced.onchange = () => setMotion(reduced.matches);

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
    ctx.strokeStyle = ctx.fillStyle = '#c3d3ff';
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

  function draw(now) {
    if (now - lastTime >= 1000 / 24) {
      time += Math.min(now - lastTime, 100);
      lastTime = now;
      ctx.clearRect(0, 0, innerWidth, innerHeight);
      texture();
    }
    if (!paused) request = requestAnimationFrame(draw);
  }

  function resize() {
    lens.width = innerWidth;
    lens.height = innerHeight;
    texture();
  }
  window.addEventListener('resize', resize);
  setMotion(reduced.matches);
  resize();
})();
