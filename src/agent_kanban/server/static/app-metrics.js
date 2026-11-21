"use strict";
/* The metrics view. */

// ---------------------------------------------------------------- metrics
function fmtDur(secs) {
  if (secs == null) return "—";
  const s = Math.round(secs);
  if (s < 90) return s + "s";
  const m = s / 60;
  if (m < 90) return (m >= 10 ? Math.round(m) : m.toFixed(1)) + "m";
  const h = m / 60;
  if (h < 48) return (h >= 10 ? Math.round(h) : h.toFixed(1)) + "h";
  return (h / 24).toFixed(1) + "d";
}

function renderMetrics() {
  const v = $("#view-metrics");
  if (!metricsData) {
    // stat tiles + bars placeholders until /api/metrics lands
    setBusy(v, true);
    v.replaceChildren(
      el(
        "div",
        { class: "page" },
        el("div", { class: "page-head" }, el("h1", { text: "Metrics" })),
        el("div", { class: "stat-row" }, ...Array.from({ length: 4 }, () => skEl("div", "stat sk-stat", [1.4, 0.8]))),
        el("div", { class: "metric-cols" }, ...Array.from({ length: 3 }, () => el("div", { class: "group" }, el("div", { class: "list" }, skEl("div", "sk-row", [1, 0.8, 1, 0.9])))))
      )
    );
    return;
  }
  setBusy(v, false);
  const m = metricsData;
  const cyc = m.cycle_secs || {};
  const rev = m.review_secs || {};
  const maxDone = Math.max(1, ...(m.throughput || []).map((r) => r.done));

  const bars = el("div", { class: "bars" });
  for (const r of m.throughput || []) {
    const fill = el("div", { class: "bars-fill" });
    fill.style.width = (r.done / maxDone) * 100 + "%"; // CSSOM: the CSP refuses a style attribute
    const row = el(
      "div",
      { class: "bars-row" },
      el("span", { class: "bars-day", text: r.day.slice(5) }),
      el("div", { class: "bars-track" }, fill),
      el("span", { class: "bars-n", text: String(r.done) })
    );
    row.title = `${r.day}: ${r.done} done`;
    bars.append(row);
  }

  const agentRows = (counts) =>
    Object.keys(counts).length
      ? Object.entries(counts).map(([name, n]) => el("div", { class: "row" }, el("div", { class: "row-main" }, el("div", { class: "row-title" }, el("span", { class: "t", text: name }))), el("span", { class: "row-meta", text: String(n) })))
      : [el("div", { class: "empty" }, el("p", { text: "Nothing in the last 30 days." }))];

  v.replaceChildren(
    el(
      "div",
      { class: "page" },
      el(
        "div",
        { class: "page-head" },
        el("div", {}, el("h1", { text: "Metrics" }), el("p", { text: `Scope: ${m.board === "*" ? "all boards" : m.board}. Cycle and review cover the last 30 days; throughput the last 14.` }))
      ),
      el(
        "div",
        { class: "stat-row" },
        el("div", { class: "stat" + (cyc.count ? "" : " zero") }, el("span", { class: "n", text: fmtDur(cyc.avg) }), el("span", { class: "l", text: `Avg cycle · ${cyc.count || 0} done` })),
        el("div", { class: "stat" + (cyc.count ? "" : " zero") }, el("span", { class: "n", text: fmtDur(cyc.median) }), el("span", { class: "l", text: "Median cycle" })),
        el("div", { class: "stat" + (rev.count ? "" : " zero") }, el("span", { class: "n", text: fmtDur(rev.avg) }), el("span", { class: "l", text: `Avg in review · ${rev.count || 0} spans` })),
        el("div", { class: "stat" + (m.in_review ? "" : " zero") }, el("span", { class: "n", text: String(m.in_review || 0) }), el("span", { class: "l", text: "In review now" }))
      ),
      el(
        "div",
        { class: "metric-cols" },
        el("div", { class: "group" }, el("div", { class: "group-head" }, el("h2", { text: "Done per day" })), el("div", { class: "list" }, el("div", { class: "row" }, el("div", { class: "row-main" }, bars)))),
        el("div", { class: "group" }, el("div", { class: "group-head" }, el("h2", { text: "Reaps by agent" }), el("span", { class: "hint", text: "lease_expired, 30d — high counts mean short leases" })), el("div", { class: "list" }, ...agentRows(m.reaps || {}))),
        el("div", { class: "group" }, el("div", { class: "group-head" }, el("h2", { text: "Pauses by agent" }), el("span", { class: "hint", text: "status:paused, 30d — rate-limit pressure" })), el("div", { class: "list" }, ...agentRows(m.pauses || {})))
      )
    )
  );
}
