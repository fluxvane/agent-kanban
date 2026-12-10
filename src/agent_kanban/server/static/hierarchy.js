"use strict";
/* Issue types and the three-level hierarchy, mirrored from core/hierarchy.py:
   epic > story/task/bug > subtask. The server enforces the rules; the UI uses them to offer only valid
   choices. Pure functions over task rows (no DOM), so tests/js/hierarchy_test.js runs them under node. */
(function (root) {
  const TYPES = ["epic", "story", "task", "bug", "subtask"];
  const MID = ["story", "task", "bug"];
  const NO_EPIC = "none";
  const TYPE_META = {
    epic: { label: "Epic", icon: "bolt" },
    story: { label: "Story", icon: "bookmark" },
    task: { label: "Task", icon: "check" },
    bug: { label: "Bug", icon: "bug" },
    subtask: { label: "Subtask", icon: "subtask" },
  };

  // A row from a server that predates types has none: it is a task.
  function typeOf(t) {
    return t && TYPE_META[t.type] ? t.type : "task";
  }

  // The types a new child of `parent` may take, the default first; [] when it cannot have children.
  // No parent: a top-level task, story, bug or epic.
  function childTypes(parent) {
    if (!parent) return ["task", "story", "bug", "epic"];
    const pt = typeOf(parent);
    if (pt === "epic") return ["task", "story", "bug"];
    return pt === "subtask" ? [] : ["subtask"];
  }

  // The types task `t` may switch to without breaking its parent or its children.
  function allowedTypes(t) {
    const anc = t.ancestors || [];
    const pt = t.parent_id ? (anc.length ? anc[anc.length - 1].type : null) : null;
    if (t.parent_id && !pt) return [typeOf(t)]; // the parent is hidden from this viewer: leave the type alone
    const kids = new Set((t.children || []).map((c) => typeOf(c)));
    const fitsParent = (x) => (x === "epic" ? !t.parent_id : MID.includes(x) ? !t.parent_id || pt === "epic" : MID.includes(pt));
    const fitsChildren = (x) => (x === "subtask" ? !kids.size : [...kids].every((k) => (x === "epic" ? MID : ["subtask"]).includes(k)));
    return TYPES.filter((x) => fitsParent(x) && fitsChildren(x));
  }

  // The epic a task belongs to: itself for an epic, else the epic among its ancestors, or null.
  function epicOf(t) {
    if (typeOf(t) === "epic") return { id: t.id, title: t.title };
    const a = (t.ancestors || []).find((x) => x.type === "epic");
    return a ? { id: a.id, title: a.title } : null;
  }

  // Swimlanes for `tasks`: one per epic (by priority, then id), then one for tasks without an epic.
  // `rows` are every task the page knows, so a lane header shows the epic's progress and status; an epic
  // outside them (closed, or on a hidden board) gets a header from the ancestor entry. An epic is its lane's
  // header, never a card in it.
  function epicLanes(tasks, rows) {
    const byId = new Map((rows || []).map((t) => [t.id, t]));
    const lanes = new Map();
    for (const t of tasks) {
      const ep = epicOf(t);
      const key = ep ? String(ep.id) : NO_EPIC;
      if (!lanes.has(key)) lanes.set(key, { key, epic: ep ? byId.get(ep.id) || { id: ep.id, title: ep.title, type: "epic" } : null, tasks: [] });
      if (!ep || ep.id !== t.id) lanes.get(key).tasks.push(t);
    }
    return [...lanes.values()].sort((a, b) => {
      if (!a.epic || !b.epic) return a.epic ? -1 : b.epic ? 1 : 0;
      return (a.epic.priority || 2) - (b.epic.priority || 2) || a.epic.id - b.epic.id;
    });
  }

  const api = { TYPES, TYPE_META, NO_EPIC, typeOf, childTypes, allowedTypes, epicOf, epicLanes };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.HIER = api;
})(typeof window !== "undefined" ? window : globalThis);
