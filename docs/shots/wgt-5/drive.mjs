// What drive.sh runs, in a checkout of the core: node drive.mjs <app url> <server url>. Chromium through
// its DevTools protocol, as the core's clients/web/docs/shots/wgt-3/check.mjs, where its first half comes
// from. Exits 1 when something is not as it says.
import { execFile, spawn } from "node:child_process";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { promisify } from "node:util";

const [app, server] = process.argv.slice(2);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
let failed = 0;
const check = (what, ok, got = "") => {
  if (!ok) failed += 1;
  console.log(`${ok ? "ok  " : "FAIL"} ${what}${got === "" ? "" : `  (${got})`}`);
};
const until = async (what, read, ms = 15_000) => {
  const end = Date.now() + ms;
  let got;
  do {
    got = await read().catch(() => null);
    if (got) return got;
    await sleep(50);
  } while (Date.now() < end);
  throw new Error(`never: ${what}`);
};

const profile = mkdtempSync(join(tmpdir(), "gluos-wgt5-"));
const browser = spawn(
  process.env.CHROMIUM ?? "chromium",
  ["--headless=new", "--no-sandbox", "--disable-gpu", "--remote-debugging-port=0", `--user-data-dir=${profile}`, "about:blank"],
  { stdio: ["ignore", "ignore", "pipe"], detached: true },
);
const stop = () => {
  try {
    process.kill(-browser.pid, "SIGKILL");
  } catch {}
};
process.on("exit", () => {
  stop();
  try {
    rmSync(profile, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
  } catch {}
});
const address = await new Promise((r) => {
  let said = "";
  browser.stderr.on("data", (d) => {
    said += d;
    const m = /DevTools listening on (\S+)/.exec(said);
    if (m) r(m[1]);
  });
});
const ws = new WebSocket(address);
await new Promise((r) => ws.addEventListener("open", r, { once: true }));

let nextId = 1;
const pending = new Map();
const contexts = new Map(); // `${session}:${id}` of each document's own world → { session, id, tab, frame }
const tabOf = new Map(); // session → its tab's own session
const errors = [];
const send = (method, params = {}, sessionId) =>
  new Promise((resolve, reject) => {
    const id = nextId++;
    pending.set(id, { resolve, reject });
    ws.send(JSON.stringify({ id, method, params, ...(sessionId && { sessionId }) }));
  });
const watch = async (session) => {
  await send("Runtime.enable", {}, session);
  await send("Page.enable", {}, session).catch(() => {});
  await send("Target.setAutoAttach", { autoAttach: true, waitForDebuggerOnStart: false, flatten: true }, session);
};
ws.addEventListener("message", ({ data }) => {
  const { id, method, params, result, error, sessionId } = JSON.parse(data);
  if (id) {
    const { resolve, reject } = pending.get(id);
    pending.delete(id);
    return error ? reject(new Error(error.message)) : resolve(result);
  }
  if (method === "Target.attachedToTarget" && sessionId) {
    tabOf.set(params.sessionId, tabOf.get(sessionId) ?? sessionId);
    void watch(params.sessionId).catch(() => {});
  } else if (method === "Runtime.executionContextCreated" && params.context.auxData?.isDefault)
    contexts.set(`${sessionId}:${params.context.id}`, {
      session: sessionId,
      id: params.context.id,
      tab: tabOf.get(sessionId) ?? sessionId,
    });
  else if (method === "Runtime.executionContextDestroyed")
    contexts.delete(`${sessionId}:${params.executionContextId}`);
  else if (method === "Runtime.executionContextsCleared")
    for (const [key, c] of contexts) if (c.session === sessionId) contexts.delete(key);
  if (method === "Runtime.exceptionThrown")
    errors.push(params.exceptionDetails.exception?.description ?? params.exceptionDetails.text);
});

const evaluate = async (expression, session, contextId) => {
  const { result, exceptionDetails } = await send(
    "Runtime.evaluate",
    { expression, awaitPromise: true, returnByValue: true, userGesture: true, ...(contextId && { contextId }) },
    session,
  );
  if (exceptionDetails) throw new Error(exceptionDetails.exception?.description ?? exceptionDetails.text);
  return result.value;
};
/** In the page of the game (its board is there), the last one opened, with a press of the owner's behind it. */
const inWidget = async (tab, expression) => {
  for (const c of [...contexts.values()].reverse()) {
    if (c.tab !== tab) continue;
    if ((await evaluate("!!document.querySelector('.square')", c.session, c.id).catch(() => false)))
      return evaluate(expression, c.session, c.id);
  }
  throw new Error("no board");
};
const open = async (width, dark = false) => {
  const { targetId } = await send("Target.createTarget", { url: "about:blank" });
  const { sessionId: tab } = await send("Target.attachToTarget", { targetId, flatten: true });
  await watch(tab);
  await send("Emulation.setDeviceMetricsOverride", { width, height: 900, deviceScaleFactor: 1, mobile: width < 600 }, tab);
  await scheme(tab, dark);
  await send("Page.navigate", { url: `${app}/#/` }, tab);
  return tab;
};
const scheme = (tab, dark) =>
  send("Emulation.setEmulatedMedia", { features: [{ name: "prefers-color-scheme", value: dark ? "dark" : "light" }] }, tab);
const place = (tab, selector) =>
  until(selector, () =>
    evaluate(
      `(() => { const e = document.querySelector(${JSON.stringify(selector)}); if (!e) return null;
        e.scrollIntoView({ block: "center", behavior: "instant" });
        const b = e.getBoundingClientRect(); return { x: b.x, y: b.y, width: b.width, height: b.height }; })()`,
      tab,
    ),
  );
const press = async (tab, x, y) => {
  for (const type of ["mouseMoved", "mousePressed", "mouseReleased"])
    await send("Input.dispatchMouseEvent", { type, x, y, button: "left", clickCount: 1 }, tab);
};
const key = async (tab, name, code) => {
  for (const type of ["keyDown", "keyUp"])
    await send("Input.dispatchKeyEvent", { type, key: name, code: name === " " ? "Space" : name, ...(name === " " && type === "keyDown" && { text: " " }), windowsVirtualKeyCode: code }, tab);
};
const api = async (method, path, body) => {
  const res = await fetch(`${server}/api/v1${path}`, {
    method,
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) throw new Error(`${method} ${path}: ${res.status} ${await res.text()}`);
  return JSON.parse((await res.text()) || "null");
};
/** The cron's run at a time of the owner's: what it answered and the games kept. */
const cron = async (at) => {
  const deal = join(import.meta.dirname, "deal.py");
  const { stdout } = await promisify(execFile)("server/.venv/bin/python", ["-W", "ignore", deal, "at", at]);
  return JSON.parse(stdout.trim().split("\n").at(-1));
};
const set = (config) => api("POST", "/plugins/daily-game/enable", { config });
const surface = async () => (await api("GET", "/surfaces")).find((s) => s.surface_id === "plugin:daily-game:glance");
const FRAME = ".html-widget-frame[data-shown]";
const SHEET = `.html-widget-sheet ${FRAME}`;
const drawn = "[...document.querySelectorAll('.square')].map((s) => s.getAttribute('aria-label')).join()";
const shows = (tab, what, expression) => until(what, () => inWidget(tab, expression));
/** Where the middle of an element of the widget's page is on screen. */
const spot = async (tab, frame, selector, n = 0) => {
  const at = await inWidget(
    tab,
    `(({ x, y, width, height }) => ({ x: x + width / 2, y: y + height / 2 }))(document.querySelectorAll(${JSON.stringify(selector)})[${n}].getBoundingClientRect())`,
  );
  return { x: frame.x + at.x, y: frame.y + at.y };
};
const drag = async (tab, from, to, button = "left") => {
  await send("Input.dispatchMouseEvent", { type: "mouseMoved", ...from }, tab);
  await send("Input.dispatchMouseEvent", { type: "mousePressed", ...from, button, clickCount: 1 }, tab);
  // Two moves only: a fast stroke jumps squares and must still take them all.
  for (const part of [0.5, 1])
    await send("Input.dispatchMouseEvent", { type: "mouseMoved", x: from.x + (to.x - from.x) * part, y: from.y + (to.y - from.y) * part, button, buttons: button === "right" ? 2 : 1 }, tab);
  await send("Input.dispatchMouseEvent", { type: "mouseReleased", ...to, button, clickCount: 1 }, tab);
};
const says = (tab, n) => inWidget(tab, `document.querySelectorAll('.square')[${n}].getAttribute('aria-label')`);
const pad = (n) => `${n}`.padStart(2, "0");
const now = new Date();
const today = `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`;
const next = new Date(now.getFullYear(), now.getMonth(), now.getDate() + 1);
const tomorrow = `${next.getFullYear()}-${pad(next.getMonth() + 1)}-${pad(next.getDate())}`;

try {
  // -- the nonogram, with a mouse and the keyboard, in the card
  const { a2ui_data: { game: drawing } } = await surface();
  const wide = drawing.rows[0].length;
  const goal = [...drawing.rows.join("")].map((p) => (drawing.fill === "ink" ? p === "k" : p !== "."));
  let tab = await open(1440);
  const phone = await open(390);
  await place(phone, FRAME);
  await send("Page.bringToFront", {}, tab);
  let frame = await place(tab, FRAME);
  await sleep(500);
  frame = await place(tab, FRAME);
  const square = (n) => spot(tab, frame, ".square", n);
  check("nothing says what it is before it is solved", !(await evaluate("document.body.innerHTML", tab)).includes(drawing.name) && !(await inWidget(tab, "document.body.innerHTML")).includes(drawing.name));

  await drag(tab, await square(0), await square(3), "right");
  check("the other button marks empty, across a stroke", (await says(tab, 0)).endsWith("marked empty") && (await says(tab, 3)).endsWith("marked empty"));
  await drag(tab, await square(3), await square(0), "right");
  check("again takes it back", (await says(tab, 0)).endsWith("blank") && (await says(tab, 3)).endsWith("blank"));
  await press(tab, (await square(1)).x, (await square(1)).y);
  await drag(tab, await square(0), await square(wide + 3));
  check("a stroke keeps to its row", (await says(tab, 3)).endsWith("filled") && (await says(tab, wide + 3)).endsWith("blank"));
  const tool = await spot(tab, frame, "#tools button", 1);
  await press(tab, tool.x, tool.y);
  await drag(tab, await square(wide), await square(3));
  check("Mark empty goes over what is filled only when it starts on it", (await says(tab, wide)).endsWith("marked empty"));
  const fill = await spot(tab, frame, "#tools button", 0);
  await press(tab, fill.x, fill.y);

  // back to blank with the keyboard
  await inWidget(tab, "document.querySelectorAll('.square')[0].focus()");
  await key(tab, "Home", 36);
  for (let n = 0; n < wide; n++) {
    if ((await says(tab, n)).endsWith("filled")) await key(tab, " ", 32);
    await key(tab, "ArrowRight", 39);
  }
  await inWidget(tab, `document.querySelectorAll('.square')[${wide}].focus()`);
  for (let n = 0; n < 4; n++) {
    await key(tab, "x", 88);
    await key(tab, "ArrowRight", 39);
  }
  await sleep(100);
  const left = await inWidget(tab, "[...document.querySelectorAll('.square')].map((s) => s.getAttribute('aria-label')).filter((s) => !s.endsWith('blank')).join('; ')");
  check("the arrows move and Space and x mark", left === "", left);
  check("the focus shows", (await inWidget(tab, "getComputedStyle(document.activeElement).outlineStyle")) === "solid");

  let strokes = 0;
  const last = goal.lastIndexOf(true);
  for (let from = 0; from < goal.length; from++) {
    if (!goal[from] || (from % wide && goal[from - 1])) continue;
    let to = from;
    while ((to + 1) % wide && goal[to + 1]) to++;
    if (to === last) {
      check("a clue dims once its line is right", (await inWidget(tab, "document.querySelectorAll('.beside.done').length")) >= drawing.rows.length - 1);
      await until("the phone follows", async () => (await inWidget(phone, drawn)) === (await inWidget(tab, drawn)));
      check("another tab, a phone, follows", true);
    }
    await drag(tab, await square(from), await square(to));
    strokes += 1;
  }
  const solved = "document.querySelector('#board').hidden && !document.querySelector('#picture').hasAttribute('hidden') && document.querySelector('#name').textContent";
  check("solved, it shows its name and the drawing in place of the board", (await shows(tab, "solved", solved)) === drawing.name, `${drawing.name}, ${strokes} strokes`);
  check("and nothing else", (await inWidget(tab, "document.body.innerText.trim()")) === drawing.name);
  check("on the phone too", (await shows(phone, "solved there", solved)) === drawing.name);
  await send("Page.reload", {}, tab);
  await sleep(500);
  await place(tab, FRAME);
  check("it is there after a reload", (await shows(tab, "solved", solved)) === drawing.name);

  // -- the setting: another level, in the phone's sheet with a finger
  await set({ game: "nonogram", level: "medium" });
  check("the cron deals the level chosen", (await cron(`${today}T12:00`)).answer?.level === "medium");
  await shows(phone, "a new board", "!document.querySelector('#board').hidden");
  check("the card on the phone is still, with no controls", await inWidget(phone, "document.querySelector('#board').inert && document.querySelector('#tools').hidden"));
  await send("Page.bringToFront", {}, phone);
  await send("Emulation.setTouchEmulationEnabled", { enabled: true, maxTouchPoints: 1 }, phone);
  const card = await place(phone, ".html-widget-press");
  await press(phone, card.x + card.width / 2, card.y + card.height / 2);
  await place(phone, SHEET);
  await sleep(700);
  frame = await place(phone, SHEET);
  const a = await spot(phone, frame, ".square", 0);
  const columns = (await surface()).a2ui_data.game.rows[0].length;
  const b = await spot(phone, frame, ".square", columns * 4);
  await send("Input.dispatchTouchEvent", { type: "touchStart", touchPoints: [a] }, phone);
  for (let i = 1; i <= 10; i++) {
    await send("Input.dispatchTouchEvent", { type: "touchMove", touchPoints: [{ x: a.x + i / 3, y: a.y + ((b.y - a.y) * i) / 10 }] }, phone);
    await sleep(16);
  }
  await send("Input.dispatchTouchEvent", { type: "touchEnd", touchPoints: [] }, phone);
  await sleep(300);
  const column = await inWidget(phone, `[0, 1, 2, 3, 4].map((y) => document.querySelectorAll('.square')[y * ${columns}].getAttribute('aria-label').split(', ').at(-1)).join()`);
  check("a finger drawn down fills a column in the sheet", column === "filled,filled,filled,filled,filled", column);
  check("and the sheet stays", await evaluate("!!document.querySelector('.html-widget-sheet')", phone));
  const tall = await inWidget(phone, "[...document.querySelectorAll('#tools button')].map((b) => b.getBoundingClientRect().height).join()");
  const size = await inWidget(phone, "document.querySelector('.square').getBoundingClientRect().width");
  check("its two tools are 44 px tall", tall === "44,44", `${tall}; a square of ${columns} across is ${size}`);

  // -- the sudoku
  await set({ game: "sudoku", level: "easy" });
  check("the cron deals the game chosen", (await cron(`${today}T12:05`)).answer?.game === "sudoku");
  check("and then has nothing to do", (await cron(`${today}T12:10`)).answer === null);
  const given = [...(await surface()).a2ui_data.game.given].map(Number);
  const box = (i) => Math.floor(i / 27) * 3 + Math.floor((i % 9) / 3);
  const finish = (grid) => {
    let best = -1, fits = null;
    for (let i = 0; i < 81; i++) {
      if (grid[i]) continue;
      const may = [1, 2, 3, 4, 5, 6, 7, 8, 9].filter((d) => !grid.some((e, j) => e === d && (Math.floor(j / 9) === Math.floor(i / 9) || j % 9 === i % 9 || box(j) === box(i))));
      if (!fits || may.length < fits.length) [best, fits] = [i, may];
    }
    if (!fits) return grid;
    for (const d of fits) {
      const done = finish(grid.with(best, d));
      if (done) return done;
    }
    return null;
  };
  const digits = finish(given);
  const blank = given.flatMap((d, i) => (d ? [] : [i]));
  await send("Page.bringToFront", {}, tab);
  await shows(tab, "the sudoku", "document.querySelectorAll('#keys button').length === 10");
  await place(tab, FRAME);
  await sleep(500);
  frame = await place(tab, FRAME);
  check("its keys wait for a square", await inWidget(tab, "[...document.querySelectorAll('#keys button')].every((k) => k.disabled)"));
  const first = blank[0];
  const twice = given.find((d, j) => d && Math.floor(j / 9) === Math.floor(first / 9));
  const at = await spot(tab, frame, ".square", first);
  await press(tab, at.x, at.y);
  await key(tab, `${twice}`, 48 + twice);
  await sleep(150);
  check("a digit twice in its row says so", (await says(tab, first)).endsWith("there twice"), await says(tab, first));
  await key(tab, "Backspace", 8);
  await sleep(100);
  check("Backspace takes it away", (await says(tab, first)).endsWith("blank"));
  const fixed = given.findIndex(Boolean);
  await inWidget(tab, `document.querySelectorAll('.square')[${fixed}].focus()`);
  await key(tab, "5", 53);
  check("a given digit stays", (await says(tab, fixed)).endsWith(`${given[fixed]}, given`));
  for (const [n, i] of blank.entries()) {
    if (n % 2) {
      await inWidget(tab, `document.querySelectorAll('.square')[${i}].focus()`);
      await key(tab, `${digits[i]}`, 48 + digits[i]);
    } else {
      const s = await spot(tab, frame, ".square", i), k = await spot(tab, frame, "#keys button", digits[i] - 1);
      await press(tab, s.x, s.y);
      await press(tab, k.x, k.y);
    }
  }
  const finished = "document.querySelector('#solved').textContent === 'Solved' && document.querySelector('#keys').hidden";
  check("the sudoku is solved, by keys and by the keyboard", await shows(tab, "solved", finished), `${blank.length} digits`);
  await sleep(300);
  await send("Page.reload", {}, tab);
  await sleep(500);
  await place(tab, FRAME);
  check("it is there after a reload", await shows(tab, "solved", finished));

  // -- back to the first game, then the next day
  await set({ game: "nonogram", level: "easy" });
  await cron(`${today}T12:15`);
  check("a setting changed back finds its game as it was", (await shows(tab, "solved", solved)) === drawing.name);
  const before = await cron(`${today}T23:59`);
  check("a minute before midnight nothing changes", before.answer === null && before.kept.length === 3, `${before.kept.length} games kept`);
  const after = await cron(`${tomorrow}T00:00`);
  const another = (await surface()).a2ui_data.game;
  check("at midnight another drawing is dealt", after.answer?.day === tomorrow && another.name !== drawing.name, `${drawing.name}, then ${another.name}`);
  check("and what was played is deleted", after.kept.length === 0);
  await shows(tab, "the new board", `document.querySelector('#board').getAttribute('aria-label') === 'Nonogram, ${another.rows.length} rows of ${another.rows[0].length}' && !document.querySelector('#board').hidden && !document.querySelector('.filled')`);
  check("the open page shows it, blank", true);
  check("no page errors, in the app or in a frame", errors.length === 0, errors.join("\n"));
} catch (e) {
  check(String(e.stack ?? e), false);
}
ws.close();
stop();
console.log(failed ? `${failed} failed` : "all as it should be");
process.exit(failed ? 1 : 0);
