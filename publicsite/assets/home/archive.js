(() => {
  const find = selector => document.querySelector(selector);
  const devices = [...document.querySelectorAll('.devices a')];
  let nextCapture = 1, captureTimer;
  function advanceCapture() {
    // Keep the target stable while a keyboard user is on either link.
    if (document.hidden || devices.includes(document.activeElement)) return;
    const pair = devices.map(link => link.children[nextCapture]);
    nextCapture = (nextCapture + 1) % devices[0].childElementCount;
    // A slow or missing capture should never leave either frame blank.
    if (pair.some(image => !image.complete || !image.naturalWidth)) return;
    for (const image of pair) {
      const link = image.parentElement;
      link.querySelector('img:not([aria-hidden])').setAttribute('aria-hidden', 'true');
      image.removeAttribute('aria-hidden');
      link.href = image.src;
    }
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
  const lens = find('#lens');
  const ctx = lens.getContext('2d');
  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  let request, lastTime = 0;
  // Apply changes to the system preference without reloading the page.
  function updateMotion() {
    clearInterval(captureTimer);
    // Muted videos autoplay even when the browser requires a gesture for
    // other media. Keep the demos playable without running three decoders.
    for (const video of document.querySelectorAll('.examples video')) {
      const autoplay = !reduced.matches;
      if (video.autoplay === autoplay) continue;
      video.autoplay = autoplay;
      video.controls = !autoplay;
      video.preload = autoplay ? 'auto' : 'none';
      video.load();
    }
    if (reduced.matches) {
      orbit.pauseAnimations();
      cancelAnimationFrame(request);
    } else {
      orbit.unpauseAnimations();
      captureTimer = setInterval(advanceCapture, 5000);
      request = requestAnimationFrame(draw);
    }
  }
  reduced.addEventListener('change', updateMotion);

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
    ctx.strokeStyle = ctx.fillStyle = '#946343';
    for (const mirror of [1,-1]) {
      const cx = mirror === 1 ? 0 : innerWidth;
      const cy = mirror === 1 ? innerHeight : 0;
      for (let n=1; n<=count; n++) {
        const d = Math.sqrt(n/count);
        const angle = (n * 2.39996323 % (Math.PI/2)) + Math.sin(clock*.45 + 4*d)*.085;
        const wave = Math.sin(d*14-clock*2 + Math.sin(3*angle+clock));
        const x = cx + mirror * Math.abs(Math.cos(angle)) * d * radius;
        const y = cy - mirror * Math.abs(Math.sin(angle)) * d * radius;
        const touch = cursor && !reduced.matches ? Math.max(0,1-(time-cursor.time)/1800) *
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
    request = requestAnimationFrame(draw);
  }

  function resize() {
    lens.width = innerWidth;
    lens.height = innerHeight;
    texture();
  }
  window.addEventListener('resize', resize);
  updateMotion();
  resize();
})();
