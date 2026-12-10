# Earlier Touch and Go test-split runs

Script output from earlier runs of `benchmarks/tactile_reduction.py --split test`,
kept so every number in the README's run table can be checked. The current
results are `../tactile_reduction.json`. Each file records the commit it was produced
at (`environment.bagel_commit`), the git tree hashes and the sha256 of every input.

- `run1_test_64d54a8.json`: the first time-local baseline. It had a bug: a partly pressed gel could
  become the reference. It was produced with uncommitted documentation edits in the tree.
- `run2_test_f391c39.json`: that bug fixed with a whole-frame touch guard, which also
  blocked re-referencing after drift and regressed on the long walking trials.
- `run3_test_a1d87f1.json`: the touch guard judged inside the last contact's region.
  **Test-informed:** this design was chosen after seeing run 2 on the test split.
- `run4_test_0450826.json`: run 3's guard plus a review fix (undoing a re-reference whose
  lift matches the replaced reference). **Test-informed**, like run 3.

- `run5_test_638e050.json`: 2.5.18's first calibration window rule (the stillest window
  unless it reads as contact against the earliest still window). **Test-informed**,
  like runs 3 and 4.

Run 6 (2.5.18, `aa75792`, the current `../tactile_reduction.json`) replaces run 5's
camera window rule with the earliest window within 50 % of the least variance, chosen
on the dev split. It is also test-informed: runs 3 onward follow the design choice
made after seeing run 2 on the test split. A first attempt at run 6, from the same
commit, aborted when the disk filled; its partial output was not kept as a result.
