// Keep the print at native resolution when still. During a change of scene,
// sample it on the GPU so every fragment carries its own colour into space.
function createParticles(canvas) {
  if (location.protocol === 'file:') return;
  const gl = canvas.getContext('webgl2', { alpha: true, antialias: false });
  if (!gl) return;

  const program = gl.createProgram();
  function addShader(type, source) {
    const shader = gl.createShader(type);
    gl.shaderSource(shader, source);
    gl.compileShader(shader);
    if (!gl.getShaderParameter(shader, gl.COMPILE_STATUS)) {
      throw Error(gl.getShaderInfoLog(shader));
    }
    gl.attachShader(program, shader);
    gl.deleteShader(shader);
  }
  addShader(gl.VERTEX_SHADER, `#version 300 es
    precision highp float;
    uniform sampler2D artwork;
    uniform vec2 viewport, center;
    uniform float spread, size, ratio;
    out vec4 color;

    // A repeatable path lets scrolling backwards collect the exact same pixels.
    vec3 random3(vec2 uv) {
      vec3 p = fract(uv.xyx * vec3(.1031,.1030,.0973));
      p += dot(p, p.yxz + 33.33);
      return fract((p.xxy+p.yxx)*p.zyx);
    }

    void main() {
      vec2 cell = vec2(gl_VertexID % 240, gl_VertexID / 240);
      vec2 uv = (cell + .5) / 240.;
      vec3 rgb = textureLod(artwork,uv,1.).rgb;
      vec3 seed = random3(cell);
      float stepTime = clamp(abs(spread)*1.6 - seed.x*.58, 0., 1.);
      vec3 pos = vec3(uv - .5, 0.);
      pos += (seed - .5) * vec3(.63,.94,1.5) * stepTime;
      float angle = spread * (1.7 + seed.y);
      pos.xz = mat2(cos(angle),sin(angle),-sin(angle),cos(angle)) * pos.xz;
      pos.y += sign(spread) * stepTime * stepTime * .38;
      float scale = 1. / (1.2 - pos.z) * 1.2;
      vec2 pixel = center + pos.xy * scale * size;
      gl_Position = vec4((pixel / viewport * 2. - 1.) * vec2(1.,-1.), 0., 1.);
      gl_PointSize = max(1.,ratio * size/240. * scale * (1. - .62*stepTime));
      float alpha = smoothstep(0.,.11,abs(spread)) * (1.-smoothstep(.55,1.,abs(spread)));
      color = vec4(rgb * (1.+stepTime), alpha * smoothstep(.03,.16,length(rgb)));
    }`);
  addShader(gl.FRAGMENT_SHADER, `#version 300 es
    precision mediump float;
    in vec4 color;
    out vec4 result;
    void main() { result = color; }`);
  gl.linkProgram(program);
  if (!gl.getProgramParameter(program, gl.LINK_STATUS)) throw Error(gl.getProgramInfoLog(program));
  gl.useProgram(program);
  gl.enable(gl.BLEND);
  gl.blendFuncSeparate(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA, gl.ONE, gl.ONE_MINUS_SRC_ALPHA);
  const uniforms = {};
  for (const name of ['center','viewport','ratio','size','spread']) {
    uniforms[name] = gl.getUniformLocation(program, name);
  }
  const textures = new Map();
  canvas.addEventListener('webglcontextlost', () => canvas.hidden = true);
  return function draw(frames) {
    if (canvas.hidden) return;
    const ratio = Math.min(devicePixelRatio, 2);
    const width = Math.round(innerWidth * ratio), height = Math.round(innerHeight * ratio);
    if (canvas.width !== width || canvas.height !== height) {
      canvas.width = width;
      canvas.height = height;
      gl.viewport(0, 0, width, height);
    }
    gl.clear(gl.COLOR_BUFFER_BIT);
    gl.uniform2f(uniforms.viewport, innerWidth, innerHeight);
    gl.uniform1f(uniforms.ratio, ratio);
    for (const {img, spread, box} of frames) {
      if (!img.complete || !img.naturalWidth) continue;
      if (!textures.has(img.src)) {
        const texture = gl.createTexture();
        gl.bindTexture(gl.TEXTURE_2D, texture);
        gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, img);
        gl.generateMipmap(gl.TEXTURE_2D);
        textures.set(img.src, texture);
      }
      gl.bindTexture(gl.TEXTURE_2D, textures.get(img.src));
      gl.uniform2f(uniforms.center, box.left + box.width/2, box.top + box.height/2);
      gl.uniform1f(uniforms.size, box.width);
      gl.uniform1f(uniforms.spread, spread);
      gl.drawArrays(gl.POINTS, 0, 240 * 240);
    }
  };
}
