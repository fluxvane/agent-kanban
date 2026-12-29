"use strict";
/* Home page, rendering: one canvas that draws lit slabs in a studio, with their shadow and reflection on the floor.
   Everything spatial on the page is such a slab: a task, an agent, a dependency. HomeStage.create(canvas) picks WebGL2, else a flat-shaded 2D
   canvas with the same draw() call, so the scenes never ask which one they got.

   draw(camera, boxes, count): camera = {eye, look, fov}; boxes = Float32Array, STRIDE numbers per box:
   centre x y z, size x y z, colour r g b, colour of the edge light r g b, cell of HomeCards (-1: plain, -2: a line of light). It draws once; the caller owns the loop. */
const HomeStage = (() => {
  const STRIDE = 13;
  const FOG = [0.16, 0.176, 0.194]; // the horizon, for the 2D fallback

  // ---- 4x4 matrices, column-major
  const mul = (a, b) => {
    const o = new Float32Array(16);
    for (let c = 0; c < 4; c++) for (let r = 0; r < 4; r++) for (let k = 0; k < 4; k++) o[c * 4 + r] += a[k * 4 + r] * b[c * 4 + k];
    return o;
  };
  const sub = (a, b) => [a[0] - b[0], a[1] - b[1], a[2] - b[2]];
  const cross = (a, b) => [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]];
  const dot = (a, b) => a[0] * b[0] + a[1] * b[1] + a[2] * b[2];
  const unit = (a) => {
    const l = Math.hypot(...a) || 1;
    return [a[0] / l, a[1] / l, a[2] / l];
  };
  function viewProjection({ eye, look, fov }, aspect) {
    const near = 0.1;
    const far = 60;
    // fov is the vertical angle on a wide screen; a narrow one widens it, so the subject stays in the frame
    const f = 1 / Math.tan((fov * Math.PI) / 360) / Math.max(1, 1.25 / aspect);
    const z = unit(sub(eye, look));
    const x = unit(cross([0, 1, 0], z));
    const y = cross(z, x);
    const view = [x[0], y[0], z[0], 0, x[1], y[1], z[1], 0, x[2], y[2], z[2], 0, -dot(x, eye), -dot(y, eye), -dot(z, eye), 1];
    // the directions to the middle and the edges of the picture, for the background
    const basis = [z.map((v) => -v), x.map((v) => (v * aspect) / f), y.map((v) => v / f)];
    const proj = [f / aspect, 0, 0, 0, 0, f, 0, 0, 0, 0, (far + near) / (near - far), -1, 0, 0, (2 * far * near) / (near - far), 0];
    return [mul(proj, view), basis];
  }

  /** The sun sees a square around the point the camera looks at. */
  function sunMatrix(look) {
    const [x, z] = [look[0], look[2]];
    const from = unit([-0.72, 0.66, 0.24]).map((v) => v * 24);
    const forward = unit(from);
    const right = unit(cross([0, 1, 0], forward));
    const up = cross(forward, right);
    const eye = [x + from[0], from[1], z + from[2]];
    const r = 13;
    const view = [right[0], up[0], forward[0], 0, right[1], up[1], forward[1], 0, right[2], up[2], forward[2], 0, -dot(right, eye), -dot(up, eye), -dot(forward, eye), 1];
    return mul([1 / r, 0, 0, 0, 0, 1 / r, 0, 0, 0, 0, -2 / 46, 0, 0, 0, -48 / 46, 1], view);
  }

  // ---- WebGL2. Colours are given as on screen (sRGB), light is added up in linear space.
  const COMMON = `
  vec3 lin(vec3 c) { return pow(c, vec3(2.2)); }
  // the studio behind everything: lighter at the horizon, dark overhead
  vec3 studio(float up) { return mix(vec3(0.017, 0.021, 0.027), vec3(0.0048, 0.0055, 0.0065), smoothstep(-0.02, 0.34, up)); }
  vec3 screen(vec3 c, vec2 at) {
    c = c * (1.0 + c * 0.12) / (1.0 + c * 0.55);
    float grain = fract(sin(dot(at, vec2(12.9898, 78.233))) * 43758.5453) - 0.5;
    return pow(c, vec3(1.0 / 2.2)) + grain / 128.0; // the grain hides banding in the dark
  }`;
  // A rounded, bevelled slab. `ring` is the corner it belongs to and the direction out of it; the thin side is z for a
  // standing card and y for a lying one.
  const SLAB = `
  in vec4 ring; in vec4 rim;
  in vec3 centre; in vec3 size; in vec3 colour; in vec3 edge; in float cell;
  void shape(out vec3 p, out vec3 n, out vec3 local) {
    bool lying = size.y < size.z;
    vec3 s = lying ? size.xzy : size;
    float bevel = min(0.022, s.z * 0.3);
    float r = min(0.11, min(s.x, s.y) * 0.5);
    vec2 flatPart = ring.xy * (s.xy * 0.5 - r) + ring.zw * (r - bevel * rim.x);
    vec3 q = vec3(flatPart, rim.y * (s.z * 0.5 - bevel * (1.0 - rim.x)));
    vec3 m = normalize(vec3(ring.zw * rim.z, rim.w));
    local = lying ? vec3(q.x, q.z, -q.y) : q;
    n = lying ? vec3(m.x, m.z, -m.y) : m;
    p = centre + local;
  }`;
  const BOX_VERTEX = `#version 300 es
  ${SLAB}
  uniform mat4 vp; uniform mat4 sun; uniform float side;
  out vec3 vPos; out vec3 vNormal; out vec3 vLocal; out vec4 vSun; out float vBevel;
  flat out vec3 vSize; flat out vec3 vColour; flat out vec3 vEdge; flat out float vCell;
  void main() {
    vec3 p, n, local;
    shape(p, n, local);
    vPos = p; vNormal = n; vLocal = local; vSize = size; vColour = colour; vEdge = edge; vCell = cell;
    vBevel = rim.z * max(rim.w, 0.0);
    vSun = sun * vec4(p + n * 0.02, 1.0);
    gl_Position = vp * vec4(p.x, p.y * side, p.z, 1.0);
  }`;
  const LIGHT = `
  uniform highp sampler2DShadow shade; uniform float shadows;
  const vec3 KEY = vec3(-0.72, 0.66, 0.24);
  float lit(vec4 at) {
    if (shadows < 0.5) return 1.0;
    vec3 q = at.xyz * 0.5 + 0.5;
    if (any(lessThan(q, vec3(0.0))) || any(greaterThan(q, vec3(1.0)))) return 1.0;
    float turn = fract(sin(dot(gl_FragCoord.xy, vec2(12.9898, 78.233))) * 43758.5453) * 6.283;
    mat2 spin = mat2(cos(turn), sin(turn), -sin(turn), cos(turn));
    float sum = 0.0;
    for (int i = 0; i < 9; i++) {
      float r = sqrt((float(i) + 0.5) / 9.0) * 0.0042;
      float a = float(i) * 2.4;
      sum += texture(shade, vec3(q.xy + spin * vec2(cos(a), sin(a)) * r, q.z - 0.0016));
    }
    return sum / 9.0;
  }`;
  const BOX_FRAGMENT = `#version 300 es
  precision highp float;
  in vec3 vPos; in vec3 vNormal; in vec3 vLocal; in vec4 vSun; in float vBevel;
  flat in vec3 vSize; flat in vec3 vColour; flat in vec3 vEdge; flat in float vCell;
  uniform vec3 eye; uniform float side; uniform sampler2D cards; uniform float reads;
  out vec4 result;
  ${COMMON} ${LIGHT}
  void main() {
    vec3 n = normalize(vNormal);
    vec3 v = normalize(eye - vPos);
    bool lying = vSize.y < vSize.z;
    vec3 base = lin(vColour);
    float glow = 0.0;
    if (vCell > -0.5 && reads > (lying ? 1.5 : 0.5) && (lying ? n.y : n.z) > 0.9) {
      vec2 span = lying ? vSize.xz : vSize.xy;
      vec2 uv = (lying ? vec2(vLocal.x, vLocal.z) : vec2(vLocal.x, -vLocal.y)) / span;
      uv *= min(vec2(1.0), vec2(span.x / span.y / ${(HomeCards.W / HomeCards.H).toFixed(4)}, 1.0));
      vec2 at = (vec2(mod(vCell, ${HomeCards.COLS}.0), floor(vCell / ${HomeCards.COLS}.0)) + 0.5 + uv * 0.985) / vec2(${HomeCards.COLS}.0, ${HomeCards.ROWS}.0);
      vec3 ink = lin(texture(cards, at).rgb);
      base = ink * (vColour.r < 0.11 ? 0.35 : 1.0);
      glow = smoothstep(0.10, 0.6, max(ink.r, max(ink.g, ink.b))) * (vColour.r < 0.11 ? 0.1 : 0.42); // print stays readable in the shade
    }
    float sunlit = max(dot(n, normalize(KEY)), 0.0) * lit(vSun);
    vec3 fill = mix(vec3(0.10, 0.12, 0.15), vec3(0.40, 0.48, 0.62), n.y * 0.5 + 0.5);
    vec3 c = base * (sunlit * vec3(3.5, 3.15, 2.75) + fill * (0.75 + 0.25 * clamp(vPos.y, 0.0, 1.0))) + base * glow * 1.6;
    vec3 h = normalize(normalize(KEY) + v);
    c += sunlit * pow(max(dot(n, h), 0.0), 60.0) * vec3(0.55, 0.5, 0.44);
    // a cool light from behind draws the outlines
    vec3 back = normalize(vec3(0.55, 0.42, -0.72));
    c += pow(1.0 - max(dot(n, v), 0.0), 3.0) * max(dot(n, back) + 0.25, 0.0) * vec3(0.16, 0.22, 0.34);
    c += vBevel * vec3(0.022, 0.026, 0.032);
    float has = step(0.001, dot(vEdge, vec3(1.0)));
    float strip = lying ? vBevel : smoothstep(vSize.y * 0.5 - 0.034, vSize.y * 0.5 - 0.026, vLocal.y);
    if (vCell < -1.5) strip = 1.0; // a line on the floor is light all over
    c = mix(c, lin(vEdge) * 1.5, strip * has);
    float far = smoothstep(9.0, 30.0, length(eye - vPos));
    c = mix(c, studio(0.0), far);
    if (side < 0.0) c = mix(studio(0.0) * 0.6, c, exp(-vPos.y * 0.9));
    result = vec4(screen(c, gl_FragCoord.xy), 1.0);
  }`;
  const ROOM_VERTEX = `#version 300 es
  uniform mat4 vp; uniform mat4 sun; uniform vec3 eye; uniform vec3 ahead; uniform vec3 across; uniform vec3 upward; uniform float floorOn;
  out vec3 vPos; out vec4 vSun; out vec3 vRay;
  void main() {
    vec2 c = vec2(gl_VertexID & 1, gl_VertexID >> 1) * 2.0 - 1.0;
    vPos = vec3(eye.x + c.x * 60.0, 0.0, eye.z + c.y * 60.0);
    vSun = sun * vec4(vPos, 1.0);
    vRay = ahead + across * c.x + upward * c.y;
    gl_Position = floorOn > 0.5 ? vp * vec4(vPos, 1.0) : vec4(c, 0.9999, 1.0);
  }`;
  const ROOM_FRAGMENT = `#version 300 es
  precision highp float;
  in vec3 vPos; in vec4 vSun; in vec3 vRay;
  uniform vec3 eye; uniform vec3 look; uniform float floorOn;
  out vec4 result;
  ${COMMON} ${LIGHT}
  void main() {
    if (floorOn < 0.5) { result = vec4(screen(studio(normalize(vRay).y), gl_FragCoord.xy), 1.0); return; }
    float pool = exp(-dot(vPos.xz - look.xz, vPos.xz - look.xz) / 46.0);
    float d = length(eye - vPos);
    vec3 c = vec3(0.008, 0.0095, 0.012) + vec3(0.072, 0.069, 0.066) * pool * (0.07 + 0.93 * lit(vSun));
    float far = smoothstep(9.0, 30.0, d);
    float glance = pow(1.0 - max((eye.y) / d, 0.0), 2.0); // a polished floor mirrors more at a low angle
    result = vec4(screen(mix(c, studio(0.0), far), gl_FragCoord.xy), mix(0.84, 0.52, glance) + 0.4 * far);
  }`;
  const SHADE_VERTEX = `#version 300 es
  ${SLAB}
  uniform mat4 sun;
  void main() { vec3 p, n, local; shape(p, n, local); gl_Position = sun * vec4(p, 1.0); }`;
  const SHADE_FRAGMENT = `#version 300 es
  precision mediump float;
  void main() {}`;

  // the slab's triangles: four rings around it, a cap at each end. 8 numbers per corner: ring.xyzw, rim.xyzw
  function slab() {
    const around = [];
    const PER = 6;
    [[1, 1], [-1, 1], [-1, -1], [1, -1]].forEach(([x, y], q) => {
      for (let i = 0; i <= PER; i++) {
        const a = ((q + i / PER) * Math.PI) / 2;
        around.push([x, y, Math.cos(a), Math.sin(a)]);
      }
    });
    const out = [];
    const n = around.length;
    const corner = (i, inset, end, outward, thin) => out.push(...around[i % n], inset, end, outward, thin);
    // [inset, end] of the two rings of a strip, and its normal
    for (const [a, b, outward, thin] of [[[1, -1], [0, -1], 0.7, -0.7], [[0, -1], [0, 1], 1, 0], [[0, 1], [1, 1], 0.7, 0.7]])
      for (let i = 0; i < n; i++)
        for (const [j, r] of [[i, a], [i + 1, a], [i + 1, b], [i, a], [i + 1, b], [i, b]]) corner(j, r[0], r[1], outward, thin);
    for (const end of [-1, 1]) for (let i = 1; i < n - 1; i++) for (const j of end > 0 ? [0, i, i + 1] : [0, i + 1, i]) corner(j, 1, end, 0, end);
    return new Float32Array(out);
  }

  function webgl(canvas) {
    const gl = canvas.getContext("webgl2", { antialias: true, alpha: false, powerPreference: "high-performance", failIfMajorPerformanceCaveat: true }); // no GPU: the 2D drawing is far lighter
    if (!gl) return null;
    const NAMES = ["ring", "rim", "centre", "size", "colour", "edge", "cell"]; // the same place in every program
    const program = (vertex, fragment) => {
      const p = gl.createProgram();
      for (const [type, source] of [[gl.VERTEX_SHADER, vertex], [gl.FRAGMENT_SHADER, fragment]]) {
        const shader = gl.createShader(type);
        gl.shaderSource(shader, source);
        gl.compileShader(shader);
        gl.attachShader(p, shader);
      }
      NAMES.forEach((name, i) => gl.bindAttribLocation(p, i, name));
      gl.linkProgram(p);
      if (!gl.getProgramParameter(p, gl.LINK_STATUS)) return null;
      const known = {};
      return { p, at: (name) => (name in known ? known[name] : (known[name] = gl.getUniformLocation(p, name))) };
    };
    const box = program(BOX_VERTEX, BOX_FRAGMENT);
    const room = program(ROOM_VERTEX, ROOM_FRAGMENT);
    const shade = program(SHADE_VERTEX, SHADE_FRAGMENT);
    if (!box || !room || !shade) return null;

    const corners = slab();
    const slabs = gl.createVertexArray();
    gl.bindVertexArray(slabs);
    gl.bindBuffer(gl.ARRAY_BUFFER, gl.createBuffer());
    gl.bufferData(gl.ARRAY_BUFFER, corners, gl.STATIC_DRAW);
    const attribute = (i, size, stride, offset, divisor) => {
      gl.enableVertexAttribArray(i);
      gl.vertexAttribPointer(i, size, gl.FLOAT, false, stride * 4, offset * 4);
      gl.vertexAttribDivisor(i, divisor);
    };
    attribute(0, 4, 8, 0, 0);
    attribute(1, 4, 8, 4, 0);
    const instances = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, instances);
    for (let i = 0; i < 4; i++) attribute(2 + i, 3, STRIDE, i * 3, 1);
    attribute(6, 1, STRIDE, 12, 1);
    const empty = gl.createVertexArray();

    const { W, H, COLS, ROWS } = HomeCards;
    const cards = gl.createTexture();
    gl.bindTexture(gl.TEXTURE_2D, cards);
    gl.texStorage2D(gl.TEXTURE_2D, 8, gl.RGBA8, W * COLS, H * ROWS);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR_MIPMAP_LINEAR);
    const sharp = gl.getExtension("EXT_texture_filter_anisotropic");
    if (sharp) gl.texParameteri(gl.TEXTURE_2D, sharp.TEXTURE_MAX_ANISOTROPY_EXT, Math.min(8, gl.getParameter(sharp.MAX_TEXTURE_MAX_ANISOTROPY_EXT)));
    const print = (list) => {
      gl.activeTexture(gl.TEXTURE0);
      gl.bindTexture(gl.TEXTURE_2D, cards);
      for (const [i, picture] of list) gl.texSubImage2D(gl.TEXTURE_2D, 0, (i % COLS) * W, Math.floor(i / COLS) * H, gl.RGBA, gl.UNSIGNED_BYTE, picture);
      gl.generateMipmap(gl.TEXTURE_2D);
    };
    print(HomeCards.all());

    const SHADE_SIZE = 2048;
    const depth = gl.createTexture();
    gl.activeTexture(gl.TEXTURE1);
    gl.bindTexture(gl.TEXTURE_2D, depth);
    gl.texStorage2D(gl.TEXTURE_2D, 1, gl.DEPTH_COMPONENT24, SHADE_SIZE, SHADE_SIZE);
    for (const [k, v] of [[gl.TEXTURE_MIN_FILTER, gl.LINEAR], [gl.TEXTURE_MAG_FILTER, gl.LINEAR], [gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE], [gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE], [gl.TEXTURE_COMPARE_MODE, gl.COMPARE_REF_TO_TEXTURE]]) gl.texParameteri(gl.TEXTURE_2D, k, v);
    const target = gl.createFramebuffer();
    gl.bindFramebuffer(gl.FRAMEBUFFER, target);
    gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.DEPTH_ATTACHMENT, gl.TEXTURE_2D, depth, 0);

    gl.enable(gl.DEPTH_TEST);
    gl.enable(gl.CULL_FACE);
    gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA);
    const n = corners.length / 8;
    const paint = (camera, vp, boxes, count, { basis, shadows, reads }) => {
      const sun = sunMatrix(camera.look);
      gl.bindVertexArray(slabs);
      gl.bindBuffer(gl.ARRAY_BUFFER, instances);
      if (count) gl.bufferData(gl.ARRAY_BUFFER, boxes.subarray(0, count * STRIDE), gl.DYNAMIC_DRAW);
      gl.disable(gl.BLEND);
      gl.frontFace(gl.CCW);
      gl.bindFramebuffer(gl.FRAMEBUFFER, target);
      if (shadows) {
        gl.viewport(0, 0, SHADE_SIZE, SHADE_SIZE);
        gl.clear(gl.DEPTH_BUFFER_BIT);
        gl.useProgram(shade.p);
        gl.uniformMatrix4fv(shade.at("sun"), false, sun);
        if (count) gl.drawArraysInstanced(gl.TRIANGLES, 0, n, count);
      }
      gl.bindFramebuffer(gl.FRAMEBUFFER, null);
      gl.viewport(0, 0, canvas.width, canvas.height);
      gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);
      for (const { p, at } of [box, room]) {
        gl.useProgram(p);
        gl.uniformMatrix4fv(at("vp"), false, vp);
        gl.uniformMatrix4fv(at("sun"), false, sun);
        gl.uniform3fv(at("eye"), camera.eye);
        gl.uniform1i(at("shade"), 1);
        gl.uniform1f(at("shadows"), +shadows);
      }
      gl.uniform3fv(room.at("look"), camera.look);
      gl.uniform3fv(room.at("ahead"), basis[0]);
      gl.uniform3fv(room.at("across"), basis[1]);
      gl.uniform3fv(room.at("upward"), basis[2]);
      const surface = (floorOn) => {
        gl.useProgram(room.p);
        gl.bindVertexArray(empty);
        gl.uniform1f(room.at("floorOn"), floorOn);
        gl.disable(gl.CULL_FACE);
        gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
        gl.enable(gl.CULL_FACE);
      };
      const solids = (side) => {
        if (!count) return;
        gl.useProgram(box.p);
        gl.bindVertexArray(slabs);
        gl.uniform1i(box.at("cards"), 0);
        gl.uniform1f(box.at("reads"), reads);
        gl.uniform1f(box.at("side"), side);
        gl.frontFace(side < 0 ? gl.CW : gl.CCW); // the reflection is mirrored, so its winding is too
        gl.drawArraysInstanced(gl.TRIANGLES, 0, n, count);
      };
      surface(0);
      solids(-1);
      gl.enable(gl.BLEND);
      surface(1);
      gl.disable(gl.BLEND);
      solids(1);
    };
    return Object.assign(paint, { print });
  }

  // The fallback: visible faces of each box as flat polygons, far ones first. No reflection, no highlights.
  function flat(canvas) {
    const g = canvas.getContext("2d");
    if (!g) return null;
    const css = (c, k) => `rgb(${c.map((v) => Math.round(Math.min(1, v * k) * 255)).join(" ")})`;
    const FACES = [[1, 0.9], [2, 0.7], [0, 0.5]]; // axis, light
    return (camera, vp, boxes, count) => {
      const sky = g.createLinearGradient(0, 0, 0, canvas.height);
      sky.addColorStop(0, "#121416");
      sky.addColorStop(0.45, css(FOG, 1));
      sky.addColorStop(1, "#1b1e21");
      g.fillStyle = sky;
      g.fillRect(0, 0, canvas.width, canvas.height);
      const order = [];
      for (let i = 0; i < count; i++) {
        const o = i * STRIDE;
        const d = Math.hypot(boxes[o] - camera.eye[0], boxes[o + 1] - camera.eye[1], boxes[o + 2] - camera.eye[2]);
        if (d < 26) order.push([d, o]);
      }
      order.sort((a, b) => b[0] - a[0]);
      for (const [d, o] of order) {
        const c = [boxes[o], boxes[o + 1], boxes[o + 2]];
        const s = [boxes[o + 3], boxes[o + 4], boxes[o + 5]];
        const edge = [boxes[o + 9], boxes[o + 10], boxes[o + 11]];
        const fade = 1 - Math.max(0, Math.min(1, (d - 7) / 19));
        for (const [axis, light] of FACES) {
          const sign = camera.eye[axis] > c[axis] ? 1 : -1;
          const u = (axis + 1) % 3;
          const v = (axis + 2) % 3;
          g.beginPath();
          let hidden = false;
          for (const [a, b] of [[-1, -1], [1, -1], [1, 1], [-1, 1]]) {
            const p = c.slice();
            p[axis] += (sign * s[axis]) / 2;
            p[u] += (a * s[u]) / 2;
            p[v] += (b * s[v]) / 2;
            const q = project(vp, p);
            hidden = hidden || !q;
            if (q) g.lineTo(q[0] * canvas.width, q[1] * canvas.height);
          }
          if (hidden) continue;
          g.closePath();
          g.globalAlpha = fade;
          g.fillStyle = axis === 1 && edge[0] + edge[1] + edge[2] > 0 ? (Math.min(s[0], s[2]) > 0.4 ? css(edge, 0.45) : css(edge, 1)) : css([boxes[o + 6], boxes[o + 7], boxes[o + 8]], light);
          g.fill();
        }
      }
      g.globalAlpha = 1;
    };
  }

  /** A point in the scene as a share of the canvas ([0..1, 0..1]), or null behind the camera. */
  function project(vp, [x, y, z]) {
    const w = vp[3] * x + vp[7] * y + vp[11] * z + vp[15];
    if (w < 0.1) return null;
    return [((vp[0] * x + vp[4] * y + vp[8] * z + vp[12]) / w + 1) / 2, (1 - (vp[1] * x + vp[5] * y + vp[9] * z + vp[13]) / w) / 2];
  }

  function create(canvas) {
    let kind = "webgl";
    let paint = webgl(canvas);
    if (!paint) {
      kind = "2d";
      paint = flat(canvas);
      if (!paint) {
        // a canvas keeps the first context type it was asked for, so a WebGL that failed halfway needs a new element
        const fresh = canvas.cloneNode();
        canvas.replaceWith(fresh);
        canvas = fresh;
        paint = flat(canvas);
      }
    }
    if (!paint) return null;
    let quality = Math.min(window.devicePixelRatio || 1, (navigator.hardwareConcurrency || 4) <= 4 ? 1.5 : 2);
    let vp = null;
    const resize = () => {
      const w = Math.round(canvas.clientWidth * quality);
      const h = Math.round(canvas.clientHeight * quality);
      if (canvas.width !== w || canvas.height !== h) {
        canvas.width = w;
        canvas.height = h;
      }
    };
    canvas.addEventListener("webglcontextlost", (e) => {
      e.preventDefault();
      paint = () => {};
      canvas.hidden = true;
    });
    canvas.addEventListener("webglcontextrestored", () => {
      paint = webgl(canvas) || paint;
      canvas.hidden = false;
    });
    return {
      kind,
      draw(camera, boxes, count) {
        resize();
        const aspect = canvas.clientWidth / Math.max(1, canvas.clientHeight);
        const [matrix, basis] = viewProjection(camera, aspect);
        vp = matrix;
        paint(camera, vp, boxes, count, { basis, shadows: quality > 0.8, reads: aspect > 1 ? 2 : 1 }); // on a phone the lying cards are seen from the side: no print
      },
      /** Print a changed card (HomeCards.redraw). */
      print: (card) => paint.print && paint.print([card]),
      project: (point) => vp && project(vp, point),
      /** Frames came late: fewer pixels, in steps, never below 0.75 per CSS pixel. Returns false at the floor. */
      degrade() {
        if (quality <= 0.75) return false;
        quality = Math.max(0.75, quality * 0.75);
        return true;
      },
    };
  }

  return { create, STRIDE };
})();
