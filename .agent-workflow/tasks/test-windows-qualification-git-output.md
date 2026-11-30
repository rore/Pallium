# Keep Unicode paths in the Windows qualification test

<!-- agent-workflow:start -->
**Outcome:** The Windows qualification fixture reaches its admission assertions with a Unicode job path.

**Target:** `test_subprocess_qualification_admits_only_control_approved_git_blobs` in `tests/test_ci_workflow.py`.

**Scope:** The fixture's Git subprocess output decoding and this Work Record.

**Constraints:** Keep the Unicode path, checked Git exit status, qualification commands, and every existing admission assertion.

**Completion criteria:** All seven existing fault variants reach and pass their original assertions under Windows CP1252.

**Requirement baseline:**
{"source":"https://github.com/rore/Pallium/actions/runs/46000155081","outcome":"The Windows qualification fixture reaches its admission assertions with a Unicode job path.","scope":"The fixture's Git subprocess output decoding and this Work Record.","constraints":"Keep the Unicode path, checked Git exit status, qualification commands, and every existing admission assertion.","completion_criteria":"All seven existing fault variants reach and pass their original assertions under Windows CP1252."}

**Risk:** Routine
**Complexity:** Simple
**Reason:** One blue-zone test helper; no workflow or application behavior changes.

**Approach:** Decode Git's UTF-8 stdout explicitly in the fixture. The failing hosted traceback contains UTF-8 bytes for the fixture path and shows Python attempting CP1252.

**Verification:** Reproduce the exact success variant with UTF-8 mode disabled, then run all seven variants under the same Windows encoding. Run the whole-change selector and its full non-slow lane once.

**State:** Ready for review
<!-- agent-workflow:end -->

## Evidence

With Python UTF-8 mode disabled, the local Windows process reported
CP1252 and reproduced the hosted `UnicodeDecodeError` in `git init --bare`
before the admission assertions. Explicit UTF-8 decoding then passed
all seven variants in 29.70 seconds. The fixture path and assertions
are unchanged. The whole-change selector required the full non-slow
lane. That run on `68a83fcd` plus this two-file change completed with
9,545 passes, 37 skips and 2 expected failures. It reported six warnings,
including a separate subprocess reader warning in the full suite.
