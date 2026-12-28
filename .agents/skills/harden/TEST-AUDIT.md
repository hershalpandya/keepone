# Test audit

Asks one question of the suite: *if this code broke, would a test notice?* Inspired by OpenClaw's [`test-audit`](https://github.com/openclaw/openclaw/tree/main/.agents/skills/test-audit) skill (MIT), rewritten for this repo.

## 1. Mutate the safety checks

List every check in scope that stands between a plan and a user's file: re-verification, never-overwrite, containment and symlink refusal, Master and Quarantine protection, journal and undo state, "verified" claims. Copy the repo to your scratch folder. Remove or invert one check at a time and run the relevant tests.

A mutation that **survives** is a coverage gap. Name the check, the mutation, and the test that would kill it.

*Done when* every listed check is marked killed or survived.

## 2. Mark every test

| Mark | Meaning | Evidence needed |
|------|---------|-----------------|
| Keep | proves a behaviour nothing else proves | none |
| Fix | cannot fail, or proves less than its name says | the change it would miss |
| Merge | proves the same as another test, at a worse seam | the test that keeps the proof |
| Delete | duplicate, or tests code that only tests call | the keeper still kills the mutation with this test removed |

Usual suspects: expectations copied from the source, mocks that supply the answer, assertions any value passes, tests of private helpers, production code with no production caller.

*Done when* every test in scope has a mark.

## 3. Question the stand-in

Compare `tests/fake_rclone.py` with rclone's documentation: exit codes, overwriting, listing a missing or empty folder, partial transfers. A test that passes only because the stand-in is kinder than rclone proves nothing. Mark what you could not check against real rclone as unverified.

## 4. Time it

Report the slowest tests and their cause, with a fix that keeps every assertion.
