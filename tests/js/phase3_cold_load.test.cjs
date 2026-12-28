const {test} = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');

const workerSource = fs.readFileSync('cf_worker_merged.js', 'utf8').replace('export default {', 'globalThis.worker = {');

function createWorkerContext(fetchImpl) {
  const context = vm.createContext({
    console: {error() {}, warn() {}, log() {}},
    fetch: fetchImpl,
    Request, Response, Headers, Blob, URL, URLSearchParams, AbortController,
    TransformStream, DecompressionStream, TextEncoder, TextDecoder,
    Uint8Array, Uint32Array, DataView, atob, setTimeout, clearTimeout,
  });
  vm.runInContext(workerSource, context);
  return context.worker;
}

test('Worker scheduled keep-warm pings valid https /healthz URLs via waitUntil', async () => {
  const calls = [];
  let waited = null;
  const worker = createWorkerContext(async (url, opts) => {
    calls.push({url, opts});
    return new Response('ok', {status: 200});
  });

  await worker.scheduled(
    {cron: '*/12 * * * *'},
    {KEEPWARM_URL: 'https://lmsplus.xyz/healthz'},
    {waitUntil: p => { waited = p; }}
  );
  assert.ok(waited, 'scheduled() must register ping with ctx.waitUntil');
  await waited;
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, 'https://lmsplus.xyz/healthz');
  assert.equal(calls[0].opts.method, 'GET');
  assert.equal(calls[0].opts.redirect, 'manual');

  // Also allow https://lmsplus.xyz/ping and https://university-portal*.run.app/ping
  calls.length = 0;
  await worker.scheduled(
    {cron: '*/12 * * * *'},
    {KEEPWARM_URL: 'https://university-portal-xyz.a.run.app/ping'},
    {}
  );
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, 'https://university-portal-xyz.a.run.app/ping');
});

test('Worker scheduled keep-warm ignores missing, non-HTTPS, wrong-path, or off-allowlist URLs', async () => {
  const calls = [];
  const worker = createWorkerContext(async url => {
    calls.push(url);
    return new Response('ok', {status: 200});
  });

  for (const env of [
    {},
    {KEEPWARM_URL: ''},
    {KEEPWARM_URL: 'http://lmsplus.xyz/healthz'},
    {KEEPWARM_URL: 'https://lmsplus.xyz/dashboard'},
    {KEEPWARM_URL: 'https://evil.example/healthz'},
    {KEEPWARM_URL: 'https://other-service-xyz.a.run.app/healthz'},
    {KEEPWARM_URL: 'https://lmsplus.xyz:8443/healthz'},
    {KEEPWARM_URL: 'https://lmsplus.xyz/healthz?foo=bar'},
    {KEEPWARM_URL: 'https://lmsplus.xyz/healthz#frag'},
    {KEEPWARM_URL: 'https://user:pass@lmsplus.xyz/healthz'},
  ]) {
    await worker.scheduled({cron: '*/12 * * * *'}, env, {});
  }
  assert.equal(calls.length, 0);
});

test('lms_quizzes.js consumes early head promise, revalidates from_persistent, and sends course_name', async () => {
  const source = fs.readFileSync('app/static/js/lms_quizzes.js', 'utf8');
  class El {
    constructor(tag = 'div') {
      this.tagName = tag; this.children = []; this.style = {}; this.events = {};
      this.classList = {toggle() {}, add() {}, remove() {}};
      this.value = ''; this.disabled = false; this.textContent = '';
    }
    get options() { return this.children; }
    get selectedIndex() { return this.children.findIndex(c => c.value === this.value); }
    addEventListener(type, fn) { this.events[type] = fn; }
    appendChild(child) { this.children.push(child); return child; }
    replaceChildren(...children) { this.children = [...children]; }
    setAttribute() {}
    querySelector() { return new El(); }
  }
  const nodes = new Map();
  const node = id => { if (!nodes.has(id)) nodes.set(id, new El()); return nodes.get(id); };
  const store = new Map();
  let onReady;
  const fetches = [];
  let earlyUsed = false;

  const earlyPromise = Promise.resolve({
    success: true,
    semesters: [{code: 'S-FRESH', name: 'Spring 2026'}],
    courses: [{code: 'C-FRESH', name: 'Operating Systems'}],
  }).then(v => { earlyUsed = true; return v; });

  const context = vm.createContext({
    URL, DOMException, AbortController, console,
    localStorage: {getItem: k => store.get(k) ?? null, setItem: (k, v) => store.set(k, v)},
    document: {
      addEventListener: (_, fn) => { onReady = fn; },
      getElementById: node,
      createElement: tag => new El(tag),
      createTextNode: text => ({textContent: text}),
    },
    window: {
      location: {origin: 'https://lmsplus.test'},
      TomSelect: null,
      ACTIVE_ACCOUNT_ID: 'acc-p3',
      INITIAL_QUIZ_OPTIONS: {
        semesters: [{code: 'S-OLD', name: 'Spring 2026'}],
        courses: [{code: 'C-OLD', name: 'Operating Systems'}],
        from_persistent: true,
      },
      __EARLY_QUIZ_OPTIONS__: earlyPromise,
      addEventListener() {},
    },
    setTimeout: () => 1,
    clearTimeout: () => {},
    fetch: async url => {
      fetches.push(url.toString());
      return {ok: true, json: async () => ({success: true, quizzes: []})};
    },
  });

  vm.runInContext(source, context);
  onReady();
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));

  assert.equal(earlyUsed, true, 'Early <head> options promise must be consumed');
  assert.equal(fetches.length, 0, 'Should not duplicate /options fetch when early promise succeeded');
  assert.equal(node('semesterSelect').value, 'S-FRESH');
  assert.match(store.get('unitrack_lms_opts_v1:acc-p3:quizzes'), /C-FRESH/);

  // Selecting a course sends course_name for rotated-token fallback
  node('courseSelect').value = 'C-FRESH';
  node('courseSelect').events.change();
  await new Promise(r => setImmediate(r));
  assert.equal(fetches.length, 1);
  assert.match(fetches[0], /course_name=Operating\+Systems/);
});

test('lms_lecture_notes_new.js includes course_name forwarding and download proxy prewarm', () => {
  const source = fs.readFileSync('app/static/js/lms_lecture_notes_new.js', 'utf8');
  assert.match(source, /function getSelectedCourseName/);
  assert.match(source, /searchParams\.append\('course_name', courseName\)/);
  assert.match(source, /ensureLectureDownloadProxy\(\)\.catch\(\(\) => \{\}\)/);
});
