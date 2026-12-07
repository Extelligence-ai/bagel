"""The labelling page's edits and undo (beta), run headless in node.

``bagel_mcp/tactile/label_page/labels.js`` holds every label edit the page's keys make;
the page only maps keys to it. Needs ``node`` (left uncollected without it; see
conftest.py).
"""

import json
import pathlib
import shutil
import subprocess

LABELS_JS = pathlib.Path(__file__).parents[2] / "bagel_mcp" / "tactile" / "label_page" / "labels.js"
PAGE = LABELS_JS.with_name("index.html")

SCENARIOS = r"""
const L = require(process.argv[1]);
const view = (l) => JSON.stringify(L.snapshot(l));
const out = {};

// Codex's case: [20, 30] labelled, then [5, 10] added; U removes [5, 10].
let l = L.fresh();
L.startMark(l, "contact", 20); L.endMark(l, "contact", 30);
L.startMark(l, "contact", 5); L.endMark(l, "contact", 10);
out.before_undo = l.contact.slice();
L.undo(l);
out.after_undo = { contact: l.contact, openC: l.openC };
L.undo(l);
out.after_second_undo = { contact: l.contact, openC: l.openC };

// Every edit key, undone right away, restores exactly the state before it.
const edits = {
  C: (x) => L.startMark(x, "contact", 7),
  R: (x) => L.endMark(x, "contact", 12),
  S: (x) => L.startMark(x, "slip", 8),
  E: (x) => L.endMark(x, "slip", 11),
  N: (x) => L.markNoSlip(x),
  I: (x) => L.markNoContact(x),
};
out.each = {};
for (const [key, op] of Object.entries(edits)) {
  const x = L.fresh();
  L.startMark(x, "contact", 2); L.endMark(x, "contact", 30);
  L.startMark(x, "slip", 15); L.endMark(x, "slip", 18);
  L.startMark(x, "slip", 3);  // an open slip too
  const before = view(x);
  const result = op(x);
  const changed = view(x) !== before;
  L.undo(x);
  out.each[key] = { ok: result.ok, changed, restored: view(x) === before };
}

// A full sequence unwinds step by step to empty.
const seq = L.fresh();
const states = [view(seq)];
for (const op of [edits.C, edits.R, edits.S, edits.E, edits.N, edits.I]) {
  op(seq); states.push(view(seq));
}
out.unwinds = [];
for (let i = states.length - 2; i >= 0; i--) {
  L.undo(seq);
  out.unwinds.push(view(seq) === states[i]);
}
out.empty_undo = L.undo(seq);

// A refused edit (end before start) records nothing to undo.
const bad = L.fresh();
L.startMark(bad, "contact", 20);
const refused = L.endMark(bad, "contact", 10);
L.undo(bad);
out.refused = { ok: refused.ok, openC_after_undo: bad.openC };

// History saved by the old page (kind names) is dropped, not misapplied.
const old = L.fresh();
old.contact = [[1, 2]]; old.history = ["contact"];
out.old_undo = L.undo(old);
out.old_contact = old.contact;
L.startMark(old, "slip", 4); L.undo(old);
out.old_after_edit = {
  slip_open: old.openS, contact: old.contact, history: old.history.length,
};

console.log(JSON.stringify(out));
"""


def _run() -> dict:
    node = shutil.which("node")
    assert node is not None  # conftest leaves this module out without node
    done = subprocess.run(  # noqa: S603 -- fixed script, the repo's own file
        [node, "-e", SCENARIOS, str(LABELS_JS)], capture_output=True, text=True, check=True
    )
    return json.loads(done.stdout)


def test_undo_reverts_the_latest_edit_not_the_latest_segment_in_time() -> None:
    out = _run()
    assert out["before_undo"] == [[5, 10], [20, 30]]
    assert out["after_undo"] == {"contact": [[20, 30]], "openC": 5}  # back to the open start
    assert out["after_second_undo"] == {"contact": [[20, 30]], "openC": None}


def test_every_edit_key_is_undone_exactly() -> None:
    each = _run()["each"]
    assert set(each) == {"C", "R", "S", "E", "N", "I"}
    for key, result in each.items():
        assert result == {"ok": True, "changed": True, "restored": True}, key


def test_undo_unwinds_a_sequence_and_ignores_refused_and_old_history() -> None:
    out = _run()
    assert out["unwinds"] == [True] * 6
    assert out["empty_undo"] == {"ok": False, "message": "nothing to undo"}
    assert out["refused"] == {"ok": False, "openC_after_undo": None}
    assert out["old_undo"]["ok"] is False
    assert out["old_contact"] == [[1, 2]]
    assert out["old_after_edit"] == {"slip_open": None, "contact": [[1, 2]], "history": 0}


def test_the_page_uses_labels_js_for_every_edit_key() -> None:
    page = PAGE.read_text()
    assert '<script src="labels.js"></script>' in page
    for call in ("L.startMark(", "L.endMark(", "L.markNoSlip(", "L.markNoContact(", "L.undo("):
        assert call in page
    assert "history.push" not in page  # no edit bypasses the snapshot history
