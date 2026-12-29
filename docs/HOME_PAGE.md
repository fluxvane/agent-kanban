# The public home page

The page a visitor without a session sees at `/` when `KANBAN_LANDING_PAGE=1` (operators: "Public home page" in
`docs/OPERATIONS.md`). Its message is that two agents never claim the
same task; the scenes follow one task from an idea to done. It has no build step and no third-party code, and the
board never loads any of it.

## Files (`src/agent_kanban/server/static/`)

| File | What it does |
| --- | --- |
| `home.html` | All text, links and structured data. Complete without script |
| `home.css` | The plain document first; rules under `.motion` turn each `.scene` into a pinned stage |
| `home-motion.js` | Scroll position to a progress of 0..1 per scene, frames only while something moves |
| `home-scenes.js` | What text, task card and screenshots do at a given progress |
| `home-world.js` | Which boxes stand where, and the camera, as functions of one time value |
| `home-cards.js` | What is printed on the boxes |
| `home-stage.js` | Draws the boxes: WebGL2 with shadows, or a 2D canvas |
| `home-shots.json` | The screenshots: the only place that names an image file |
| `home-social.png` | The share image, 1200 x 630 |
| `robots.txt`, `sitemap.xml`, `llms.txt` | For crawlers and assistants; `{{ORIGIN}}` is `KANBAN_PUBLIC_URL` |

`server/routes/landing.py` decides who gets the page and turns `{{SHOT name}}` into an image.

## Scenes

| Time | `data-scene` | Shows |
| --- | --- | --- |
| 0-1 | `enter` | Two agents request one task; scrolling takes the camera into the board screenshot |
| 1-2 | `journey` | One task: To do, Claimed, In progress, Review, Done |
| 2-3 | `crew` | Two agents claim the same task and only one gets it; a dependency; a crash and a takeover |
| 3-4 | `inside` | Through the task card into the task page |
| 4-5 | `gallery` | Four views side by side |
| 5-6 | `finale` | The tasks form one board, and the button to open it |

## Replace the screenshots

The files marked `"temporary": true` in `home-shots.json` are captures of a local demo board and say so on the page.

1. Capture the screens below, in the dark theme, with demo data only: no real names, hosts or customers.
2. Save each as WebP or AVIF under the same name, or a new name of the form `[a-z0-9_-]+.webp`.
3. In `home-shots.json` set `file`, `width`, `height` and `alt`, and remove `temporary`: the note on the page goes away.
4. Run `uv run python -m unittest tests.test_landing_page`: it compares the sizes with the files.

Any size and aspect ratio works; the animation reads them from the page. Aim for less than 200 KB per file.

- [ ] `board` (scene 1), 2880 x 1800: the Board with cards in To do, Claimed, In progress, Waiting (CI) and Review. Set `focus`
      to the middle of one card as a share of width and height: the camera flies there.
- [ ] `task` (scene 4), 1440 wide, about 4200 high: the open task panel alone, from its status to the end of the activity
      log, with a lease, a checklist, a linked doc and several notes. The camera moves down it.
- [ ] `inbox` (scene 5), 2880 x 1800: questions from agents with the Answer button.
- [ ] `agents` (scene 5), 2880 x 1800: several live agents with a last note.
- [ ] `docs` (scene 5), 2880 x 1800: one decision, linked to a task.
- [ ] `dashboard` (scene 5), 2880 x 1800: the figures and the chart of created and done.
- [ ] `home-social.png`, 1200 x 630 PNG: the first screen of the page, without the buttons.

## Without motion, without a GPU

- Reduced motion, no script or a compact window: a normal document with the same text and pictures. The pinned tour
  needs at least 360 px of width and 600 px of height (700 px tall when the task card sits below the text at ≤ 860 px).
- No WebGL2, or one the browser reports as too slow: the same scenes on a 2D canvas, without shadows and print.
- Late frames: fewer pixels in steps, then no shadows.
- A phone has its own cameras and layout (`TRACKS` in `home-world.js`, `max-width: 860px` in `home.css`).

## Change the text

The questions stand in `home.html` twice, in `#faq` and in the structured data, and must match word for word (the test
checks). `llms.txt` repeats them for assistants: update it too. Say only what the product does today.
