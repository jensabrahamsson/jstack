// Runs the real embedded cockpit page script against a fake DOM, fake
// clock and fake fetch. Usage: node cockpit_page_harness.js SCRIPT.js
// STATIC(0|1) POLL_SECONDS. Exits non-zero on the first failed assert.
"use strict";
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const [scriptPath, staticFlag, pollArg] = process.argv.slice(2);
const SCRIPT = fs.readFileSync(scriptPath, "utf8");
const POLL = Number(pollArg) * 1000;
const isStatic = staticFlag === "1";

function makeEnv() {
  const env = { now: 1000000, timers: [], seq: 0, reqs: [], hidden: false,
                listeners: {}, els: {}, clicks: [], staleShown: false };
  const el = (id) => env.els[id] || (env.els[id] = {
    id, _html: "", dataset: {}, style: {}, value: "",
    classList: { add() { if (id === "stale") env.staleShown = true; },
                 remove() { if (id === "stale") env.staleShown = false; },
                 toggle() {}, contains() { return false; } },
    addEventListener(t, f) { if (id === "refreshBtn" && t === "click") env.clicks.push(f); },
    set innerHTML(v) { this._html = v; if (id === "app") env.staleShown = false; },
    get innerHTML() { return this._html; },
    querySelector() { return null; }, querySelectorAll() { return []; },
    setAttribute() {}, focus() {}, scrollTo() {},
  });
  const document = {
    get hidden() { return env.hidden; },
    getElementById: el, querySelector() { return null; },
    querySelectorAll() { return []; },
    addEventListener(t, f) { (env.listeners[t] = env.listeners[t] || []).push(f); },
    body: el("body"),
  };
  const setT = (fn, ms, rep) => { const t = { id: ++env.seq, at: env.now + ms, fn, rep: rep ? ms : 0 };
    env.timers.push(t); return t.id; };
  const ctx = {
    document, window: { scrollTo() {}, addEventListener() {} }, location: {},
    console, Math, JSON, Number, String, Array, Object, Promise, Error, isNaN,
    Date: class extends Date { constructor(...a) { a.length ? super(...a) : super(env.now); }
                              static now() { return env.now; } },
    setTimeout: (f, ms) => setT(f, ms, false),
    setInterval: (f, ms) => setT(f, ms, true),
    clearTimeout: (id) => { env.timers = env.timers.filter((t) => t.id !== id); },
    clearInterval: (id) => { env.timers = env.timers.filter((t) => t.id !== id); },
    fetch: (url) => new Promise((resolve, reject) => {
      env.reqs.push({ url, at: env.now, resolve, reject }); }),
  };
  env.ctx = ctx;
  return env;
}
const flush = () => new Promise((r) => setImmediate(r));
async function advance(env, ms) {
  const end = env.now + ms;
  for (;;) {
    await flush();
    const due = env.timers.filter((t) => t.at <= end).sort((a, b) => a.at - b.at || a.id - b.id)[0];
    if (!due) break;
    env.now = due.at;
    if (due.rep) due.at += due.rep; else env.timers = env.timers.filter((t) => t !== due);
    due.fn();
  }
  env.now = end;
  await flush();
}
let BASE = null;  // the page's own embedded snapshot, a valid full shape
const snap = (gen) => Object.assign({}, BASE, { generated_at: "2026-01-01T00:00:0" + gen + "Z" });
const ok = (r, g) => { r.resolve({ ok: true, json: async () => snap(g) }); };
const bad = (r) => { r.resolve({ ok: false, status: 500, json: async () => ({}) }); };
async function boot() {
  const env = makeEnv();
  vm.createContext(env.ctx);
  vm.runInContext(SCRIPT, env.ctx);
  await flush();
  BASE = JSON.parse(vm.runInContext("JSON.stringify(SNAPSHOT)", env.ctx));
  return env;
}
const setHidden = async (env, h) => { env.hidden = h;
  (env.listeners.visibilitychange || []).forEach((f) => f()); await flush(); };
const S = (n) => n * 1000;

(async () => {
  { // A stale project snapshot must never advertise moving live activity.
    const env = await boot();
    const evaluate = source => vm.runInContext(source, env.ctx);
    const fixture = {tasks:[{id:"A", title:"<untrusted>"}],
      runs:[{task:"A", role:"builder", liveness:"live", runtime_seconds:12},
            {task:"A", role:"reviewer", liveness:"unknown"}],
      schedule:{actions:{},start_wave:[],operator:[],deferred:[]}};
    env.ctx.fixture = fixture;
    const cards = evaluate("activeAgents(fixture)");
    assert.strictEqual((cards.match(/class="worker /g)||[]).length,1);
    assert.ok(cards.includes("&lt;untrusted&gt;"));
    assert.ok(!cards.includes("<untrusted>"));
    assert.ok(cards.includes('data-live="'+(!isStatic)+'"'));
    assert.ok(evaluate("runPlan(fixture)").includes("In progress"));
    assert.ok(evaluate('scopeFilter="Attention";runPlan(fixture)').includes("No tasks"));
  }
  if (isStatic) {
    const env = await boot();
    await advance(env, POLL * 5);
    assert.strictEqual(env.reqs.length, 0, "static export must never poll");
    return;
  }
  { // first poll exactly at the interval, then the next one interval later
    const env = await boot();
    await advance(env, POLL - 1);
    assert.strictEqual(env.reqs.length, 0, "no request before the interval");
    await advance(env, 1);
    assert.strictEqual(env.reqs.length, 1, "first poll at " + POLL / 1000 + " s");
    ok(env.reqs[0], 1); await flush();
    await advance(env, POLL - 1);
    assert.strictEqual(env.reqs.length, 1);
    await advance(env, 1);
    assert.strictEqual(env.reqs.length, 2, "second poll one interval after success");
  }
  { // hidden: nothing; return early waits the remainder; return late fetches once
    const env = await boot();
    await advance(env, S(10));
    await setHidden(env, true);
    await advance(env, POLL * 3);
    assert.strictEqual(env.reqs.length, 0, "no requests while hidden");
    await setHidden(env, false);           // elapsed >> interval: one fetch
    assert.strictEqual(env.reqs.length, 1, "return after interval fetches once");
    await setHidden(env, true); await setHidden(env, false);
    await setHidden(env, true); await setHidden(env, false);
    assert.strictEqual(env.reqs.length, 1, "rapid switches: no duplicate");
    ok(env.reqs[0], 2); await flush();
    await setHidden(env, true); await advance(env, S(5)); await setHidden(env, false);
    assert.strictEqual(env.reqs.length, 1, "return before interval does not fetch");
    await advance(env, POLL - S(5) - 1);
    assert.strictEqual(env.reqs.length, 1, "waits the remainder");
    await advance(env, 1 + S(5));
    assert.strictEqual(env.reqs.length, 2, "fetch once the remainder elapses");
  }
  { // manual refresh restarts the countdown after success
    const env = await boot();
    await advance(env, POLL - S(10));
    env.clicks[env.clicks.length - 1]();
    await flush();
    assert.strictEqual(env.reqs.length, 1); assert.ok(/refresh=1/.test(env.reqs[0].url));
    ok(env.reqs[0], 3); await flush();
    await advance(env, POLL - 1);
    assert.strictEqual(env.reqs.length, 1, "countdown restarted by manual refresh");
    await advance(env, 1);
    assert.strictEqual(env.reqs.length, 2);
  }
  { // slow response: no concurrent request; manual click queued, not dropped
    const env = await boot();
    await advance(env, POLL);
    assert.strictEqual(env.reqs.length, 1);
    await advance(env, POLL * 3);
    assert.strictEqual(env.reqs.length, 1, "no second concurrent request");
    env.clicks[env.clicks.length - 1]();
    await flush();
    assert.strictEqual(env.reqs.length, 1, "still one in flight");
    ok(env.reqs[0], 4); await flush();
    assert.strictEqual(env.reqs.length, 2, "queued manual refresh runs after settle");
    assert.ok(/refresh=1/.test(env.reqs[1].url));
    ok(env.reqs[1], 5); await flush();
    await advance(env, POLL);
    assert.strictEqual(env.reqs.length, 3);
  }
  { // failure: stale flag, data kept, next try one interval later, no storm
    const env = await boot();
    await advance(env, POLL);
    bad(env.reqs[0]); await flush();
    assert.strictEqual(env.staleShown, true, "stale flag shown");
    assert.ok(env.els.app.innerHTML.length > 0, "last good data kept");
    await advance(env, POLL - 1);
    assert.strictEqual(env.reqs.length, 1, "no retry storm");
    await advance(env, 1);
    assert.strictEqual(env.reqs.length, 2, "next try one interval later");
    env.reqs[1].reject(new Error("net")); await flush();
    assert.strictEqual(env.staleShown, true);
    // returning to the tab while stale fetches even before the interval
    await setHidden(env, true); await setHidden(env, false);
    assert.strictEqual(env.reqs.length, 3, "stale snapshot fetches on return");
  }
})().then(() => console.log("ok"), (e) => { console.error(e.stack || e); process.exit(1); });
