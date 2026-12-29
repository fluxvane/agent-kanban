"use strict";
/* Home page, the spatial scenes: which boxes exist, where they stand and where the camera is, for any point of the story.
   Time is one number: 0..1 is scene 1, 1..2 scene 2 and so on. Pure functions of that number (no state, no DOM), so
   scrolling back plays everything backwards.

   A box is always something real on a board: a task, an agent, or the line from a task to one that depends on it. */
const HomeWorld = (() => {
  const { ramp, mix, clamp } = HomeMotion;
  const GRAPHITE = [0.2, 0.22, 0.245];
  const DARK = [0.1, 0.11, 0.12];
  const BLUE = [0.145, 0.302, 0.894];
  const MINT = [0.47, 0.96, 0.81];
  const GREY = [0.5, 0.54, 0.58];
  const RED = [1, 0.5, 0.44];
  const OFF = [0, 0, 0];
  const blend = (a, b, t) => a.map((v, i) => mix(v, b[i], t));

  // ---- the board: five columns of tasks standing one behind the other
  const COLUMNS = [GREY, MINT, MINT, BLUE, GREY]; // To do, Claimed, In progress, Review, Done
  const DEPTH = [8, 5, 9, 7, 9];
  const GAP = 2.6;
  const TASKS = COLUMNS.flatMap((edge, c) => Array.from({ length: DEPTH[c] }, (_, k) => ({ c, k, edge })));
  const columnX = (c) => (c - 2) * GAP;

  function board(put, t) {
    const gone = ramp(t, 1.9, 2.12);
    const back = t > 4;
    if (gone === 1 && !back) return;
    for (const { c, k, edge } of TASKS) {
      if (!back) {
        const s = 1 - ramp(gone, (k / 14) * 0.5, (k / 14) * 0.5 + 0.5);
        if (s > 0.01) put([columnX(c), 0.62 * s, -k * 0.95], [2.15, 1.24 * s, 0.07], GRAPHITE, edge, HomeCards.board(c, k));
      } else if (k < 4) {
        // scene 6: the tasks drop into one wall, column by column
        const a = ramp(t, 4.95 + c * 0.07 + k * 0.05, 5.3 + c * 0.07 + k * 0.05);
        if (a > 0.01) put([columnX(c), 0.72 + k * 1.5 + (1 - a) * 5, 0], [2.4, 1.38, 0.1], GRAPHITE, edge, HomeCards.board(c, 3 - k));
      }
    }
  }

  // ---- the graph: agents, the tasks they hold and what depends on what
  const NODES = {
    "#1": { at: [-1.5, -2.5], agent: "W1" },
    "#2": { at: [-1.5, 0], agent: "W2" },
    "#10": { at: [-1.5, 2.5], agent: "W4" },
    "#3": { at: [3.9, -1.25] },
  };
  const AGENTS = { W1: [-5, -2.5], W2: [-5, 0], W4: [-5, 2.5], W5: [7.2, -1.25] };
  const TASK = [3.2, 0.18, 1.85];

  /** What is going on in the graph at scene progress p; the labels in home-scenes.js read the same facts. */
  function facts(p) {
    return {
      ask1: ramp(p, 0.09, 0.16), // two agents, one task, the same moment
      ask2: ramp(p, 0.095, 0.17),
      won: ramp(p, 0.2, 0.23), // W1 holds it
      refused: ramp(p, 0.205, 0.235), // W2 does not
      back: ramp(p, 0.27, 0.31),
      next: ramp(p, 0.31, 0.36), // W2 takes #2 instead
      waits: ramp(p, 0.41, 0.47),
      done1: ramp(p, 0.59, 0.63),
      done2: ramp(p, 0.62, 0.66),
      free: ramp(p, 0.66, 0.69), // both done: #3 can be claimed
      taken: ramp(p, 0.69, 0.74),
      silent: ramp(p, 0.82, 0.85), // W4 stops sending heartbeats
      takeover: ramp(p, 0.9, 0.95), // W1 is free since #1 is done
    };
  }

  function graph(put, t) {
    const size = ramp(t, 2.02, 2.14) * (t < 3.33 ? 1 : 0);
    if (size < 0.01) return; // until the card of scene 4 covers the screen
    const f = facts(clamp(t - 2));
    const line = (a, b, amount, colour, y = 0.03) => {
      // a flat bar on the floor, along x or z
      if (amount < 0.01) return;
      const [x, z] = [mix(a[0], b[0], amount), mix(a[1], b[1], amount)];
      put([(a[0] + x) / 2, y, (a[1] + z) / 2], [Math.abs(x - a[0]) + 0.05, 0.03, Math.abs(z - a[1]) + 0.05], colour, colour, -2);
    };
    const path = (points, amount, colour, y) => {
      const lengths = points.slice(1).map((q, i) => Math.abs(q[0] - points[i][0]) + Math.abs(q[1] - points[i][1]));
      let left = amount * lengths.reduce((a, b) => a + b, 0);
      lengths.forEach((length, i) => {
        line(points[i], points[i + 1], clamp(left / length), colour, y);
        left -= length;
      });
    };
    const task = (id, edge, base = GRAPHITE) => {
      const [x, z] = NODES[id].at;
      put([x, (TASK[1] / 2) * size, z], TASK.map((v) => v * size), base, edge, HomeCards.story[id]);
    };
    const agent = (name, edge) => {
      const [x, z] = AGENTS[name];
      put([x, 0.15 * size, z], [1.2 * size, 0.3 * size, 1.2 * size], GRAPHITE, edge, HomeCards.agents[name]);
    };
    task("#1", blend(blend(GREY, MINT, f.won), GREY, f.done1));
    task("#2", blend(blend(GREY, MINT, f.next), GREY, f.done2));
    task("#10", blend(blend(blend(GREY, MINT, f.next), RED, f.silent), MINT, f.takeover));
    task("#3", blend(blend(OFF, GREY, f.free), MINT, f.taken), blend(DARK, GRAPHITE, f.free));
    agent("W1", blend(GREY, MINT, f.won));
    agent("W2", blend(blend(GREY, RED, f.refused), MINT, f.next));
    agent("W4", blend(blend(GREY, MINT, f.next), RED, f.silent));
    agent("W5", blend(GREY, MINT, f.taken));

    // who holds what
    line([-4.4, -2.5], [-3.1, -2.5], f.ask1 * (1 - f.done1), blend(GREY, MINT, f.won));
    path([[-4.4, -0.25], [-3.75, -0.25], [-3.75, -2], [-3.1, -2]], f.ask2 * (1 - f.back), blend(GREY, RED, f.refused));
    line([-4.4, 0], [-3.1, 0], f.next * (1 - f.done2), MINT);
    line([-4.4, 2.5], [-3.1, 2.5], f.next * (1 - f.silent), MINT);
    line([6.6, -1.25], [5.5, -1.25], f.taken, MINT);
    path([[-5.6, -2.5], [-6.1, -2.5], [-6.1, 1.25], [-2.2, 1.25], [-2.2, 1.6]], f.takeover, MINT);
    // #3 depends on #1 and #2: the line fills up when the task it comes from is done
    const from1 = [[0.1, -2.5], [1.2, -2.5], [1.2, -1.6], [2.3, -1.6]];
    const from2 = [[0.1, 0], [1.2, 0], [1.2, -0.9], [2.3, -0.9]];
    path(from1, f.waits, GREY);
    path(from2, f.waits, GREY);
    path(from1, f.done1, BLUE, 0.05);
    path(from2, f.done2, BLUE, 0.05);
  }

  // ---- the camera: a position for each moment, eased from one to the next
  // Wide screens keep the boxes clear of the text beside them; on a phone the text is above, so the subject is centred.
  const beside = (c) => [[columnX(c) - 1.5, 3.1, 4.6], [columnX(c) - 1.75, 1.95, -3]];
  const below = (c) => [[columnX(c), 3.4, 5.4], [columnX(c), 1.5, -3]];
  const track = (column, wide) => [
    [0, ...(wide ? [[-10.4, 3.5, 6.6], [-7.5, 2.3, -2]] : [[0.4, 4.4, 9], [0, 3.35, -3]])],
    [0.62, [-2.4, 3.4, 5.4], [-2.2, 1.1, -3]],
    [1, ...column(0)],
    [1.12, ...column(0)],
    [1.28, ...column(1)],
    [1.32, ...column(1)],
    [1.48, ...column(2)],
    [1.52, ...column(2)],
    [1.68, ...column(3)],
    [1.72, ...column(3)],
    [1.88, ...column(4)],
    [1.96, ...column(4)],
    ...(wide
      ? [
          [2.1, [-3.4, 7.6, 4.6], [-3.9, 0, -2.45]],
          [2.3, [-2.9, 8, 5], [-3.7, 0, -2.4]],
          [2.44, [1.5, 10, 9.4], [0.5, 0, -1.65]],
          [2.72, [2.6, 9.9, 9.4], [0.6, 0, -1.65]],
          [2.94, [-1.4, 10, 9.3], [0.5, 0, -1.5]],
        ]
      : [
          // seen from the agents' end: the work runs up the screen instead of across it
          [2.14, [-11.6, 9.8, 0.7], [1.6, 0, 0]],
          [2.94, [-11.4, 9.8, -0.7], [1.6, 0, 0]],
        ]),
    [3.3, ...(wide ? [[-1.5, 3.4, 1.9], [-1.5, 0.2, -2.5]] : [[-5.6, 3.6, -2.5], [-1.5, 0.2, -2.5]])], // down to #1
    [4.9, ...(wide ? [[12, 1.2, 8], [2.4, 2.2, 0]] : [[4, 1.4, 14], [0, 1, 0]])],
    [6, ...(wide ? [[13.4, 2.6, 13], [6.7, 2.7, 0]] : [[1.6, 2.4, 15], [0, 0.4, 0]])],
  ];
  const TRACKS = [track(below, false), track(beside, true)];
  function camera(t, wide) {
    const keys = TRACKS[+wide];
    let i = 0;
    while (i < keys.length - 2 && t > keys[i + 1][0]) i++;
    const [a, b] = [keys[i], keys[i + 1]];
    const k = ramp(t, a[0], b[0]);
    return { eye: blend(a[1], b[1], k), look: blend(a[2], b[2], k), fov: 38 };
  }

  const boxes = new Float32Array(96 * HomeStage.STRIDE);
  /** Fills the shared array; returns {camera, boxes, count}. */
  function at(t, wide) {
    let count = 0;
    const put = (centre, size, colour, edge, cell = -1) => {
      if (count < 96) boxes.set([...centre, ...size, ...colour, ...edge, cell], count++ * HomeStage.STRIDE);
    };
    board(put, t);
    graph(put, t);
    return { camera: camera(t, wide), boxes, count };
  }

  return { at, facts, NODES, AGENTS };
})();
