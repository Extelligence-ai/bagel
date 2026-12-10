"use strict";
const el = id => document.getElementById(id);
const PAIRING_ID = /^pair_[a-f0-9]{32}$/;
let handoff = null;
// Binds every resume to this attempt; the server refuses a saved attempt for another ID.
let pairingId = null;
try {
  const hash = new URLSearchParams(location.hash.slice(1));
  const code = hash.get("code");
  const resumeId = hash.get("pairing_id");
  if (code) {
    if (!/^pair_[a-f0-9]{32}\.[a-f0-9]{64}$/.test(code)) throw new Error();
    handoff = {code};
    pairingId = code.split(".")[0];
  } else if (resumeId) {
    if (!PAIRING_ID.test(resumeId)) throw new Error();
    pairingId = resumeId;
  }
} catch { el("error").textContent = "This setup link is invalid. Create a new connection from your robot’s fleet page."; }
// Drop the secret token from the address bar and history, but keep the
// (non-secret) pairing ID so a reload still resumes only this attempt.
history.replaceState(null, "", location.pathname + (pairingId ? "#" + new URLSearchParams({pairing_id: pairingId}) : ""));
if (handoff) {
  el("intro").textContent = "Only continue if you opened this link yourself from your robot’s page in your own fleet workspace.";
  el("review").hidden = false;
  el("pairing").textContent = "Pairing: " + pairingId;
  el("connect").hidden = false;
}
const messages = {
  ready: "Nothing has been sent yet. Check the details above, then connect.",
  connecting: "Contacting your fleet service…",
  retrying: "Connection interrupted. Bagel is retrying automatically…",
  awaiting_confirmation: "Waiting for your approval on the fleet page.",
  connected: "Connected. Your certificate is installed.",
  enrolled: "This controller is already connected. Return to your fleet page to view its status.",
  paused: "Connection paused.",
  error: "Connection could not finish. Check the fleet page for an expired or cancelled request, or restore connectivity."
};
function show(s) {
  if (s.fleet_service) el("destination").textContent = "Fleet service: " + s.fleet_service;
  const other = !!(s.pairing_id && s.pairing_id !== pairingId);
  el("notice").textContent = other
    ? "Bagel is working on a different pairing (" + s.pairing_id + "). The status below is for that attempt, not this link."
    : "";
  const labels = [["Workspace", s.workspace_name || s.tenant], ["Robot", s.asset_name || s.asset_id]]
    .filter(([, value]) => value).map(([name, value]) => name + ": " + value);
  el("workspace").textContent = other ? "" : labels.join(" · ");
  el("status").textContent = messages[s.status] || "Checking connection…";
  el("identity").hidden = other || !s.public_key_sha256 || ["connected", "enrolled"].includes(s.status);
  el("fingerprint").textContent = other ? "" : (s.public_key_sha256 || "");
  el("controller").textContent = !other && s.controller_id ? "Controller: " + s.controller_id : "";
  const stalled = ["paused", "error"].includes(s.status);
  // A stalled attempt is retried in place, always bound to this page's pairing ID.
  // A new #code for another attempt keeps Connect instead.
  const same = s.pairing_id === pairingId;
  el("resume").hidden = !(stalled && pairingId && (same || !handoff));
  el("restart").hidden = !(stalled && !pairingId);
  // Derived from each status, so Connect comes back once another attempt that
  // hid it stalls (this link's code is already gone from the address bar).
  const idle = ["ready", "paused", "error"].includes(s.status);
  el("connect").hidden = el("review").hidden = !(handoff && idle) || (stalled && same);
  // Device-code pairing (when enabled): show the code only while it is
  // usable (the server hides it once expired or while another method pairs).
  const d = s.device;
  // A stale status means the worker has likely stopped: offer no code then.
  const code = d && d.state === "pending" && !d.stale && d.user_code ? d.user_code : "";
  el("device").hidden = !code;
  el("device-code").textContent = code;
  el("device-link").textContent = code && d.verification_uri ? "Fleet page: " + d.verification_uri : "";
  el("device-fingerprint").textContent = code ? (d.fingerprint_display || "") : "";
  if (s.status === "connected") {
    handoff = null;
    el("intro").textContent = s.streams_reloaded ? "Existing data streams have been reloaded. Check your fleet page for live data." : "Your identity is ready. Data streaming still needs attention in the controller configuration.";
  }
}
async function start(data) {
  el("error").textContent = "";
  el("connect").disabled = el("resume").disabled = true;
  try {
    const r = await fetch("/fleet/connect/start", {method: "POST", headers: {"Content-Type": "application/json", "X-Bagel-CSRF": document.querySelector('meta[name="bagel-csrf"]').content}, body: JSON.stringify(data)});
    if (r.status === 403) throw new Error("Bagel restarted since this page loaded. Reload the page and try again.");
    let s = null;
    try { s = await r.json(); } catch { /* non-JSON error body */ }
    if (!r.ok || !s) throw new Error((s && s.error) || "Connection could not start.");
    show(s);
  } catch(e) { el("error").textContent = e.message; }
  finally { el("connect").disabled = el("resume").disabled = false; }
}
// Nothing is sent to the fleet service until this explicit click.
el("connect").onclick = () => handoff && start(handoff);
el("resume").onclick = () => pairingId && start({resume: true, pairing_id: pairingId});
async function poll() {
  try { const r = await fetch("/fleet/connect/status"); if (!r.ok) throw new Error(); show(await r.json()); }
  catch { el("status").textContent = "Cannot reach Bagel. Check that the controller is running; this page will retry."; }
  setTimeout(poll, 2500);
}
poll();
