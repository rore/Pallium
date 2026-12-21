# Compare Linux 3.13 with two pytest workers

<!-- agent-workflow:start -->
**Outcome:** Prepare a one-job hosted diagnostic to compare the failed PR #484 Linux 3.13 run with two pytest workers.
**Target:** Temporary `diagnostic/pr484-linux-workers` ref, using the source from CI run `50097531114`, job `154460216828`.
**Scope:** Replace `.github/workflows/ci.yml` on the temporary ref with a manual diagnostic. Hand publication and dispatch to the manager.
**Constraints:** Use the original checkout and tree. Keep dependency setup, non-slow selection, assertions, native deadlines, and fail-fast. No PR #484 edits, other jobs, production access, or local application tests.
**Completion criteria:** The diagnostic checks out the exact failed source, verifies its commit and tree before installing dependencies, and runs the same Linux 3.13 suite with two workers. The temporary ref cannot trigger other jobs in this workflow or qualify the PR.
**Requirement baseline:** {"source":"December 17 PR #484 Linux diagnostic handoff and exact source pin","outcome":"Prepare a one-job hosted diagnostic to compare the failed PR #484 Linux 3.13 run with two pytest workers.","scope":"Replace `.github/workflows/ci.yml` on the temporary ref with a manual diagnostic. Hand publication and dispatch to the manager.","constraints":"Use the original checkout and tree. Keep dependency setup, non-slow selection, assertions, native deadlines, and fail-fast. No PR #484 edits, other jobs, production access, or local application tests.","completion_criteria":"The diagnostic checks out the exact failed source, verifies its commit and tree before installing dependencies, and runs the same Linux 3.13 suite with two workers. The temporary ref cannot trigger other jobs in this workflow or qualify the PR."}
**Relationships:** {"schema_version":1,"sources":null,"pull_requests":[]}
**Risk:** Elevated
**Complexity:** Simple
**Reason:** The primary CI path is red-zone with an architecture review checkpoint. This replacement is isolated to a manual diagnostic ref; it does not change required CI or any product contract.
**Discovery:** CI has no worker-count input. A rerun keeps four workers, and the existing manual workflow lacks `-x`. The failed job used Ubuntu 26.04, Python 3.13.18, and merge commit `e839f6630cc59cd744bc6680e515d241b851769b`, tree `da3bd456a42e7c9289b3f768139f6eca5d963ec7`. The commit and tree match locally.
**Material assumptions:** The runner image family and Python patch are available on GitHub Actions; the hosted image revision can change. The diagnostic must stop before dependency setup if checkout identity or the tree differs.
**Plan:**
- On the isolated ref, keep the existing CI path but use one dispatch-only job restricted to that ref. Give it a distinct name and read-only contents permission.
- Check out the pinned source without persisting credentials. Verify the full commit and tree before copying the failed job's dependency setup, runtime version check, and test/artifact steps. Use `ubuntu-26.04`, Python `3.13.18`, and append `-n 2` to the pytest invocation with `-x`.
- Leave the ref unpublished for the manager. Report comparison limits and the exact dispatch command.
**Verification plan:**
- Pinned source → compare Git objects locally and check the guard runs before Python setup.
- Single diagnostic and preserved coverage → parse YAML and verify the sole manual trigger, sole job, and exact branch condition. Compare dependency setup and pytest options to the failed job, and confirm the pinned source supplies the unchanged test selection, assertions, and deadlines. Check only the intended two files changed. Do not run the suite locally.
**Plan review:** Agent technical review: December 17 independent GO at `b14f29bb`. Confirmed Elevated scope and preservation of PR fail-fast. Added its requested explicit checks for trigger/job isolation and unchanged test inputs.
**Approvals:** Not required at this risk level.
**State:** Ready for review
<!-- agent-workflow:end -->

## Implementation

On base `b14f29bb`, change only `.github/workflows/ci.yml` and this Work Record. Use the existing default-branch workflow path for dispatch from the temporary ref. Keep the test source pinned independently of the workflow revision.

## Evidence

- Fetched the supplied commit and verified its tree locally. Static checks verified the workflow has one manual trigger and one job, gated to the temporary ref. The checkout and source guard precede installation. The pinned tree supplies the original test inputs. The original dependency and runtime checks match, and the test command has only the `-n 2` override after expanding the failed run's matrix and event values.
- `git diff --check` passed. The selector chose full coverage as expected for a workflow change; the diagnostic provides the scoped hosted comparison, while regular PR qualification stays on its existing lane. No local suite or hosted run was started.
- Import-linter, Redline and the whole-change Agent Workflow check produced no blocking findings. The only advisory is the shadow GitHub architecture-review checkpoint for the CI path; this temporary branch has no PR.

## Result review

Agent technical review: December 17 independent GO. The sole dispatch trigger and branch-gated job isolate the run, the source check precedes dependency setup, and the diagnostic cannot qualify PR #484.

Reviewed revision: base `b14f29bb2b5344acc48e32edecd4e133ef05bfb8`, workflow blob `e0ea9c6e4538c96e85a7005a745062286e11af8e`.

Verification adequacy: Static checks cover dispatch isolation and preservation of the original test inputs. Only the hosted job can provide the two-worker comparison.

## Dispatch handoff

The manager owns publication and dispatch. After publishing the temporary ref, run:

```sh
gh workflow run ci.yml --repo rore/Pallium --ref diagnostic/pr484-linux-workers
```

Run once and retain the job log and JUnit artifact. Compare runner image revision and runtime versions to the failed job; the runner label and Python pin do not freeze the hosted image or dependency resolution. Diagnostic success does not satisfy PR #484's required check.

## Hosted result

[The two-worker job](https://github.com/rore/Pallium/actions/runs/50651164709/job/156292824080) verified the pinned commit and tree before setup. It passed the full non-slow selection: 9,862 passed, 116 skipped, and 2 xfailed in 20m16s. JUnit confirms `test_impossible_turn_budget_keeps_structural_refresh_outside_claim_transaction` passed in 0.441 s.

The [original failed job](https://github.com/rore/Pallium/actions/runs/50097531114/job/154460216828) used the same Ubuntu 26.04 image revision (`20261214.36.1`), Python 3.13.18, SQLite 3.46.1, and SQLAlchemy 2.1.10. Its first prerequisite turn failed at the setup deadline before the assertion under test. The comparison supports investigating suite concurrency; one clean run does not establish the physical cause. Both logs and the diagnostic JUnit were preserved.

The required PR check remains failed. Review a CI-only worker limit for the Linux 3.13 lane as the next qualification option. Keep the existing test selection, fail-fast, and native deadlines. Do not rerun a passing lane for this diagnostic or change a third fixture on this evidence.
