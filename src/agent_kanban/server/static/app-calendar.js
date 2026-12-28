"use strict";
/* The Calendar tab: tasks on the day of their deadline (`due_date`), as Today, Week or Month. It draws the board's
   payload (/api/board) through the shared filter bar, so it needs no request of its own. Also the deadline tag of the
   cards and the deadline field of the drawer. Loaded after app-roadmap.js.
   A deadline is a calendar day, "YYYY-MM-DD", and is compared as text; "today" is the viewer's own day. */

const CAL_VIEWS = [
  ["today", "Today"],
  ["week", "Week"],
  ["month", "Month"],
];
const CAL_CELL_MAX = 3; // tasks shown in a day of the month; the rest are behind "+N more"

// ---------------------------------------------------------------- days
// Noon, so that a daylight saving change never moves a day.
const dayDate = (iso) => {
  const [y, m, d] = iso.split("-").map(Number);
  return new Date(y, m - 1, d, 12);
};
const isoDay = (d) => [String(d.getFullYear()).padStart(4, "0"), String(d.getMonth() + 1).padStart(2, "0"), String(d.getDate()).padStart(2, "0")].join("-");
const today = () => isoDay(new Date());
function addDays(iso, n) {
  const d = dayDate(iso);
  d.setDate(d.getDate() + n);
  return isoDay(d);
}
const weekStart = (iso) => addDays(iso, -((dayDate(iso).getDay() + 6) % 7)); // weeks start on Monday
// The days a view shows. A month is whole weeks, so it also holds days of the months next to it.
function calDays(view, iso) {
  if (view === "today") return [iso];
  const run = (from, n) => Array.from({ length: n }, (_, i) => addDays(from, i));
  if (view === "week") return run(weekStart(iso), 7);
  const d = dayDate(iso);
  const first = weekStart(iso.slice(0, 8) + "01");
  const last = isoDay(new Date(d.getFullYear(), d.getMonth() + 1, 0, 12));
  const days = run(first, 42);
  return days.slice(0, days[35] > last ? (days[28] > last ? 28 : 35) : 42);
}
// The day the previous (-1) or next (1) page is on. A month step lands on the 1st: the 31st has no twin in every month.
function calStep(view, iso, by) {
  if (view !== "month") return addDays(iso, view === "week" ? 7 * by : by);
  const d = dayDate(iso);
  return isoDay(new Date(d.getFullYear(), d.getMonth() + by, 1, 12));
}
const isOverdue = (t) => !!t.due_date && t.due_date < today() && !CLOSED.has(t.status);
// the viewer's language, but always the Gregorian calendar: it is the one the grid is built on
const dayText = (iso, opts) => dayDate(iso).toLocaleDateString(undefined, { ...opts, calendar: "gregory" });
const shortDay = (iso) => dayText(iso, { month: "short", day: "numeric", ...(iso.slice(0, 4) === today().slice(0, 4) ? {} : { year: "numeric" }) });
const longDay = (iso) => dayText(iso, { weekday: "long", year: "numeric", month: "long", day: "numeric" });

// ---------------------------------------------------------------- the deadline on a card and in the drawer
function dueTag(t) {
  const open = !CLOSED.has(t.status);
  const late = isOverdue(t);
  const now = open && t.due_date === today();
  return el(
    "span",
    { class: "tag due-tag" + (late ? " late" : now ? " now" : ""), title: `Deadline: ${longDay(t.due_date)}` },
    icon("calendar-days", "sm"),
    el("span", { text: late ? `Overdue ${shortDay(t.due_date)}` : now ? "Due today" : `Due ${shortDay(t.due_date)}` })
  );
}
// A day chosen in the picker saves at once. A typed one saves when the field is left: the browser reports a date after
// every digit, and each would be saved.
function dueField(t) {
  const current = t.due_date || "";
  const box = el("input", { class: "field", type: "date", value: current, "aria-label": "Deadline" });
  let typed = false;
  let saved = current;
  const commit = async () => {
    typed = false;
    if (box.validity.badInput) return void (box.value = saved); // half a date is not a wish to clear it
    const next = box.value;
    if (next === saved) return;
    const before = saved;
    saved = next;
    if (!(await save(t.id, { due_date: next }, next ? `Deadline set to ${shortDay(next)}` : "Deadline cleared"))) box.value = saved = before;
  };
  box.addEventListener("keydown", (e) => {
    if (e.key === "Enter") return box.blur();
    if (e.key !== "Tab") typed = true;
  });
  box.addEventListener("change", () => typed || commit());
  box.addEventListener("blur", commit);
  return box;
}

// ---------------------------------------------------------------- render
const byUrgency = (a, b) => CLOSED.has(a.status) - CLOSED.has(b.status) || a.priority - b.priority || a.id - b.id;

function goCalendar(view, day) {
  state.cal = { view, day: day === today() ? "" : day }; // "" follows the clock past midnight
  store.set("ak-calendar", view);
  writeURL();
  renderCalendar();
  $("#view-calendar").closest(".views").scrollTop = 0;
}

function calRow(t) {
  const bits = [typeIcon(typeOf(t)), statusPill(t.status), ...hierarchyChips(t, false), laneTag(t.lane)];
  if (t.repo) bits.push(el("span", { class: "tag repo", text: t.repo }));
  if (state.board === "*") bits.push(el("span", { class: "tag", text: t.board }));
  if (t.assignee) bits.push(dotSep(), el("span", { text: t.assignee }));
  if (isOverdue(t)) bits.push(dueTag(t));
  const row = inboxRow(t, bits, "", []);
  fk("cal-row:" + t.id, $(".row-main", row));
  return row;
}

function calItem(t) {
  const late = isOverdue(t);
  const cls = "cal-item" + (late ? " late" : "") + (CLOSED.has(t.status) ? " closed" : "");
  const text = `#${t.id} ${t.title}, ${label(t.status)}${late ? ", overdue" : ""}`;
  return fk(
    "cal-item:" + t.id,
    el("button", { class: cls, type: "button", "data-status": t.status, title: text, "aria-label": text, onclick: () => openDrawer(t.id) }, el("span", { class: "cal-dot" }), el("span", { class: "cal-text", text: t.title }))
  );
}

function calDay(iso, tasks, view, month) {
  const shown = view === "month" && tasks.length > CAL_CELL_MAX ? tasks.slice(0, CAL_CELL_MAX - 1) : tasks;
  const late = tasks.some(isOverdue);
  const open = () => goCalendar("today", iso);
  const count = tasks.length ? el("span", { class: "cal-count" + (late ? " late" : ""), text: tasks.length }) : null;
  const num = el(
    "button",
    { class: "cal-num", type: "button", "aria-label": `${longDay(iso)}, ${plural(tasks.length, "task")}`, "aria-current": iso === today() ? "date" : null, onclick: open },
    view === "week" ? el("span", { class: "cal-wd", text: dayText(iso, { weekday: "short" }) }) : null,
    el("b", { text: +iso.slice(8) }),
    count
  );
  const more = tasks.length - shown.length;
  return el(
    "div",
    { class: "cal-day" + (view === "month" && iso.slice(0, 7) !== month ? " other" : "") + (iso === today() ? " is-today" : ""), "data-day": iso },
    fk("cal-day:" + iso, num),
    el("div", { class: "cal-items" }, shown.map(calItem), more ? fk("cal-more:" + iso, el("button", { class: "cal-more", type: "button", text: `+${more} more`, onclick: open })) : null)
  );
}

function calTitle(view, iso, days) {
  if (view === "today") return longDay(iso);
  if (view === "month") return dayText(iso, { month: "long", year: "numeric" });
  return `${shortDay(days[0])} – ${shortDay(days[6])}`;
}

// The rows of one day; today also lists what is past its deadline and still open.
function calAgenda(iso, dated) {
  const due = dated.filter((t) => t.due_date === iso).sort(byUrgency);
  const late = iso === today() ? dated.filter(isOverdue).sort((a, b) => a.due_date.localeCompare(b.due_date) || byUrgency(a, b)) : [];
  const group = (name, rows) => (rows.length ? el("section", { class: "group" }, el("div", { class: "group-head" }, el("h2", { text: `${name} (${rows.length})` })), el("div", { class: "list" }, rows.map(calRow))) : null);
  const groups = [group("Overdue", late), group(iso === today() ? "Due today" : "Due this day", due)].filter(Boolean);
  if (groups.length) return groups;
  return docsEmpty(iso === today() ? "Nothing due today" : "Nothing due this day", "Set a deadline in the task panel or when you create a task.");
}

function renderCalendar() {
  const v = $("#view-calendar");
  const { view } = state.cal;
  const iso = state.cal.day || today();
  const days = calDays(view, iso);
  setBusy(v, !data);
  const tasks = filteredTasks();
  const dated = tasks.filter((t) => t.due_date);
  const late = dated.filter(isOverdue).length;
  const undated = tasks.filter((t) => !t.due_date && !CLOSED.has(t.status)).length;

  const views = el(
    "div",
    { class: "cal-views", role: "group", "aria-label": "Calendar view" },
    CAL_VIEWS.map(([key, text]) =>
      // "Today" always goes to the current day; Week and Month keep the day in view
      fk("cal-view:" + key, el("button", { type: "button", "aria-pressed": String(view === key && (key !== "today" || iso === today())), text, onclick: () => goCalendar(key, key === "today" ? today() : iso) }))
    )
  );
  const step = (by, text, ic) => fk("cal-step:" + by, el("button", { class: "icon-btn", type: "button", "aria-label": text, title: text, onclick: () => goCalendar(view, calStep(view, iso, by)) }, icon(ic)));
  const unit = view === "today" ? "day" : view;
  const inView = view === "month" ? iso.slice(0, 7) === today().slice(0, 7) : days.includes(today());
  const bar = el(
    "div",
    { class: "cal-bar" },
    step(-1, `Previous ${unit}`, "chevl"),
    step(1, `Next ${unit}`, "arrow"),
    el("h2", { "aria-live": "polite", text: calTitle(view, iso, days) }),
    inView ? null : fk("cal-now", docBtn("", view === "today" ? "Back to today" : `This ${unit}`, () => goCalendar(view, today()), "btn btn-ghost btn-sm")),
    el("span", { class: "spacer" }),
    late && !(view === "today" && inView) ? fk("cal-late", docBtn("alert", `${late} overdue`, () => goCalendar("today", today()), "btn btn-sm cal-late")) : null
  );

  let body;
  if (!data) body = skEl("div", "row sk-row", [1.2, 0.8, 1]);
  else if (view === "today") body = calAgenda(iso, dated);
  else {
    const by = new Map(days.map((d) => [d, []]));
    for (const t of dated) if (by.has(t.due_date)) by.get(t.due_date).push(t);
    const head = view === "month" ? days.slice(0, 7).map((d) => el("div", { class: "cal-wd", "aria-hidden": "true", text: dayText(d, { weekday: "short" }) })) : [];
    body = el("div", { class: "cal-grid cal-" + view }, head, days.map((d) => calDay(d, by.get(d).sort(byUrgency), view, iso.slice(0, 7))));
  }
  const where = state.board === "*" ? "all boards" : state.board;
  const none = data && undated ? ` ${plural(undated, "open task")} without a deadline ${undated === 1 ? "is" : "are"} not shown.` : "";
  const head = el("div", { class: "page-head" }, el("div", {}, el("h1", { text: "Calendar" }), el("p", { text: `Tasks of ${where} by deadline.${none}` })), views);
  keepFocus(v, () => v.replaceChildren(el("div", { class: "page" }, head, bar, body)));
}
