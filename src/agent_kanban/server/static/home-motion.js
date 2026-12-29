"use strict";
/* Home page, timing: turns the scroll position into a progress of 0..1 for each scene, a little behind the wheel so a
   notch does not jump. The page scrolls natively; nothing here moves or blocks it. Frames run only while something still
   moves. With reduced motion, a very low window or no script, <html> has no `motion` class and the page is a normal
   document (see home.css). */
const HomeMotion = (() => {
  const clamp = (v, a = 0, b = 1) => Math.min(b, Math.max(a, v));
  /** 0 before a, 1 after b, eased in between. */
  const ramp = (p, a, b) => {
    const t = clamp((p - a) / (b - a));
    return t * t * (3 - 2 * t);
  };
  const mix = (a, b, t) => a + (b - a) * t;

  const calm = window.matchMedia("(prefers-reduced-motion: reduce)");
  // Leave room for the copy, task card and progress rail when the card sits below the copy.
  const compact = window.matchMedia("(max-width: 359px), (max-height: 599px), (max-width: 860px) and (max-height: 699px)");

  function start(createTour) {
    const root = document.documentElement;
    let tour;
    let spans = [];
    let at = null; // the smoothed scroll position
    let queued = 0;
    let last = 0;
    let late = 0;

    const measure = () => {
      // The pins use the small viewport height, even when a mobile browser hides its toolbar.
      const vh = tour.scenes[0].el.querySelector(".pin").offsetHeight;
      spans = tour.scenes.map(({ el }) => {
        const top = el.getBoundingClientRect().top + window.scrollY;
        return [top, Math.max(1, el.offsetHeight - vh)];
      });
    };
    const step = (now) => {
      queued = 0;
      const dt = Math.min(64, now - last || 16);
      // only frames in the middle of a run say something about speed; the first one follows a pause
      if (last) late = dt > 26 ? late + 1 : Math.max(0, late - 0.5);
      if (late > 12) {
        late = 0;
        tour.slow();
      }
      last = now;
      const target = window.scrollY;
      const far = Math.abs(target - at) > root.clientHeight * 3; // a jump to #setup is not a ride through every scene
      at = at === null || far ? target : mix(at, target, 1 - Math.exp(-dt / 90));
      if (Math.abs(target - at) < 0.4) at = target;
      const progress = spans.map(([top, length]) => clamp((at - top) / length));
      tour.scenes.forEach((s, i) => {
        if (s.p !== progress[i]) s.update((s.p = progress[i]));
      });
      tour.frame(progress);
      if (at !== target) request();
      else last = 0;
    };
    const request = () => {
      if (!queued && root.classList.contains("motion")) queued = requestAnimationFrame(step);
    };
    const relayout = () => {
      if (calm.matches || compact.matches) {
        if (!root.classList.contains("motion")) return;
        root.classList.remove("motion");
        cancelAnimationFrame(queued);
        queued = 0;
        at = null;
        for (const n of document.querySelectorAll("[data-moves]")) n.removeAttribute("style"); // back to the plain document
        return;
      }
      // A plain document never needs a WebGL context. Reuse the tour across orientation changes.
      tour ??= createTour();
      root.classList.add("motion");
      tour.scenes.forEach((s) => (s.p = null));
      measure();
      request();
    };
    window.addEventListener("scroll", request, { passive: true });
    window.addEventListener("resize", relayout);
    window.addEventListener("load", relayout);
    calm.addEventListener("change", relayout);
    compact.addEventListener("change", relayout);
    relayout();
  }

  return { start, clamp, ramp, mix };
})();
