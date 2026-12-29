"use strict";
/* Home page: what is printed on the boxes. Every task in the scene is a card with an id, a title, an agent and a lease, as
   on the real board; an agent is its avatar. They are drawn once into one texture, cell by cell, and a cell is drawn
   again when its task changes state. Demo data, the same as in the screenshots. */
const HomeCards = (() => {
  const [W, H, COLS, ROWS] = [512, 296, 4, 8];
  const TONE = { "To do": "#a9b0b8", Claimed: "#78f5cf", "In progress": "#78f5cf", Review: "#8ea6ff", Done: "#dfe3e6", Stale: "#ff8f80", Waits: "#a9b0b8" };
  const BOARD = [
    ["To do", [["4", "Cache product images at the edge", "shop-web"], ["5", "Translate the size guide", "shop-web"], ["6", "Drop the unused coupons table", "shop-api"], ["17", "Choose the default shipping option", "shop-web"], ["24", "Send receipts as PDF", "shop-api"], ["25", "Sort search results by stock", "shop-web"], ["26", "Add a phone field to checkout", "shop-web"], ["27", "Retry failed refunds", "shop-api"]]],
    ["Claimed", [["10", "Show stock on the product page", "shop-web", "W4", 0.97], ["28", "Shrink the cart script", "shop-web", "W5", 0.99], ["29", "Log slow queries", "shop-api", "W3", 0.94]]],
    ["In progress", [["2", "Move tax rates to the database", "shop-api", "W2", 0.72], ["11", "Upgrade the search client", "shop-web", "W3", 0.55], ["30", "Resize photos on upload", "shop-api", "W4", 0.83], ["31", "Merge duplicate addresses", "shop-api", "W5", 0.41], ["32", "Show prices with tax", "shop-web", "W1", 0.66]]],
    ["Review", [["12", "Speed up the order export", "shop-api", "W5"], ["13", "Export invoices as CSV", "shop-api", "W2"], ["33", "Keep the cart after sign-in", "shop-web", "W1"], ["34", "Limit login attempts", "shop-api", "W3"]]],
    ["Done", [["18", "Retry failed payment webhooks", "shop-api", "W1"], ["19", "Speed up the checkout page", "shop-web", "W2"], ["20", "Fix the cart badge on Safari", "shop-web", "W3"], ["21", "Add order numbers to emails", "shop-api", "W4"]]],
  ];
  const STORY = { "#1": ["1", "Fix rounding in the tax total", "shop-api"], "#2": ["2", "Move tax rates to the database", "shop-api"], "#10": ["10", "Show stock on the product page", "shop-web"], "#3": ["3", "Ship the new invoice total", "shop-api"] };
  const AGENTS = { W1: "#4668f0", W2: "#7a55dd", W4: "#1f8f7d", W5: "#b0562f" };

  const font = (weight, size, mono) => `${weight} ${size}px ${mono ? 'ui-monospace, "SF Mono", Menlo, Consolas, monospace' : '-apple-system, BlinkMacSystemFont, "Inter", "Segoe UI", system-ui, sans-serif'}`;
  function badge(g, name, x, y, r) {
    g.fillStyle = AGENTS[name] || "#4668f0";
    g.beginPath();
    g.arc(x, y, r, 0, 7);
    g.fill();
    g.fillStyle = "#fff";
    g.textAlign = "center";
    g.textBaseline = "middle";
    g.font = font(700, r * 0.86);
    g.fillText(name, x, y + r * 0.05);
    g.textAlign = "left";
    g.textBaseline = "alphabetic";
  }
  function card(g, [id, title, repo, agent, lease], state) {
    g.fillStyle = "#2a3037";
    g.fillRect(0, 0, W, H);
    g.font = font(500, 23, true);
    g.fillStyle = "#a9b0b8";
    g.fillText("#" + id, 30, 52);
    g.textAlign = "right";
    g.fillStyle = TONE[state] || TONE["To do"];
    g.fillText(state, W - 30, 52);
    g.textAlign = "left";
    g.font = font(700, 34);
    g.fillStyle = "#f3f5f6";
    const lines = [""];
    for (const word of title.split(" ")) {
      const longer = `${lines.at(-1)} ${word}`.trim();
      if (g.measureText(longer).width > W - 60) lines.push(word);
      else lines[lines.length - 1] = longer;
    }
    lines.slice(0, 2).forEach((line, i) => g.fillText(line, 30, 104 + i * 41));
    g.font = font(500, 21, true);
    g.fillStyle = "#3b434c";
    g.beginPath();
    g.roundRect(30, 172, g.measureText(repo).width + 24, 33, 8);
    g.fill();
    g.fillStyle = "#cfd5da";
    g.fillText(repo, 42, 195);
    if (!agent) {
      g.fillStyle = "#8d959d";
      g.font = font(500, 22);
      g.fillText("Unassigned", 30, 258);
      return;
    }
    badge(g, agent, 50, 250, 21);
    if (lease === undefined) return;
    g.fillStyle = "#454e58";
    g.fillRect(92, 246, W - 122, 8);
    g.fillStyle = "#78f5cf";
    g.fillRect(92, 246, (W - 122) * lease, 8);
  }
  function avatar(g, name) {
    g.fillStyle = "#2a3037";
    g.fillRect(0, 0, W, H);
    badge(g, name, W / 2, H / 2, 104);
  }

  const cells = []; // cell number -> how to draw it
  const first = BOARD.map(([state, tasks]) => {
    const start = cells.length;
    for (const t of tasks) cells.push((g) => card(g, t, state));
    return start;
  });
  const story = {};
  for (const id of Object.keys(STORY)) story[id] = cells.push((g) => card(g, STORY[id], "To do")) - 1;
  const agents = {};
  for (const name of Object.keys(AGENTS)) agents[name] = cells.push((g) => avatar(g, name)) - 1;

  function draw(paint) {
    const canvas = document.createElement("canvas");
    canvas.width = W;
    canvas.height = H;
    paint(canvas.getContext("2d"));
    return canvas;
  }
  return {
    W, H, COLS, ROWS,
    /** The cell of the k-th task in column c of the board. */
    board: (c, k) => first[c] + (k % BOARD[c][1].length),
    story, agents,
    /** Every cell as [number, canvas]. */
    all: () => cells.map((paint, i) => [i, draw(paint)]),
    /** The card of a story task in a new state, as [number, canvas]. */
    redraw: (id, state, agent, lease) => [story[id], draw((g) => card(g, [...STORY[id], agent, lease], state))],
  };
})();
