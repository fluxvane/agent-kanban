"use strict";
/* Home page, the scenes: what the text, the task card and the screenshots do at a given progress. The boxes behind them
   are in home-world.js. An element whose style is set here carries `data-moves`, so home-motion.js can undo it. */
(() => {
  const { ramp, clamp, mix } = HomeMotion;
  const $ = (s, root = document) => root.querySelector(s);
  const $$ = (s, root = document) => [...root.querySelectorAll(s)];
  const wide = () => window.innerWidth > 860;
  /** 1 while `p` is inside a..b, fading over `f` at both ends; `first`/`last` stay on before/after. */
  const window1 = (p, a, b, f, first, last) => (first ? 1 : ramp(p, a, a + f)) * (last ? 1 : 1 - ramp(p, b - f, b));
  const show = (node, opacity, transform) => {
    node.style.opacity = opacity;
    node.style.visibility = opacity < 0.01 ? "hidden" : "visible";
    if (transform !== undefined) node.style.transform = transform;
  };
  const steps = (nodes, p, fade = 0.03) => {
    const n = nodes.length;
    nodes.forEach((node, i) => {
      const on = window1(p, i / n, (i + 1) / n, fade, i === 0, i === n - 1);
      show(node, on, `translateY(${(clamp((p - (i + 0.5) / n) * n, -1, 1) * -28).toFixed(1)}px)`);
    });
  };

  // ---- 1: through the headline, into the board
  function enter(el) {
    const [text, plane] = [$(".e-text", el), $(".e-plane", el)];
    const img = $("img", plane);
    const [fx, fy] = (img.dataset.focus || "0.5 0.5").split(" ").map(Number);
    return (p) => {
      const rise = ramp(p, 0.04, 0.6);
      const dive = ramp(p, 0.72, 1);
      show(text, 1 - ramp(p, 0.035, 0.24), `translateY(${(-9 * ramp(p, 0, 0.24)).toFixed(2)}vh)`);
      plane.style.transformOrigin = `${mix(50, fx * 100, ramp(p, 0.6, 0.72))}% ${mix(0, fy * 100, ramp(p, 0.6, 0.72))}%`;
      const scale = mix(1, 3.4, dive * dive);
      // the origin moves to the task while the picture lies flat at scale 1, so nothing jumps
      show(
        plane,
        ramp(p, 0.12, 0.32) * (1 - ramp(p, 0.88, 0.99)),
        `translate3d(-50%, ${mix(83, 52, rise).toFixed(2)}vh, 0) translateY(${(-50 * rise).toFixed(2)}%) rotateX(${mix(58, 0, rise).toFixed(2)}deg) scale(${scale.toFixed(4)})`
      );
    };
  }

  // ---- 2: one task, five columns
  const STORY = [
    { state: "To do", tone: "wait", who: "Unassigned", left: null },
    { state: "Claimed", tone: "live", who: "W1", left: [20, 19.4] },
    { state: "In progress", tone: "live", who: "W1", left: [19, 11], beat: true },
    { state: "Review", tone: "check", who: "W1", left: null, link: "shop-api!128" },
    { state: "Done", tone: "done", who: "W1", left: null, link: "shop-api!128" },
  ];
  function dress(card, i, q) {
    const s = STORY[i];
    const set = (name, value) => {
      const n = $(`[data-f="${name}"]`, card);
      if (n.textContent !== value) n.textContent = value;
    };
    card.dataset.tone = s.tone;
    set("state", s.state);
    set("who", s.who);
    set("link", s.link || "");
    const lease = $(".c-lease", card);
    lease.classList.toggle("off", !s.left);
    if (!s.left) return;
    // two heartbeats while it works: the lease runs down and is renewed
    const part = s.beat ? (q * 3) % 1 : q;
    const minutes = mix(s.left[0], s.left[1], part);
    set("left", `${Math.floor(minutes)}m ${String(Math.floor((minutes % 1) * 60)).padStart(2, "0")}s left`);
    $(".c-bar", card).style.transform = `scaleX(${(minutes / 20).toFixed(3)})`;
  }
  function journey(el) {
    const [card, rail] = [$(".card", el), $(".j-now", el)];
    const texts = $$(".j-steps > li", el);
    const pin = $(".pin", el);
    return (p) => {
      const n = STORY.length;
      const i = Math.min(n - 1, Math.floor(p * n));
      const near = p * n - Math.round(p * n); // distance to the closest change of column
      const lift = i === 0 && p * n < 0.5 ? 0 : p * n > n - 0.5 ? 0 : 1 - ramp(Math.abs(near), 0, 0.2);
      const arrive = 1 - ramp(p, 0, 0.05);
      const leave = ramp(p, 0.955, 1);
      show(pin, ramp(p, 0, 0.03) * (1 - ramp(p, 0.97, 1)));
      dress(card, i, clamp(p * n - i));
      show(
        card,
        1,
        `translate3d(${(near * lift * -90).toFixed(1)}px, ${(-34 * lift).toFixed(1)}px, ${(170 * lift + 260 * arrive - 500 * leave).toFixed(1)}px) rotateY(${(-13 + near * lift * 95).toFixed(2)}deg) rotateX(${(5 + lift * 7).toFixed(2)}deg)`
      );
      steps(texts, p, 0.025);
      rail.style.transform = `scaleX(${clamp((p * n - 0.5) / (n - 1)).toFixed(4)})`;
    };
  }

  // ---- 3: labels that follow the boxes
  const REFUSED = "#1 is claimed by W1"; // what the server answers
  function crew(el, stage) {
    const texts = $$(".o-steps > li", el);
    const pin = $(".pin", el);
    const labels = $$("[data-node]", el).map((node) => {
      const name = node.dataset.node;
      const spot = HomeWorld.NODES[name] ? HomeWorld.NODES[name].at : HomeWorld.AGENTS[name];
      return { node, name, state: $("i", node), point: [spot[0], HomeWorld.NODES[name] ? 0.36 : 1, spot[1]] };
    });
    const words = (name, f) => {
      if (name === "#1") return f.done1 > 0.5 ? "done" : f.won > 0.5 ? "in progress" : "to do";
      if (name === "#2") return f.done2 > 0.5 ? "done" : f.next > 0.5 ? "in progress" : "to do";
      if (name === "#3") return f.taken > 0.5 ? "in progress" : f.free > 0.5 ? "to do" : f.waits > 0.5 ? "waits for #1 and #2" : "to do";
      if (name === "#10") return f.takeover > 0.5 ? "taken over by W1" : f.silent > 0.5 ? "stale" : f.next > 0.5 ? "in progress" : "to do";
      if (name === "W2") return f.refused > 0.5 && f.next < 0.5 ? REFUSED : "";
      if (name === "W4") return f.silent > 0.5 ? "no heartbeat" : "";
      return "";
    };
    // on a wide screen the cards themselves say it: they are printed again when their state changes
    const PRINT = { "to do": ["To do"], "in progress": ["In progress", 1, 0.9], done: ["Done", 1], stale: ["Stale", 1, 0.02], "waits for #1 and #2": ["Waits"], "taken over by W1": ["In progress", 1, 0.97] };
    const HOLDER = { "#1": "W1", "#2": "W2", "#10": "W4", "#3": "W5" };
    const reprint = (id, text) => {
      const [state, held, lease] = PRINT[text];
      const agent = held ? (text.startsWith("taken") ? "W1" : HOLDER[id]) : undefined;
      if (stage) stage.print(HomeCards.redraw(id, state, agent, lease));
    };
    const update = (p) => {
      show(pin, ramp(p, 0, 0.06) * (1 - ramp(p, 0.96, 1)));
      steps(texts, p);
      const f = HomeWorld.facts(p);
      for (const l of labels) {
        const text = words(l.name, f);
        if (l.said !== text && text in PRINT) reprint(l.name, text);
        if (l.said !== text) l.state.textContent = l.said = text;
        l.node.classList.toggle("bad", [REFUSED, "stale", "no heartbeat"].includes(text));
      }
    };
    /** After the canvas is drawn: put the labels where the boxes are now. */
    update.follow = () => {
      for (const l of labels) {
        const at = stage && stage.project(l.point);
        if (at) l.node.style.transform = `translate(${(at[0] * pin.clientWidth).toFixed(1)}px, ${(at[1] * pin.clientHeight).toFixed(1)}px) translate(-50%, -100%)`;
      }
    };
    return update;
  }

  // ---- 4: through the card, into the run
  function inside(el, stage) {
    const [card, view, sheet] = [$(".card", el), $(".i-view", el), $(".i-sheet", el)];
    const [face, rim] = [$(".c-face", card), $(".c-rim", card)];
    const frames = $$(".i-tunnel > span", el);
    const texts = $$(".i-steps > li", el);
    const pin = $(".pin", el);
    const block = [...HomeWorld.NODES["#1"].at];
    dress(card, 2, 0.1);
    let now = 0;
    const update = (p) => {
      now = p;
      const [w, h] = [pin.clientWidth, pin.clientHeight];
      const [cw, ch] = [card.offsetWidth, card.offsetHeight];
      show(pin, 1 - ramp(p, 0.95, 1));

      // The card stands up from the block it was in scene 3, then the camera flies into it. Growing by the same factor
      // per step, not by the same amount, is what an even approach looks like.
      const stand = ramp(p, 0, 0.12);
      const fly = clamp((p - 0.09) / 0.23);
      const spot = (stage && stage.project([block[0], 0.36, block[1]])) || [0.5, 0.5];
      const middle = ramp(p, 0.02, 0.2);
      const [cx, cy] = [mix(spot[0], 0.5, middle) * w, mix(spot[1], 0.5, middle) * h];
      const cover = Math.max(w / cw, h / ch) * 1.35;
      const grow = mix(0.42, 0.86, stand) * Math.pow(cover / 0.86, fly * fly * (1.6 - 0.6 * fly));
      show(card, ramp(p, 0, 0.03) * (fly < 1 ? 1 : 0), `translate(${cx.toFixed(1)}px, ${cy.toFixed(1)}px) translate(-50%, -50%) perspective(900px) rotateX(${mix(62, 0, stand).toFixed(2)}deg) scale(${grow.toFixed(4)})`);
      face.style.opacity = 1 - ramp(p, 0.115, 0.165); // the face is glass: gone when we are close, the frame stays
      rim.style.opacity = ramp(p, 0.1, 0.16);

      // what is behind the card shows only inside its frame
      const [left, top] = [cx - (cw * grow) / 2, cy - (ch * grow) / 2];
      const edge = (v) => `${Math.max(0, v).toFixed(1)}px`;
      view.style.opacity = p > 0.115 ? 1 : 0; // not `visibility`: the frames inside set their own
      view.style.clipPath = fly < 1 ? `inset(${edge(top)} ${edge(w - left - cw * grow)} ${edge(h - top - ch * grow)} ${edge(left)} round ${(14 * grow).toFixed(1)}px)` : "none";

      // a corridor of frames, one behind the other; the run stands at its end and comes closer with every frame passed
      const walk = ramp(p, 0.11, 0.37);
      frames.forEach((n, i) => {
        const z = -430 * (i + 1) + 3300 * walk;
        show(n, z > 700 ? 0 : clamp(1 - i * 0.1) * clamp((700 - z) / 500), `translateZ(${z.toFixed(0)}px)`);
      });
      const aside = ramp(p, 0.33, 0.43);
      const room = sheet.parentElement;
      const centred = w / 2 - (room.offsetLeft + room.offsetWidth / 2);
      const read = clamp((p - 0.42) / 0.52);
      // the camera goes down the page; how far depends on the picture, whatever its height
      const travel = Math.max(0, sheet.offsetHeight - h * 0.86);
      const down = (ramp(read, 0.24, 0.42) * 0.48 + ramp(read, 0.6, 0.78) * 0.52) * travel;
      sheet.style.opacity = ramp(p, 0.115, 0.15);
      sheet.style.transform = `translate3d(${(centred * (1 - aside)).toFixed(1)}px, ${(mix(0.2, 0.09, walk) * h - down).toFixed(1)}px, ${mix(-1150, 0, walk).toFixed(1)}px) rotateY(${mix(0, wide() ? -9 : 0, aside).toFixed(2)}deg)`;
      texts.forEach((node, i) => show(node, window1(read, i / 3, (i + 1) / 3, 0.05, false, i === 2)));
    };
    /** After the canvas is drawn: the card starts where its block is now. */
    update.follow = () => update(now);
    return update;
  }

  // ---- 5: a ride past the views
  function gallery(el) {
    const track = $(".g-track", el);
    const panels = $$(".g-panel", track);
    const captions = panels.map((n) => $(".g-caption", n));
    const pin = $(".pin", el);
    return (p) => {
      const width = pin.clientWidth;
      const centres = panels.map((n) => n.offsetLeft + n.offsetWidth / 2);
      const from = panels[0].offsetWidth > width ? panels[0].offsetLeft + width / 2 - 18 : centres[0];
      const lastPanel = panels[panels.length - 1];
      const to = lastPanel.offsetWidth > width ? lastPanel.offsetLeft + lastPanel.offsetWidth - width / 2 + 18 : centres[centres.length - 1];
      const x = mix(from, to, clamp((p - 0.08) / 0.82));
      show(pin, ramp(p, 0, 0.05) * (1 - ramp(p, 0.96, 1)));
      track.style.transform = `translate3d(${(width / 2 - x + (1 - ramp(p, 0, 0.1)) * width * 0.35).toFixed(1)}px, 0, 0)`;
      panels.forEach((n, i) => {
        const off = clamp((centres[i] - x) / width, -1, 1);
        const turn = wide() ? Math.sign(off) * ramp(Math.abs(off), 0.12, 0.8) : 0; // flat and sharp while you read it
        // a panel can be wider than a phone: its caption stays in view while the picture passes
        const room = Math.max(0, n.offsetWidth - width + 40);
        captions[i].style.transform = `translateX(${(wide() ? 0 : clamp(x - width / 2 + 20 - n.offsetLeft, 0, room)).toFixed(1)}px)`;
        $(".shot", n).style.transform = `perspective(1800px) translateZ(${(-Math.abs(turn) * 260).toFixed(1)}px) rotateY(${(-turn * 24).toFixed(2)}deg)`;
      });
    };
  }

  function finale(el) {
    const text = $(".f-text", el);
    const pin = $(".pin", el);
    // Tab reaches the button before the scene has played: go to its end, where it can be seen.
    text.addEventListener("focusin", () => {
      if (document.documentElement.classList.contains("motion") && text.style.pointerEvents === "none") {
        window.scrollTo(0, el.offsetTop + el.offsetHeight - pin.offsetHeight);
      }
    });
    return (p) => {
      text.style.opacity = ramp(p, 0.04, 0.3); // transparent, not hidden: the button keeps its place in the tab order
      text.style.pointerEvents = p >= 0.3 ? "auto" : "none";
      text.style.transform = `translateY(${((1 - ramp(p, 0.04, 0.5)) * 60).toFixed(1)}px)`;
    };
  }

  // ---- start
  HomeMotion.start(() => {
    const find = (name) => $(`[data-scene="${name}"]`);
    const stage = HomeStage.create($("#stage"));
    const crewUpdate = crew(find("crew"), stage);
    const insideUpdate = inside(find("inside"), stage);
    const scenes = [
      { el: find("enter"), update: enter(find("enter")) },
      { el: find("journey"), update: journey(find("journey")) },
      { el: find("crew"), update: crewUpdate },
      { el: find("inside"), update: insideUpdate },
      { el: find("gallery"), update: gallery(find("gallery")) },
      { el: find("finale"), update: finale(find("finale")) },
    ];
    document.documentElement.dataset.stage = stage ? stage.kind : "none";
    let empty = false; // the canvas shows nothing in scenes 4 and 5: draw that once
    function frame(progress) {
      if (!stage) return;
      const t = progress.reduce((a, b) => a + b, 0);
      const world = HomeWorld.at(t, wide());
      if (world.count || !empty) stage.draw(world.camera, world.boxes, world.count);
      empty = !world.count;
      if (t > 1.95 && t < 3.01) crewUpdate.follow();
      if (t > 2.98 && t < 3.25) insideUpdate.follow();
    }
    return { scenes, frame, slow: () => stage && stage.degrade() };
  });
})();
