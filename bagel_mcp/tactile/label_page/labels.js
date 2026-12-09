// Bagel tactile labelling (BETA): the label edits behind the page's keys, without DOM.
//
// One clip's labels: {contact: [[a, b]], slip: [[a, b]], openC, openS, noContact,
// noSlip, history}. Every edit snapshots the labels it is about to change onto
// `history`, and undo restores the latest snapshot, so U always reverts the last edit
// exactly, whatever it was (segments are kept sorted by time, so "pop the last
// segment" would not be the last edit). Loaded by index.html; tested headless with
// node (test/tactile/test_label_page.py).
(function (root) {
  "use strict";
  const FIELDS = ["contact", "slip", "openC", "openS", "noContact", "noSlip"];
  const HISTORY_LIMIT = 500;

  function fresh() {
    return { contact: [], slip: [], openC: null, openS: null, noContact: false, noSlip: false, history: [] };
  }

  function snapshot(l) {
    const s = {};
    for (const k of FIELDS) s[k] = JSON.parse(JSON.stringify(l[k]));
    return s;
  }

  // Run `change` on `l`; keep the pre-edit snapshot only if the edit happened.
  function edit(l, change) {
    const before = snapshot(l);
    const result = change();
    if (result.ok) {
      // History saved by an older page held kind names, not snapshots: drop it.
      if (!Array.isArray(l.history) || l.history.some((h) => typeof h !== "object" || h === null)) {
        l.history = [];
      }
      l.history.push(before);
      if (l.history.length > HISTORY_LIMIT) l.history.shift();
    }
    return result;
  }

  const sortSegs = (s) => s.sort((a, b) => a[0] - b[0] || a[1] - b[1]);
  const openOf = (kind) => (kind === "contact" ? "openC" : "openS");

  function startMark(l, kind, fi) {
    return edit(l, () => {
      if (kind === "contact") l.noContact = false;
      else { l.noSlip = false; l.noContact = false; }
      l[openOf(kind)] = fi;
      return { ok: true, message: `${kind} starts at ${fi}` };
    });
  }

  function endMark(l, kind, fi) {
    const open = openOf(kind);
    const fromStart = l[open] === null;
    const start = fromStart ? 0 : l[open];
    if (fi < start) return { ok: false, message: "the end must be at or after the start" };
    return edit(l, () => {
      l[kind].push([start, fi]);
      sortSegs(l[kind]);
      l[open] = null;
      if (kind === "contact") l.noContact = false;
      else l.noSlip = false;
      return { ok: true, message: `${kind} ${start}–${fi}` + (fromStart ? " (from the clip start)" : "") };
    });
  }

  function markNoSlip(l) {
    return edit(l, () => {
      l.noSlip = true; l.slip = []; l.openS = null;
      return { ok: true, message: "no slip in this clip" };
    });
  }

  function markNoContact(l) {
    return edit(l, () => {
      l.noContact = true; l.contact = []; l.slip = []; l.openC = null; l.openS = null;
      return { ok: true, message: "no contact in this clip" };
    });
  }

  function undo(l) {
    const history = Array.isArray(l.history) ? l.history : [];
    const last = history.pop();
    if (!last || typeof last !== "object") return { ok: false, message: "nothing to undo" };
    for (const k of FIELDS) l[k] = last[k];
    return { ok: true, message: "undone" };
  }

  const api = { fresh, startMark, endMark, markNoSlip, markNoContact, undo, snapshot };
  root.TactileLabels = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : globalThis);
