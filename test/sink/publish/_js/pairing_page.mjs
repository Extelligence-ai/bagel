// Run pairing_ui.js against a minimal DOM stub. Usage:
//   node pairing_page.mjs <script> <hash> <status-json> <actions-json>
// status-json: one status, or a list served one per poll (the last repeats).
// actions: "connect" | "resume" | "tick". Prints a JSON report on stdout.
import fs from "node:fs";
import vm from "node:vm";

const [script, hash, statusJson, actionsJson] = process.argv.slice(2);
const elements = {};
const el = id => (elements[id] ??= {id, hidden: ["connect", "resume", "restart", "review", "identity", "device"].includes(id), textContent: "", disabled: false, onclick: null});
const requests = [];
let replaced = null;
let pending = null; // the next scheduled status poll
const statuses = [].concat(JSON.parse(statusJson));
let status = statuses[0];
const context = {
  document: {getElementById: el, querySelector: () => ({content: "csrf"})},
  location: {hash, pathname: "/fleet/connect"},
  history: {replaceState: (_s, _t, url) => { replaced = url; }},
  URLSearchParams,
  setTimeout: callback => { pending = callback; return 0; },
  fetch: async (url, options = {}) => {
    requests.push({url, method: options.method || "GET", body: options.body ? JSON.parse(options.body) : null});
    if (url.endsWith("/status")) status = statuses.length > 1 ? statuses.shift() : statuses[0];
    const body = url.endsWith("/status") ? status : {...status, status: "connecting"};
    return {ok: true, status: 200, json: async () => body};
  },
  console,
};
vm.runInNewContext(fs.readFileSync(script, "utf8"), context);
const flush = () => new Promise(resolve => setImmediate(resolve));
await flush();
for (const action of JSON.parse(actionsJson)) {
  if (action === "tick") { if (pending) pending(); }
  else if (el(action).onclick) el(action).onclick();
  await flush();
}
const view = Object.fromEntries(Object.entries(elements).map(([id, e]) => [id, {hidden: e.hidden, text: e.textContent}]));
console.log(JSON.stringify({replaced, requests, view}));
