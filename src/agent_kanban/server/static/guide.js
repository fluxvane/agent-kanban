"use strict";
/* /guide: put this server's address into the commands and add a Copy button to every command block.
   Text only (textContent / innerText), nothing is parsed as HTML. */
(() => {
  const origin = location.origin;
  for (const n of document.querySelectorAll(".origin")) n.textContent = origin;

  for (const pre of document.querySelectorAll("pre[data-copy]")) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "g-copy";
    btn.textContent = "Copy";
    btn.addEventListener("click", async () => {
      const text = pre.querySelector("code").innerText;
      try {
        await navigator.clipboard.writeText(text);
        btn.textContent = "Copied";
      } catch (e) {
        const range = document.createRange(); // no clipboard permission: select it for a manual copy
        range.selectNodeContents(pre.querySelector("code"));
        getSelection().removeAllRanges();
        getSelection().addRange(range);
        btn.textContent = "Press ⌘C";
      }
      setTimeout(() => (btn.textContent = "Copy"), 1600);
    });
    pre.append(btn);
  }
})();
