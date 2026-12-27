/* Drive web/inject.js and web/worker-hook.js under Node with stubbed browser globals.
 *
 * The point of the page check is the precision guard: a JSAPI response carries decode_key
 * as a bare 64-bit number, and anything that reaches it through JSON.parse gets a float.
 * The worker check runs the hook in front of a stand-in for WeChat's decrypt worker.
 * Run it with `node tools/check-inject.mjs`; tests/test_inject_js.py does the same when
 * node is on PATH.
 */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import vm from "node:vm";

const root = join(dirname(fileURLToPath(import.meta.url)), "..");
const CAPTURE_PATH = "/__wx-dlh/capture";
const ORIGIN = "https://channels.weixin.qq.com";

const posts = [];

globalThis.window = globalThis;
globalThis.location = { href: `${ORIGIN}/web/pages/feed`, origin: ORIGIN };
// node >= 21 ships a read-only navigator, so it has to be redefined rather than assigned
Object.defineProperty(globalThis, "navigator", {
  configurable: true,
  value: {
    userAgent: "Mozilla/5.0 MicroMessenger/7.0.20.1781 UnifiedPCLinuxWechat",
    sendBeacon: () => true,
  },
});
globalThis.document = { readyState: "complete", referrer: "", addEventListener() {} };
globalThis.fetch = (url, init) => {
  posts.push({ url, body: JSON.parse(init.body) });
  return Promise.resolve({ ok: true });
};
globalThis.Blob = class Blob {};

const source = readFileSync(join(root, "web", "inject.js"), "utf8")
  .replaceAll("__WX_DLH_CAPTURE_PATH__", CAPTURE_PATH)
  .replaceAll("__WX_DLH_VERSION__", "test")
  .replaceAll('"__WX_DLH_INCLUDE_SNIPPET__"', "true");
assert.ok(!source.includes("__WX_DLH_"), "template placeholders left in the script");
vm.runInThisContext(source, { filename: "web/inject.js" });

// 1. the script announces itself, and says whether a bridge was there yet
const probe = posts.at(-1);
assert.equal(probe.url, ORIGIN + CAPTURE_PATH);
assert.equal(probe.body.kind, "probe");
assert.equal(probe.body.has_bridge, false);
assert.equal(probe.body.page_url, `${ORIGIN}/web/pages/feed`);
console.log("ok  probe reported, capture url", probe.url);

// 2. a bridge installed after us is still hooked, because we own the property
const KEY = "13835058055282163712";
const respJson =
  '{"object":{"object_desc":{"media":[{"url":"https://finder.video.qq.com/251/x",' +
  `"url_token":"&token=1","decode_key":${KEY},"file_size":4194304,` +
  '"description":"a clip","nickname":"someone"}]}}}';

assert.notEqual(
  String(JSON.parse(respJson).object.object_desc.media[0].decode_key),
  KEY,
  "this response was supposed to be one JSON.parse mangles",
);
console.log(
  "ok  JSON.parse would have turned the key into",
  String(JSON.parse(respJson).object.object_desc.media[0].decode_key),
);

let calledBack = 0;
window.WeixinJSBridge = {
  invoke(api, params, callback) {
    callback({ err_msg: "finderH5ExtTransfer:ok", jsapi_resp: { resp_json: respJson } });
  },
};
assert.equal(window.__wx_dlh.hooked, true, "bridge assignment was not hooked");
assert.equal(posts.at(-1).body.kind, "hook");

window.WeixinJSBridge.invoke("getVideoInfo", {}, () => {
  calledBack++;
});
assert.equal(calledBack, 1, "the page's own callback must still run");

const capture = posts.at(-1).body;
assert.equal(capture.kind, "capture");
assert.equal(capture.err_msg, "finderH5ExtTransfer:ok");
assert.equal(capture.api, "getVideoInfo");
assert.equal(capture.media.length, 1);
assert.equal(capture.media[0].decode_key, KEY, "decode_key lost its low digits");
assert.equal(capture.media[0].decode_key_json_type, "number");
assert.equal(capture.media[0].url, "https://finder.video.qq.com/251/x");
assert.equal(capture.media[0].url_token, "&token=1");
assert.equal(capture.media[0].file_size, 4194304);
console.log("ok  captured decode_key verbatim:", capture.media[0].decode_key);

// 3. several media entries keep their own keys, in order
const two = `{"media":[{"url":"a","decode_key":"${KEY}"},{"url":"b","decode_key":1}]}`;
window.WeixinJSBridge = {
  invoke: (api, params, callback) => callback({ err_msg: "ok", jsapi_resp: { resp_json: two } }),
};
window.WeixinJSBridge.invoke("getVideoInfo", {}, () => {});
const pair = posts.at(-1).body.media;
assert.deepEqual(
  pair.map((m) => [m.url, m.decode_key, m.decode_key_json_type]),
  [
    ["a", KEY, "string"],
    ["b", "1", "number"],
  ],
);
console.log("ok  media entries keep their own keys and quoting");

// 4. an invoke without media reports its shape only - no values leave the page
window.WeixinJSBridge = {
  invoke: (api, params, callback) =>
    callback({ err_msg: "getUserInfo:ok", nickname: "someone", openid: "o_123" }),
};
window.WeixinJSBridge.invoke("getUserInfo", {}, () => {});
const diagnostic = posts.at(-1).body;
assert.equal(diagnostic.kind, "invoke");
assert.equal(diagnostic.err_msg, "getUserInfo:ok");
assert.deepEqual(diagnostic.res_keys, ["err_msg", "nickname", "openid"]);
assert.ok(!JSON.stringify(diagnostic).includes("o_123"), "a value leaked out of the page");
console.log("ok  non-media invoke reported keys only:", diagnostic.res_keys.join(", "));

// 5. handing us the same bridge again does nothing
const before = posts.length;
window.WeixinJSBridge = window.WeixinJSBridge;
assert.equal(posts.length, before, "re-hooked an already hooked bridge");
console.log("ok  hooking is idempotent");

// 6. the worker hook reads CUT messages and leaves the worker it fronts alone
const workerHook = readFileSync(join(root, "web", "worker-hook.js"), "utf8")
  .replaceAll("__WX_DLH_CAPTURE_PATH__", CAPTURE_PATH)
  .replaceAll("__WX_DLH_VERSION__", "test");
assert.ok(!workerHook.includes("__WX_DLH_"), "template placeholders left in the worker hook");
assert.match(workerHook, /^[\x00-\x7f]*$/, "the worker hook has to stay ASCII");
// like the real one: assigns onmessage itself, and starts with no newline or semicolon
const standIn = "(function(){self.onmessage=function(e){received.push(e.data)}})()";

function startWorker(overrides = {}) {
  const listeners = [];
  const sent = [];
  const scope = {
    received: [],
    location: { protocol: "blob:" },
    navigator: { userAgent: "worker UA" },
    addEventListener: (type, listener) => type === "message" && listeners.push(listener),
    fetch: (url, init) => {
      sent.push({ url, init, body: JSON.parse(init.body) });
      return Promise.reject(new Error("offline"));
    },
    ...overrides,
  };
  scope.self = scope;
  vm.runInNewContext(workerHook + standIn, scope, { filename: "web/worker-hook.js" });
  const post = (data) => {
    for (const listener of [...listeners, scope.onmessage]) listener({ data });
  };
  return { scope, sent, post, captures: () => sent.filter((p) => p.body.kind === "capture") };
}

const CLIP = "https://finder.video.qq.com/251/20302/stodownload?encfilekey=synthetic&hy=SH";
const cut = {
  cmd: "CUT",
  url: `${CLIP}&token=one&web=1&taskid=pc-1`,
  seed: KEY,
  contentLen: 4194304,
};
const worker = startWorker();
assert.equal(worker.sent.length, 1);
assert.equal(worker.sent[0].body.kind, "probe");
assert.equal(worker.sent[0].body.worker, true);
assert.equal(worker.sent[0].body.page_url, "worker:blob:");

worker.post(cut);
const [cutPost] = worker.captures();
assert.equal(cutPost.url, `https://res.wx.qq.com${CAPTURE_PATH}`);
assert.equal(cutPost.init.headers["Content-Type"], "text/plain;charset=UTF-8");
assert.equal(cutPost.init.credentials, "omit");
assert.equal(cutPost.body.page_url, "worker:blob:");
assert.equal(cutPost.body.user_agent, "worker UA");
assert.equal(cutPost.body.wx_dlh_version, "test");
assert.equal(cutPost.body.api, "decrypt-worker:CUT");
assert.deepEqual(cutPost.body.media, [
  {
    url: CLIP,
    url_token: "&token=one&web=1&taskid=pc-1",
    decode_key: KEY,
    decode_key_json_type: "string",
    file_size: 4194304,
    description: "",
    nickname: "",
  },
]);

worker.post({ ...cut, url: `${CLIP}&token=two&taskid=pc-2` });
assert.equal(worker.captures().length, 1, "a seek reported the same clip again");
assert.equal(worker.sent.length, 2, "a seek counted as a skip");

const ignored = [
  new ArrayBuffer(8),
  null,
  { cmd: "PAUSE" },
  { cmd: "DECRYPT_BUFFER", buf: new ArrayBuffer(8), seed: KEY, start: 0 },
  { ...cut, url: "https://finder.video.qq.com/a", seed: "undefined" },
  { ...cut, url: "https://finder.video.qq.com/b", seed: Number(KEY) },
  { ...cut, url: "https://finder.video.qq.com/c", disableDecrypt: true },
  { ...cut, url: undefined },
];
ignored.forEach(worker.post);
assert.equal(worker.captures().length, 1, "reported a message with no usable address or key");

worker.post({ cmd: "CUT", url: "https://finder.video.qq.com/d?m=1", seed: "7" });
assert.deepEqual(
  worker.captures().map((p) => [p.body.media[0].url_token, p.body.media[0].file_size]).at(-1),
  ["", null],
);
assert.equal(worker.scope.received.length, 3 + ignored.length, "the worker lost a message");
console.log("ok  worker hook reported each clip once, the worker received every message");

// 7. Each new worker reports the first skip, without the CUT or the usual client fields.
const badSeed = { ...cut, seed: "undefined", extra: "private-message" };
const disabled = { ...badSeed, disableDecrypt: 1 };
for (const [message, reason] of [
  [{ cmd: "CUT", url: cut.url }, "invalid_seed"],
  [{ ...cut, seed: Number(KEY) }, "invalid_seed"],
  [{ ...cut, seed: "" }, "invalid_seed"],
  [badSeed, "invalid_seed"],
  [{ ...cut, seed: KEY + "0" }, "invalid_seed"],
  [{ ...cut, disableDecrypt: true }, "unencrypted"],
  [disabled, "unencrypted"],
  [{ cmd: "CUT", disableDecrypt: true }, "unencrypted"],
]) {
  const fresh = startWorker();
  fresh.post(message);
  assert.equal(fresh.sent.length, 2);
  const { url, init, body } = fresh.sent[1];
  assert.equal(url, `https://res.wx.qq.com${CAPTURE_PATH}`);
  assert.equal(init.method, "POST");
  assert.equal(init.headers["Content-Type"], "text/plain;charset=UTF-8");
  assert.equal(init.credentials, "omit");
  assert.deepEqual(body, { kind: "worker_skip", reason, count: 1 });
  fresh.post(cut);
  assert.equal(fresh.captures().length, 1, "a skipped CUT reserved the address");
  assert.deepEqual(fresh.scope.received, [message, cut]);
}

const interleaved = startWorker();
interleaved.post({ ...disabled, cmd: "PAUSE" });
interleaved.post({ cmd: "CUT" });
interleaved.post({ cmd: "CUT", url: 42 });
assert.equal(interleaved.sent.length, 1, "reported a non-CUT or a message with no address");

for (let i = 1; i <= 9; i++) {
  interleaved.post(badSeed);
  if (i <= 3) interleaved.post(disabled);
}
assert.deepEqual(interleaved.sent.slice(1).map((p) => p.body), [
  { kind: "worker_skip", reason: "invalid_seed", count: 1 },
  { kind: "worker_skip", reason: "unencrypted", count: 1 },
  { kind: "worker_skip", reason: "invalid_seed", count: 2 },
  { kind: "worker_skip", reason: "unencrypted", count: 2 },
  { kind: "worker_skip", reason: "invalid_seed", count: 4 },
  { kind: "worker_skip", reason: "invalid_seed", count: 8 },
]);
assert.equal(interleaved.scope.received.length, 15);
console.log("ok  worker skips report only per-reason snapshots at powers of two");

// 8. Failed diagnostics must neither retry nor interrupt the worker's own listener.
const failing = startWorker();
const attempts = [];
failing.scope.fetch = (url, init) => {
  attempts.push(JSON.parse(init.body).count);
  if (attempts.length === 1) throw new Error("offline");
  return Promise.reject(new Error("offline"));
};
for (let i = 0; i < 3; i++) failing.post(badSeed);
await new Promise(setImmediate);
assert.deepEqual(attempts, [1, 2]);
assert.deepEqual(failing.scope.received, [badSeed, badSeed, badSeed]);

for (const broken of [{ fetch: undefined }, { addEventListener: undefined }]) {
  const { scope, post } = startWorker(broken);
  post(cut);
  assert.equal(scope.received.length, 1, "a failing hook stopped the worker");
}
console.log("ok  a failing worker hook leaves playback alone");

console.log(`\nall checks passed (${posts.length} posts, ${window.__wx_dlh.invokes} invokes seen)`);
