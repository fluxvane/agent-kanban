"use strict";
/* The plan of a quarter or a year, in the Roadmap tab: "Plan" (progress, risks, and every task grouped by release) and
   "Timeline" (releases as bars). The third view of the tab, "Releases", is the list of app-roadmap.js.
   Backend: GET /api/roadmap (core/roadmap.py), which computes health, deadlines and percentages; this file only words
   and draws them. Loaded after app-calendar.js, whose day helpers it uses. */

const PLAN_VIEWS = [
  ["plan", "Plan"],
  ["timeline", "Timeline"],
  ["releases", "Releases"],
];
const PLAN_ROWS = 25; // tasks shown per group; the rest are behind "Show all"
const HEALTH = {
  on_track: ["On track", "good"],
  at_risk: ["At risk", "warn"],
  off_track: ["Off track", "bad"],
  ready: ["Ready", "good"],
  released: ["Released", ""],
  empty: ["No tasks", ""],
};
const PLAN_PARTS = [
  ["done", "Done"],
  ["in_progress", "In progress"],
  ["blocked", "Blocked"],
  ["human", "Waits for a person"],
  ["todo", "To do"],
];
const isOpenCard = (c) => !CLOSED.has(c.status);
// [key, text, test]: the filters above the tasks; the figures of the summary switch them too
const PLAN_FILTERS = [
  ["all", "All", () => true],
  ["overdue", "Overdue", (c) => c.deadline === "overdue"],
  ["soon", "Due in 7 days", (c) => c.deadline === "today" || c.deadline === "soon"],
  ["blocked", "Blocked", (c) => c.status === "blocked"],
  ["human", "Waits for a person", (c) => c.status === "human"],
  ["bugs", "Open bugs", (c) => c.type === "bug" && isOpenCard(c)],
  ["undated", "No deadline", (c) => c.deadline === "none"],
  ["done", "Done", (c) => c.status === "done"],
];
const plan = {
  data: null, // the payload of the period in view
  url: "", // what it was loaded with
  error: "",
  seq: 0,
  filter: "all",
  pick: null, // {group, from, to}: the tasks behind a mark of the timeline, instead of a filter
  folded: new Map(), // group key -> folded or not, once the reader chose; otherwise finished releases are folded
  full: new Set(), // groups that show every row
};

// ---------------------------------------------------------------- periods
function periodOf(span, iso) {
  const [year, month] = iso.split("-").map(Number);
  if (span === "year") return { from: `${iso.slice(0, 4)}-01-01`, to: `${iso.slice(0, 4)}-12-31`, label: iso.slice(0, 4) };
  const q = Math.floor((month - 1) / 3);
  return { from: isoDay(new Date(year, q * 3, 1, 12)), to: isoDay(new Date(year, q * 3 + 3, 0, 12)), label: `Q${q + 1} ${iso.slice(0, 4)}` };
}
const planPeriod = () => periodOf(state.plan.span, state.plan.day || today());
const daysBetween = (a, b) => Math.round((dayDate(b) - dayDate(a)) / 86400000);
// Where a day sits on the timeline, in percent of its width; `end` = the end of that day.
const dayAt = (p, iso, end) => (100 * (daysBetween(p.from, iso) + (end ? 1 : 0))) / (daysBetween(p.from, p.to) + 1);

function goPlan(change) {
  if (change.view !== "plan") plan.pick = null; // it belongs to the period and the view it was made in
  Object.assign(state.plan, change);
  const p = planPeriod();
  if (today() >= p.from && today() <= p.to) state.plan.day = ""; // follows the clock
  store.set("ak-roadmap", state.plan.view);
  writeURL();
  const loading = loadPlan(); // drops the data of another period before the page is painted
  renderRoadmap();
  loading.then(renderRoadmap);
}

// Never throws: a failed refresh keeps the old page.
async function loadPlan() {
  if (state.plan.view === "releases") return;
  const seq = ++plan.seq;
  const p = planPeriod();
  const url = "/api/roadmap?" + new URLSearchParams({ board: state.board, start: p.from, end: p.to, today: today() });
  if (plan.url !== url.replace(/&today=.*/, "")) plan.data = null; // another board or period: never show the old one under a new title
  plan.url = url.replace(/&today=.*/, "");
  try {
    const data = await apiTagged(url);
    if (seq !== plan.seq) return;
    plan.data = data;
    plan.error = "";
  } catch (e) {
    if (seq !== plan.seq || e.authRequired) return;
    plan.error = e.message || String(e);
  }
}
function leavePlan() {
  Object.assign(plan, { data: null, url: "", error: "", filter: "all", pick: null });
  plan.folded.clear();
  plan.full.clear();
}

// ---------------------------------------------------------------- shared bits
// The frame of all three views: title, view switch and "New release".
function roadmapHead(text) {
  const views = el(
    "div",
    { class: "cal-views", role: "group", "aria-label": "Roadmap view" },
    PLAN_VIEWS.map(([key, name]) => fk("plan-view:" + key, el("button", { type: "button", "aria-pressed": String(state.plan.view === key), text: name, onclick: () => goPlan({ view: key }) })))
  );
  const add = fk("new", docBtn("plus", "New release", () => releaseDialog(null), "btn"));
  add.id = "release-new";
  return el("div", { class: "page-head plan-head" }, el("div", {}, el("h1", { text: "Roadmap" }), el("p", { text })), el("div", { class: "row-actions" }, views, add));
}
function planBar() {
  const { span } = state.plan;
  const p = planPeriod();
  const now_ = today() >= p.from && today() <= p.to;
  const step = (by, text, ic) => fk("plan-step:" + by, el("button", { class: "icon-btn", type: "button", "aria-label": text, title: text, onclick: () => goPlan({ day: by < 0 ? addDays(p.from, -1) : addDays(p.to, 1) }) }, icon(ic)));
  const spans = el(
    "div",
    { class: "cal-views plan-spans", role: "group", "aria-label": "Period" },
    [["quarter", "Quarter"], ["year", "Year"]].map(([key, text]) => fk("plan-span:" + key, el("button", { type: "button", "aria-pressed": String(span === key), text, onclick: () => goPlan({ span: key }) })))
  );
  return el(
    "div",
    { class: "cal-bar" },
    step(-1, `Previous ${span}`, "chevl"),
    step(1, `Next ${span}`, "arrow"),
    el("h2", { "aria-live": "polite", text: p.label }),
    el("span", { class: "muted plan-range", text: `${shortDay(p.from)} – ${shortDay(p.to)}` }),
    now_ ? null : fk("plan-now", docBtn("", `This ${span}`, () => goPlan({ day: "" }), "btn btn-ghost btn-sm")),
    el("span", { class: "spacer" }),
    spans
  );
}
const healthPill = (h) => el("span", { class: "health", "data-tone": HEALTH[h][1], text: HEALTH[h][0] });
// Done, in progress, blocked and to do as one bar; the parts add up to the total.
function partsBar(f) {
  const bar = el("div", { class: "plan-parts", role: "img", "aria-label": PLAN_PARTS.map(([key, text]) => `${f[key]} ${text.toLowerCase()}`).join(", ") });
  for (const [key, text] of PLAN_PARTS) {
    if (!f[key]) continue;
    const seg = el("span", { "data-part": key, title: `${text}: ${f[key]}` });
    seg.style.flexGrow = f[key];
    bar.append(seg);
  }
  return bar;
}
function reasonText({ kind, n }) {
  return {
    late: `${plural(n, "open task")} past the target date`,
    overdue: `${n} overdue`,
    blocked: `${n} blocked`,
    human: `${n} ${n === 1 ? "waits" : "wait"} for a person`,
    after_target: `${n} due after the target date`,
    behind: `behind: ${n}% of the time has gone`,
  }[kind];
}
function releaseDates(r) {
  if (!r.target_date) return r.start_date ? `From ${shortDay(r.start_date)}, no target date` : "No dates";
  const range = (r.start_date ? shortDay(r.start_date) + " – " : "") + shortDay(r.target_date);
  if (r.status === "released") return range;
  const left = daysBetween(plan.data.today, r.target_date);
  return `${range} · ${left === 0 ? "today" : left > 0 ? `${plural(left, "day")} left` : `${plural(-left, "day")} past`}`;
}
// The deadline of a row in words, coloured by how pressing it is.
function deadlineCell(c) {
  if (c.deadline === "none") return el("span", { class: "plan-due none", text: "No deadline" });
  if (!c.due_date) return el("span", { class: "plan-due" });
  const days = daysBetween(plan.data.today, c.due_date);
  const note = { overdue: `${plural(-days, "day")} late`, today: "today", soon: `in ${plural(days, "day")}` }[c.deadline];
  return el("span", { class: "plan-due", "data-due": c.deadline, title: `Deadline: ${longDay(c.due_date)}` }, el("span", { text: shortDay(c.due_date) }), note ? el("b", { text: note }) : null);
}

// ---------------------------------------------------------------- Plan
function planSummary(d) {
  const f = d.figures;
  const p = planPeriod();
  const past = d.today > d.end;
  const left = daysBetween(d.today, d.end);
  const time = past ? "This period is over" : d.today < d.start ? `Starts in ${plural(daysBetween(d.today, d.start), "day")}` : `${d.elapsed}% of the time has gone · ${left ? plural(left, "day") + " left" : "last day"}`;
  const gone = el("span");
  gone.style.width = (past ? 100 : d.today < d.start ? 0 : d.elapsed) + "%";
  const figure = (filter, n, text, tone) =>
    fk(
      "plan-fig:" + filter,
      el("button", { class: "plan-fig" + (n && tone ? " " + tone : ""), type: "button", "aria-pressed": String(plan.filter === filter && !plan.pick), onclick: () => setPlanFilter(plan.filter === filter ? "all" : filter) }, el("b", { text: n }), el("span", { text }))
    );
  const open = d.bugs.length + f.bugs_open;
  return el(
    "section",
    { class: "plan-sum", "aria-label": `Progress of ${p.label}` },
    el(
      "div",
      { class: "plan-main" },
      el("div", { class: "plan-pct" }, el("b", { text: f.percent === null ? "–" : f.percent + "%" }), el("span", { text: f.total ? `${f.done} of ${plural(f.total, "task")} done` : "No tasks planned" })),
      el(
        "div",
        { class: "plan-bars" },
        f.total ? partsBar(f) : el("div", { class: "plan-parts" }),
        el(
          "ul",
          { class: "bd-legend" },
          PLAN_PARTS.filter(([key]) => key !== "human" || f.human).map(([key, text]) => el("li", {}, el("span", { class: "plan-dot", "data-part": key }), el("span", { text }), el("b", { text: f[key] }))),
          f.cancelled ? el("li", { class: "muted", title: "Cancelled tasks are not part of the percentage", text: `${f.cancelled} cancelled, not counted` }) : null
        ),
        el("div", { class: "plan-time", "aria-hidden": "true" }, gone),
        el("p", { class: "muted", text: time })
      )
    ),
    el("div", { class: "plan-figs" }, figure("overdue", f.overdue, "Overdue", "bad"), figure("soon", f.due_soon, "Due in 7 days", "warn"), figure("blocked", f.blocked, "Blocked", "bad"), figure("bugs", open, open === 1 ? "Open bug" : "Open bugs", "warn"), figure("undated", f.no_deadline, "No deadline"))
  );
}
function setPlanFilter(filter) {
  plan.filter = filter;
  plan.pick = null;
  renderRoadmap();
}
const inDays = (c, { from, to }) => c.due_date >= from && c.due_date <= to && c.status !== "cancelled";
const daysText = ({ from, to }) => (from === to ? shortDay(from) : `${shortDay(from)} – ${shortDay(to)}`);

function planRow(c, group) {
  return el(
    "li",
    {},
    fk(
      `plan:${group}:${c.id}`,
      el(
        "button",
        { class: "plan-row" + (isOpenCard(c) ? "" : " closed"), type: "button", title: `Open #${c.id}`, onclick: () => openDrawer(c.id) },
        el("span", { class: "plan-task" }, typeIcon(c.type), el("span", { class: "card-id", text: "#" + c.id }), el("span", { class: "plan-name", text: c.title })),
        el("span", { class: "plan-status" }, statusPill(c.status), c.blocker_kind ? el("span", { class: "tag release-kind", text: c.blocker_kind }) : null),
        el("span", { class: "plan-who" + (c.assignee ? "" : " none"), text: c.assignee || "Unassigned" }),
        prio(c.priority),
        deadlineCell(c)
      )
    )
  );
}

// One foldable block of tasks. `head` is what stands next to the name, `extra` what comes under it.
function planGroup(key, name, cards, { head, extra, folded, tone, open } = {}) {
  const { pick } = plan;
  const all = plan.filter === "all" && !pick;
  const test = PLAN_FILTERS.find(([k]) => k === plan.filter)[2];
  const rows = pick ? cards.filter((c) => pick.group === key && inDays(c, pick)) : cards.filter(test);
  if (!all && !rows.length) return null;
  const shut = all && (plan.folded.has(key) ? plan.folded.get(key) : !!folded);
  const shown = plan.full.has(key) ? rows : rows.slice(0, PLAN_ROWS);
  const toggle = fk(
    "plan-group:" + key,
    el(
      "button",
      {
        class: "plan-toggle",
        type: "button",
        "aria-expanded": String(!shut),
        onclick: () => {
          if (!all) return; // a filter shows what it finds
          plan.folded.set(key, !shut);
          renderRoadmap();
        },
      },
      icon("chevl", "sm release-chev"),
      el("b", { text: name })
    )
  );
  const list = rows.length
    ? el("ul", { class: "plan-list" }, shown.map((c) => planRow(c, key)))
    : el("p", { class: "muted plan-none", text: "No tasks yet. Put them in from a task, or in bulk from the Backlog." });
  const more =
    rows.length > shown.length
      ? fk("plan-more:" + key, docBtn("", `Show all ${rows.length}`, () => (plan.full.add(key), renderRoadmap()), "btn btn-ghost btn-sm plan-more"))
      : null;
  return el("section", { class: "plan-group", "data-key": key, "data-tone": tone || null, "aria-label": name }, el("div", { class: "plan-group-head" }, toggle, head || null, open || null), extra || null, shut ? null : list, shut ? null : more);
}

function planRelease(r) {
  const f = r.figures;
  const key = "release:" + releaseKey(r);
  const pct = f.percent === null ? null : el("b", { class: "plan-rel-pct", text: f.percent + "%" });
  const head = el(
    "div",
    { class: "plan-rel-meta" },
    healthPill(r.health),
    state.board === "*" ? el("span", { class: "tag", text: r.board }) : null,
    el("span", { class: "muted", text: releaseDates(r) })
  );
  const edit = fk("plan-edit:" + key, el("button", { class: "icon-btn", type: "button", "aria-label": `Edit release ${r.name}`, title: "Edit release", onclick: () => editPlanRelease(r) }, icon("edit")));
  const extra = el(
    "div",
    { class: "plan-rel" },
    r.goal ? el("p", { class: "release-goal", text: r.goal }) : null,
    f.total ? el("div", { class: "plan-rel-bar" }, partsBar(f), pct, el("span", { class: "muted", text: `${f.done} of ${f.total} done` + (f.bugs ? ` · ${f.bugs_open} of ${plural(f.bugs, "bug")} open` : "") })) : null,
    r.reasons.length ? el("p", { class: "plan-why", "data-tone": HEALTH[r.health][1] }, icon("alert", "sm"), r.reasons.map(reasonText).join(" · ")) : null
  );
  return planGroup(key, r.name, r.cards, { head, extra, folded: r.health === "released" || r.health === "ready", tone: HEALTH[r.health][1], open: edit });
}
// The dialog needs the row of the releases list (it counts the open cards before it marks a release released).
async function editPlanRelease(r) {
  try {
    if (!roadmap.list) await loadReleases();
    const row = (roadmap.list || []).find((x) => releaseKey(x) === releaseKey(r));
    if (row) releaseDialog(row);
  } catch (e) {
    fail(e);
  }
}

function planBody(d) {
  const all = [...d.releases.flatMap((r) => r.cards), ...d.tasks];
  const everything = [...all, ...d.bugs];
  const chips = el(
    "div",
    { class: "plan-filters", role: "group", "aria-label": "Show" },
    plan.pick ? fk("plan-pick", el("button", { type: "button", "aria-pressed": "true", title: "Show all tasks", onclick: () => setPlanFilter("all") }, `Deadlines ${daysText(plan.pick)}`, icon("x", "sm"))) : null,
    PLAN_FILTERS.map(([key, text, test]) => {
      const n = (key === "bugs" ? everything : all).filter(test).length;
      if (key === "human" && !n && plan.filter !== key) return null; // rare: only when there are some
      return fk("plan-filter:" + key, el("button", { type: "button", "aria-pressed": String(plan.filter === key && !plan.pick), onclick: () => setPlanFilter(key) }, text, el("span", { class: "count", text: n })));
    })
  );
  const groups = [
    ...d.releases.map(planRelease),
    d.tasks.length ? planGroup("loose", d.releases.length ? "Due in this period, in none of these releases" : "Tasks due in this period", d.tasks) : null,
    // not part of the percentage, so only where bugs are asked for or everything is shown
    d.bugs.length && !plan.pick && (plan.filter === "all" || plan.filter === "bugs")
      ? planGroup("bugs", "Open bugs outside the plan", d.bugs, { head: el("span", { class: "muted", text: `${d.bugs.length} · in no release or deadline of this period, not counted above` }), folded: true })
      : null,
  ].filter(Boolean);
  if (!d.releases.length && !d.tasks.length) {
    groups.unshift(docsEmpty("Nothing planned for this period", "Create a release with a target date, or give tasks a deadline. Both show up here."));
  } else if (!groups.length) groups.push(docsEmpty("No tasks match", "Choose another filter."));
  return [planSummary(d), all.length || d.bugs.length ? chips : null, el("div", { class: "plan-groups" }, groups), planUndated(d)];
}
// Releases that no period can show: they have no date at all.
function planUndated(d) {
  if (!d.undated.length) return null;
  return el(
    "p",
    { class: "plan-undated muted" },
    `${plural(d.undated.length, "release")} without dates: `,
    d.undated.map((r) => fk("plan-undated:" + releaseKey(r), el("button", { class: "linkish", type: "button", title: "Set its dates", text: r.name, onclick: () => editPlanRelease(r) })))
  );
}

// ---------------------------------------------------------------- Timeline
const at = (node, left, width) => {
  node.style.left = left + "%";
  if (width !== undefined) node.style.width = width + "%";
  return node;
};
const clampPct = (x) => Math.max(0, Math.min(100, x));

function timelineMonths(p) {
  const out = [];
  for (let first = p.from; first <= p.to; first = calStep("month", first, 1)) {
    const next = calStep("month", first, 1);
    const left = dayAt(p, first);
    out.push(at(el("span", { class: "tl-month", text: dayText(first, { month: state.plan.span === "year" ? "short" : "long" }) }), left, dayAt(p, next) - left));
  }
  return out;
}
// The weeks of a quarter, by their Monday.
function timelineWeeks(p) {
  if (state.plan.span === "year") return [];
  const out = [];
  for (let d = addDays(weekStart(p.from), 7); d <= p.to; d = addDays(d, 7)) out.push(at(el("span", { class: "tl-week", text: +d.slice(8) }), dayAt(p, d)));
  return out;
}
// Deadlines under a bar, in the colour of the most pressing task. Days too close to be told apart share a mark, which
// stands on the first of them and says how many deadlines it holds; it opens exactly these tasks.
const MARK_DAYS = { quarter: 3, year: 12 }; // at least 16 px on the narrowest track
function timelineMarks(p, cards, group) {
  const marks = [];
  const gap = MARK_DAYS[p.label.startsWith("Q") ? "quarter" : "year"];
  const inside = cards.filter((c) => c.due_date >= p.from && inDays(c, p)).sort((a, b) => a.due_date.localeCompare(b.due_date));
  for (const c of inside) {
    const last = marks[marks.length - 1];
    if (last && daysBetween(last.from, c.due_date) < gap) Object.assign(last, { to: c.due_date, due: [...last.due, c] });
    else marks.push({ from: c.due_date, to: c.due_date, due: [c] });
  }
  return marks.map(({ from, to, due }) => {
    const pick = { group, from, to };
    const tone = ["overdue", "today", "soon", "later"].find((s) => due.some((c) => c.deadline === s)) || "done";
    const text = `${daysText(pick)}: ${plural(due.length, "deadline")}, ${due.filter(isOpenCard).length} open`;
    const go = () => {
      plan.pick = pick;
      goPlan({ view: "plan" });
    };
    const mark = el("button", { class: "tl-mark" + (due.length > 1 ? " many" : ""), type: "button", "data-due": tone, title: text, "aria-label": `${text}. Show them`, onclick: go }, due.length > 1 ? due.length : null);
    return Object.assign(at(mark, dayAt(p, from) + 50 / (daysBetween(p.from, p.to) + 1)), { pick });
  });
}
function timelineRelease(p, r) {
  const f = r.figures;
  const tone = HEALTH[r.health][1];
  const end = r.target_date || p.to;
  const text = `${r.name}: ${HEALTH[r.health][0].toLowerCase()}, ${releaseDates(r)}${f.percent === null ? "" : `, ${f.percent}% done`}`;
  const track = el("div", { class: "tl-track" });
  if (r.start_date) {
    const left = clampPct(dayAt(p, r.start_date));
    const right = clampPct(dayAt(p, end, true));
    const cut = (r.start_date < p.from ? " cut-l" : "") + (end > p.to || !r.target_date ? " cut-r" : "");
    if (right > left) {
      const fill = el("span", { class: "tl-fill" });
      fill.style.width = (f.percent || 0) + "%";
      track.append(at(el("div", { class: "tl-bar" + cut, "data-tone": tone, title: text }, fill, el("span", { class: "tl-pct", text: f.percent === null ? "No tasks" : f.percent + "%" })), left, right - left));
    } else track.append(el("span", { class: "tl-out", text: `Was due ${shortDay(end)}` }));
  } else if (r.target_date < p.from) track.append(el("span", { class: "tl-out", text: `Was due ${shortDay(r.target_date)}` }));
  else if (r.target_date) {
    // no start date: a milestone; its label goes to the side that has room
    const x = dayAt(p, r.target_date, true);
    track.append(at(el("span", { class: "tl-stone" + (x > 70 ? " flip" : ""), "data-tone": tone, title: text }, el("i"), el("span", { text: `${shortDay(r.target_date)}${f.percent === null ? "" : ` · ${f.percent}%`}` })), x));
  } else track.append(el("span", { class: "tl-out", text: "No dates" }));
  track.append(...timelineMarks(p, r.cards, "release:" + releaseKey(r)));
  const name = fk(
    "tl:" + releaseKey(r),
    el("button", { class: "tl-name", type: "button", "aria-label": `${text}. Show its tasks`, onclick: () => showInPlan("release:" + releaseKey(r)) }, el("b", { text: r.name }), el("span", { class: "tl-sub" }, healthPill(r.health), state.board === "*" ? el("span", { class: "tag", text: r.board }) : null))
  );
  return el("div", { class: "tl-row" }, name, track);
}
function showInPlan(key) {
  plan.filter = "all";
  plan.pick = null;
  plan.folded.set(key, false);
  goPlan({ view: "plan" });
  const node = $$("#view-roadmap .plan-group").find((n) => n.dataset.key === key);
  if (node) node.scrollIntoView({ block: "start", behavior: motionOK() ? "smooth" : "auto" });
}
function planTimeline(d) {
  const p = planPeriod();
  if (!d.releases.length && !d.tasks.length) return [docsEmpty("Nothing planned for this period", "Give a release a start and a target date to see it here as a bar."), planUndated(d)];
  const rows = d.releases.map((r) => timelineRelease(p, r));
  if (d.tasks.length) {
    const name = fk("tl:loose", el("button", { class: "tl-name", type: "button", onclick: () => showInPlan("loose") }, el("b", { text: "Other tasks" }), el("span", { class: "tl-sub muted", text: plural(d.tasks.length, "deadline") })));
    rows.push(el("div", { class: "tl-row" }, name, el("div", { class: "tl-track" }, timelineMarks(p, d.tasks, "loose"))));
  }
  let now_ = null;
  if (d.today >= p.from && d.today <= p.to) {
    const x = dayAt(p, d.today) + 50 / (daysBetween(p.from, p.to) + 1);
    now_ = at(el("div", { class: "tl-now" + (x > 95 ? " last" : x < 5 ? " first" : "") }, el("span", { text: "Today" })), x); // the label stays inside at both ends
  }
  const key = (cls, text, attrs) => el("li", {}, el("span", { class: cls, ...attrs }), el("span", { text }));
  return [
    el(
      "div",
      { class: "tl", role: "region", "aria-label": `Timeline of ${p.label}`, tabindex: "0" },
      el("div", { class: "tl-in" }, el("div", { class: "tl-row tl-scale" }, el("div", { class: "tl-name" }), el("div", { class: "tl-track" }, timelineMonths(p), timelineWeeks(p))), rows, el("div", { class: "tl-row tl-over", "aria-hidden": "true" }, el("div", { class: "tl-name" }), el("div", { class: "tl-track" }, now_)))
    ),
    el(
      "ul",
      { class: "bd-legend tl-legend" },
      key("tl-key", "On track", { "data-tone": "good" }),
      key("tl-key", "At risk", { "data-tone": "warn" }),
      key("tl-key", "Off track", { "data-tone": "bad" }),
      key("tl-key stone", "Target date without a start date"),
      key("tl-mark", "Deadline of a task", { "data-due": "later" }),
      key("tl-mark", "Overdue", { "data-due": "overdue" })
    ),
    planUndated(d),
  ];
}

function renderPlan() {
  const v = $("#view-roadmap");
  const { data, error } = plan;
  const where = state.board === "*" ? "all boards" : state.board;
  setBusy(v, !data && !error);
  let body;
  if (error && !data) body = docsEmpty("Couldn't load the roadmap", error);
  else if (!data) body = [skEl("div", "plan-sum", [1.2, 0.8, 1]), skEl("div", "row sk-row", [1.2, 0.8, 1])];
  else body = state.plan.view === "timeline" ? planTimeline(data) : planBody(data);
  const text = state.plan.view === "timeline" ? `When the releases of ${where} run, and the deadlines of their tasks.` : `What ${where} ${state.board === "*" ? "have" : "has"} to deliver, how far that is, and what stands in the way.`;
  const old = $(".tl", v);
  const x = old ? old.scrollLeft : null;
  keepFocus(v, () => v.replaceChildren(el("div", { class: "page plan-page" }, roadmapHead(text), planBar(), body)));
  const tl = $(".tl", v);
  if (!tl) return;
  if (x !== null) tl.scrollLeft = x;
  else if ($(".tl-now", tl)) tl.scrollLeft = $(".tl-now", tl).offsetLeft - tl.clientWidth / 3; // on a phone: start at today
}
