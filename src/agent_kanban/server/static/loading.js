"use strict";
/* Loading feedback shared by every request the board UI makes (loaded before app-base.js).
   - A thin progress bar (#progress) under the top bar while any tracked request runs. It only appears after
     SHOW_AFTER_MS, so quick calls do not flash it.
   - A spinner on the button that triggered a write: the last button the user clicked / submitted with is marked
     aria-busy while its POST/PUT/DELETE is in flight (CSS draws the spinner; the click target stays disabled). */

const SHOW_AFTER_MS = 200;
const ACTION_WINDOW_MS = 1500; // a write counts as caused by a click at most this long after it

let inflight = 0;
let barTimer = 0;
let lastAction = { el: null, at: 0 };

function remember(btn) {
  lastAction = { el: btn, at: Date.now() };
}
document.addEventListener(
  "click",
  (e) => {
    const b = e.target instanceof Element ? e.target.closest("button, .btn, [role=button]") : null;
    if (b) remember(b);
  },
  true
);
document.addEventListener(
  "submit",
  (e) => {
    const b = e.submitter || (e.target instanceof Element ? e.target.querySelector("button[type=submit]") : null);
    if (b) remember(b);
  },
  true
);

function bar(on) {
  const b = document.getElementById("progress");
  if (b) b.classList.toggle("on", on);
}

/* Track one request. `write`: also mark the triggering button busy. Resolves/rejects exactly like `p`. */
function trackRequest(p, write) {
  inflight++;
  if (inflight === 1) barTimer = setTimeout(() => bar(true), SHOW_AFTER_MS);
  const btn = write && lastAction.el && Date.now() - lastAction.at < ACTION_WINDOW_MS && lastAction.el.isConnected ? lastAction.el : null;
  if (btn) btn.setAttribute("aria-busy", "true");
  return p.finally(() => {
    if (--inflight === 0) {
      clearTimeout(barTimer);
      bar(false);
    }
    if (btn) btn.removeAttribute("aria-busy");
  });
}
