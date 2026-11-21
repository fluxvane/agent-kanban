"use strict";
/* /oauth/consent: send the user's answer (same-origin JSON POST with the session cookie), then follow the
   redirect the server returns (the app's callback with a code, or with error=access_denied). Text only. */
(() => {
  const form = document.getElementById("consent");
  const err = document.getElementById("consent-error");
  const buttons = [...form.querySelectorAll("button")];

  async function answer(decision) {
    const role = (form.querySelector("input[name=role]:checked") || {}).value || "worker";
    buttons.forEach((b) => (b.disabled = true));
    err.hidden = true;
    try {
      const r = await fetch("/oauth/consent", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ req: form.dataset.req, decision, role }),
        credentials: "same-origin",
      });
      const body = await r.json().catch(() => ({}));
      if (r.ok && body.redirect) {
        location.assign(body.redirect);
        return;
      }
      err.textContent = body.error_description || body.error || "Something went wrong (" + r.status + ")";
    } catch (e) {
      err.textContent = "Could not reach the server: " + e.message;
    }
    err.hidden = false;
    buttons.forEach((b) => (b.disabled = false));
  }

  form.addEventListener("submit", (e) => {
    e.preventDefault();
    answer("allow");
  });
  document.getElementById("deny").addEventListener("click", () => answer("deny"));
})();
