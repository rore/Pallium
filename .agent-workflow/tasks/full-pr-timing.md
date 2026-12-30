# Measure full PR feedback on both Linux versions

Source: [Optimize the developer test loop](../../roadmap/features/optimize-developer-test-loop.md), hosted feedback follow-up. The roadmap owner maintains the active follow-up separately. The original item in this checkout still describes the completed development loop.

<!-- agent-workflow:start -->
**Outcome:** Cut median first-attempt time to a green full PR CI result by at least 50% on matched source.
**Target:** Pallium CI.
**Scope:** Implement and screen the reviewed three-group full PR Linux matrix, its coverage proof and workflow tests.
**Constraints:** Preserve every non-slow test, protected contract, platform, trusted selector, fail-closed result and first-attempt reliability. One control-first pair under the stop rules below. No retries, further pairs or adoption.
**Completion criteria:** Reviewers can verify the partition, completion checks, negative tests, compatibility decisions, cost ceiling and stop conditions before considering a pilot. Adoption requires measured whole-gate savings with equivalent outcomes.
**Requirement baseline:**
{"source":"item:v1:optimize-developer-test-loop","outcome":"Cut median first-attempt time to a green full PR CI result by at least 50% on matched source.","scope":"Design a three-group full PR Linux matrix, its coverage proof, workflow tests and a bounded hosted comparison.","constraints":"Preserve every non-slow test, protected contract, platform, trusted selector, fail-closed result and first-attempt reliability. No hosted runs or implementation under design authority.","completion_criteria":"Reviewers can verify the partition, completion checks, negative tests, compatibility decisions, cost ceiling and stop conditions before considering a pilot. Adoption requires measured whole-gate savings with equivalent outcomes."}
**Behavior changes:**
[
  {
    "target":"task-context.scope","classification":"requirement-change",
    "before":"Design a three-group full PR Linux matrix, its coverage proof, workflow tests and a bounded hosted comparison.",
    "after":"Implement and screen the reviewed three-group full PR Linux matrix, its coverage proof and workflow tests.",
    "reason":"The owner approved implementation and one hosted comparison of the reviewed design.",
    "impact":"The pilot changes Linux job and artifact names in the candidate and requires a full rerun for recovery.",
    "alternatives":"Keep the design unevaluated and the default matrix unchanged.",
    "authority":{"scope":"task","name":"task-owner"},
    "approval":{"by":"user","reference":"Owner response to the implementation and one-pair request for plan 70f64f3a","verbatim":"[Private approval text retained in the local evidence record]"}
  },
  {
    "target":"task-context.constraints","classification":"requirement-change",
    "before":"Preserve every non-slow test, protected contract, platform, trusted selector, fail-closed result and first-attempt reliability. No hosted runs or implementation under design authority.",
    "after":"Preserve every non-slow test, protected contract, platform, trusted selector, fail-closed result and first-attempt reliability. One control-first pair under the stop rules below. No retries, further pairs or adoption.",
    "reason":"The owner authorized a single screening pair with a stop budget.",
    "impact":"Up to 94 raw runner-minutes are planned, with possible cleanup and mandatory-job overruns.",
    "alternatives":"Limit investigation to historical estimates.",
    "authority":{"scope":"task","name":"task-owner"},
    "approval":{"by":"user","reference":"Owner response to the 94 runner-minute budget, possible overruns and zero retries for plan 70f64f3a","verbatim":"[Private approval text retained in the local evidence record]"}
  }
]
**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:optimize-developer-test-loop"}],"pull_requests":[]}
**Risk:** High
**Complexity:** Moderate
**Reason:** Redline flags the primary workflow for architecture review. A partial green result would violate the CI coverage contract. Several jobs and the pytest controller must agree.
**Discovery:** Both Linux versions can finish last. The prior 3.12-only pilot and same-runner split leave that risk. In eight complete Linux JUnit reports the groups below never exceed 35.89% individually. JUnit does not establish pytest node identity. Existing workflow tests check the Linux command and aggregate job outcomes. The gate does not count matrix cells.
**Material assumptions:** Seven test runners can start together. Extra queue or proof cost can erase savings. Stop if results miss the target. No required main contexts or applicable rules were returned and no external name dependency was found in repository scripts. Confirm external consumers and permission to change PR check labels and rerun behavior before implementation.
**Plan:**
1. Invoke the `/agent-workflow` skill to create the Work Record and classify risk, before any code edit.
2. Review the single design below. Hold implementation for technical and human review. If separately approved, cover the gate and collection contract in `tests/test_ci_workflow.py`, implement the opt-in collector and verifier in `scripts/ci_shards.py`, and wire only full PR Linux checks and their evidence validation in `.github/workflows/ci.yml`.
3. Verify locally with synthetic inputs, then qualify off-machine under a separate budget decision. Preserve the existing unsplit workflow on any failed qualification. No changes to test assertions, protected tests, dependency policy or product code.
**Verification plan:**
- Coverage and outcomes → compare exact default node IDs, per-cell selections and completed reports using the same real pytest/xdist entry point on synthetic trees and the matched hosted pair. Require protected tests in `test` on both versions.
- Gate and compatibility → exercise the real workflow commands and `result` script under every lane and event, including the failures below. Check display names and artifact paths.
- Cost and reliability → record both first attempts and compare whole-gate time and raw runner minutes under the specified limits. Use `scripts/test-plan.py --base origin/main`, Redline, workflow checks and required off-machine full CI before delivery.
**Plan review:** Agent technical review: independent review of `a8bbf6a47ea824d7b6616e510a24f33ce61ca013` on `e3e127a9` passed. Architecture review conditionally accepted the bounded pilot design. Adoption remains on hold. See Plan review below.
**Approvals:** Approved by user 2026-12-30T11:45:16Z: "[Private approval text retained in the local evidence record]"
**State:** Ready for review
<!-- agent-workflow:end -->

## Approved pilot

The owner approved implementation and one hosted comparison of the reviewed design at `70f64f3a`, including renamed checks and artifacts, full reruns on failure, the 94 raw runner-minute stop budget, possible overruns and zero retries. The timestamp records approval capture.

Keep `jobs.test` with `fail-fast: false`, both Python versions, the same runner, extras, MCP check, four workers, test flags and JUnit upload. For full PRs only, cross each version with `c-g`, `h-o`, `rest`. Label each check and report with its real version and group. Keep existing job names and commands on other events. Keep `select`, Windows, focused, benchmark and scheduled behavior unchanged. `result` remains `CI result` with `always()` and all existing predicates.

### What a green result proves

1. Load the collector explicitly with pytest `-p` only on the candidate Linux commands. Each xdist worker lets pytest finish normal selection, including `not slow`. An outer `pytest_collection_modifyitems` wrapper records the ordered list of `(nodeid, relative file path)` before partitioning. Use actual root-relative item paths. Only direct children of `tests/` matching `test_[c-g]*.py` or `test_[h-o]*.py` go to the named groups. Everything else, including nested files and protected contracts, goes to `rest`. Keep original order. Do not split parametrized IDs or use substring exclusions.
2. Return each worker's full list via `workeroutput`. Compare all four lists at the controller. Compare each actual xdist collection from `pytest_xdist_node_collection_finished` to the expected ordered selection. Require four distinct clean worker finishes. Reject restarts, collection errors, missing lists, empty selections and duplicate IDs. Record the controller's `pytest_runtest_logreport` phases and `logfinish` per exact node. Require one setup, one call if setup passed, one successful teardown and one finish in order. Allow a reported setup skip without a call. Distinguish explicit skip, xfail and xpass. Reject failures and extra, absent or out-of-order phases. Keep failure diagnostics on nonzero exit. A successful command and nonempty JUnit alone cannot satisfy the gate.
3. Give each cell one uniquely named artifact with its JUnit and a versioned JSON manifest of full collection, actual selection and per-ID completion outcomes. Include tested merge SHA, run ID, attempt, real Python version and group. Require successful pytest exit and complete files before accepting a cell. Retain unconditional diagnostic upload. Use the current attempt in artifact names. A failed-jobs-only rerun with missing siblings stays red; require a full rerun under separate authorization.
4. The PR gate requires `needs.test.result == success` and separately downloads the current run's Linux artifacts for this attempt into distinct directories. The verifier uses a fixed expected set of six version/group pairs independent of matrix expansion. Reject missing, unexpected, duplicate, malformed, empty, truncated, mismatched or stale evidence. Require nonempty XML for every cell. Treat downloaded data as data only. Require a successful verification step explicitly before exiting green, even after a download failure or skip.
5. For each Python version let `U` be the identical ordered full collection in all three manifests. Reject repeated IDs. Independently derive expected groups from `U` and require each ordered selection to equal its expected group. Require the multiset sum of selections to equal `U`, with each multiplicity one. For each group require completed IDs to equal selected IDs with multiplicity one. Thus no omission can be offset by duplication. Require nonempty protected membership and a passing call and teardown for every protected ID in `rest`. Compare `U` and each per-ID outcome, including skips and expected failures, with that version's unsplit control before accepting the pilot. Do not compare different Python versions to each other.

### Tests before spending runner time

Extend the existing Linux command and aggregate gate tests around lines 78 and 856. Use a disposable pytest tree with ordinary, nested, protected, new, Unicode, bracketed parameter, slow, skip and xfail cases. Run the control and all groups with actual xdist. Exercise empty groups, import errors, worker loss, divergent collections, missing teardown, duplicate completion, missing protected cases and silent early success. Delete one ordinary ID from every candidate list and report, keeping all internal sums consistent. The independent control comparison must still fail. Also reject ambiguous XML mappings, incomplete inventory output and mismatched skips. Mutate one field or file at a time to exercise every rejection above, including a matrix success with an omitted cell, previous-attempt evidence and failure, cancellation or skip at each required step. Verify successful non-PR and narrow routes still use the original commands and gate. Do not allow pilot settings to reach nested pytest invocations.

### Independent control and compatibility

Use two revisions on the same draft PR against a fixed base. Keep application code, test files, dependencies and helper source identical. Review the workflow-only delta: control retains the original Linux matrix, command, JUnit and gate; candidate enables grouping and proof. Both arms have the pilot timeouts and evidence steps below. Ensure workflow tests exercise the intended mode on each revision without inferring compliance solely from the workflow under test.

For each control Linux version run exactly the existing `python -m pytest tests/ -x -q --durations=20 --junitxml=...` with no added plugin or environment flag. Only **after** it finishes, run plain `python -m pytest tests/ -x -q --collect-only --color=no` in the same environment. No shard code or fixture changes. Save the complete ordered inventory from pytest's one-ID-per-line output. Check exit, summary count and unique IDs. Reject ambiguous output. Require a one-to-one mapping to the actual run's JUnit cases using the installed pytest JUnit address convention, including bracketed parameters. Reject collisions, missing or extra rows, errors and unexpected passes (check the original pytest summary for XPASS). Match skips and `pytest.xfail` by exact ID. This checks real execution against independent discovery without treating XML names as IDs. Compare the candidate's `U` to this ordered inventory. A difference from worker-specific collection stops qualification.

Apply the same plain inventory and XML check separately to both Windows smoke invocations in each arm. Preserve their exact targets and worker flags; add only separate JUnit destinations for reporting. Run both discovery commands after the timed tests. Include Windows results in pair acceptance. Store environment evidence after testing. Reject if tested SHA bindings, reviewed tree delta, image versions, Python patches, resolved packages, cache keys or restore status differ from the intended match. Remove pilot-only reporting and budget limits before considering adoption.

The main branch and applicable rules API returned no required checks. A repository search at `e3e127a9` found only the workflow and its tests consuming the Linux names and XML paths. The owner accepted labeled partial checks, distinct artifacts and full-rerun-only recovery. Stop on an incompatible external dependency.

### One-pair budget and decision

Request **94 raw runner-minutes for the pair: 47 per arm**, zero retries. Per arm allocate 45 to CI: select 1, Windows smoke 7, result 1, Linux 36 (control 2 × 18, candidate 6 × 6). Use those pilot-only job timeouts. Reserve another 2 per arm for mandatory Redline and Agent Workflow combined. They have no short job timeouts. No label changes or unrelated workflow triggers are budgeted. Do not modify governance or cancel required checks to meet a budget.

This is a stop budget, not a hard billing limit. Require explicit owner acceptance of cleanup, cancellation latency and uncapped mandatory-job overrun before launch. If a hard ceiling is required, do not launch. Sum non-skipped job seconds per workflow from Actions. Require both workflows to finish green and within their individual allowances before the next arm. Stop for timeout, overrun or an unexpected trigger. No extra dispatch, reattempt or follow-up pair is included.

For every pair, report both actual gate times from workflow creation through `CI result` completion. Include queue, collection, setup, tests, upload, download, verification and gate scheduling. Report stage times, raw summed non-skipped job seconds divided by 60, and billing separately. Queue adds wall time only.

Use the same conservative control time for screening and every adoption decision: `control_cutoff_seconds = max(control_linux_pytest_step_end) − control_workflow_created`. Use Actions timestamps and leave the control's selector, Linux setup and test steps unchanged. This excludes the control's later inventory, uploads, Windows tail and gate. Charge the candidate its entire gate time, including proof costs. Missing timestamps or pre-test instrumentation invalidate the pair.

The single screening pair runs control first, then candidate. Stop after a red, over-budget or incompatible control. For every qualification pair, repeat the independent unsplit inventory and per-ID outcome comparison above for each Linux version and both Windows smoke invocations. Stop on missing evidence, coverage or outcome differences, reliability regression or budget breach. Screening requires `2 × candidate_gate_seconds ≤ control_cutoff_seconds`. Passing allows only a request for further qualification.

Before any further runs, obtain separate approval and record the exact pair count, alternating arm order and which pairs enter the decision. Retain every first-attempt outcome, including failed, cancelled and incomplete runs. Report retries separately. A later green cannot replace a failure. Adoption remains on hold unless the predeclared series has complete evidence, no loss in first-attempt reliability and `2 × median(candidate_gate_seconds) ≤ median(control_cutoff_seconds)`. Report median paired savings against the same cutoffs separately.

## Plan review

Independent technical review of `0c93e560` required an independent baseline, compatibility decision and explicit governance and timing allowances. The revision separates plain control discovery from execution, tests shared omissions, includes mandatory jobs and uses an earlier control cutoff. Owner decisions remain open. No approval inferred.

The independent reviewer accepted the revised design at `a8bbf6a4`. The review confirmed the control can expose shared omissions, the timing cutoff excludes extra control reporting and the 94-minute stop budget includes governance. It left check and artifact compatibility, full reruns, overrun exposure, human approval and architecture review with the owner.

Architecture verdict on `55628928`, lines 33–67: **conditional GO for the bounded pilot design; HOLD adoption**. The decision rules above apply the conservative cutoff and independent coverage comparison to every pair and require a predeclared series with all first attempts retained.

## Implementation and evidence

On `5fde36ff` the revised control workflow is `00c337c9` and the candidate is `144d7f07`. Their only difference is `select.outputs.pilot` changing from `control` to `candidate`. Both use `scripts/ci_shards.py` `43f8d83c` and `tests/test_ci_workflow.py` `94be52b7`. A full PR runs either two unsplit jobs or six groups. Only the latter loads the pytest plugin. The candidate result job checks the current attempt for all six Linux groups and both Windows selections. Non-PR matrix expansion still yields two versions without groups.

The initial isolated workflow file passed 120 cases (116 existing and four pilot cases in separate runs). On the revised snapshots, 17 affected control checks and 12 candidate checks passed with `EXPECTED_PILOT` supplied independently. Parsed commands match the original Linux invocation and add only JUnit destinations to Windows. PowerShell propagated native failures. Synthetic tests used four actual xdist workers for the unsplit run and each group. They exercised skips, xfail, Unicode, nested and protected paths, real collection failure and worker loss, stale Windows evidence with six fresh groups, contradictory summaries and a consistent omission rejected by the independent comparison. Hosted runner compatibility and elapsed time remain unmeasured.

The pilot requires exact pip cache hits. Compare the actual restored keys in setup logs as well as the recorded image, architecture, Python patch, dependency hash and package versions. Verify both merge parents and the workflow-only tree difference externally.

For each arm, supply `GITHUB_SHA`, `GITHUB_RUN_ID` and `GITHUB_RUN_ATTEMPT` as strings from Actions in `BEFORE.json` or `AFTER.json`. Extract Linux controls under their version names, candidate groups under `linux/` by artifact name and each smoke artifact under `windows/`. Preserve raw job logs separately. Beside each control XML and both arms' Windows XMLs, save the corresponding timed step's final pytest summary line verbatim as `<xml-stem>.summary`, without the Actions timestamp. Stop on missing or ambiguous summaries.

Before starting the candidate, require `python scripts/ci_shards.py control CONTROL BEFORE.json` to pass alongside the control CI, compatibility and cost checks. After the candidate, use `python scripts/ci_shards.py compare CONTROL CANDIDATE BEFORE.json AFTER.json`. A passing comparison does not establish the timing or budget targets.

## Result review

Independent technical review of `9ad09790` and `da02087e` requested changes. The earlier pair is retired.

Agent technical review: PASS on independent re-review of the four findings in the revised pilot. The timed control is unchanged, the candidate gate requires current Windows evidence, offline checks reject contradictory summaries, and both explicit modes and native failure paths were exercised.

Reviewed revision: `5fde36ff` with Work Record `8b37c23d`, control `00c337c9`, candidate `144d7f07`, helper `43f8d83c` and tests `94be52b7`. The final base `be58968f` adds only the dashboard follow-up from #535. No pilot file, collected Python test, dependency, selector or workflow changed between bases.

Verification adequacy: The reviewer accepted the 17 control and 12 candidate checks for all four corrections. The evidence supports local behavior; hosted matching, timing and cost are still unmeasured.

Human result approval: The owner approved the exact reviewed control `ca143395` and candidate `5f147e15` for the budgeted comparison. Before publication, the release owner verified both reviewed trees on `be58968f` and confirmed that only the pilot mode differs. This public record redacts private approval text; the workflow, helper, and tests retain their reviewed hashes. The PR architecture checkpoint is advisory in shadow mode and remains visible on the draft. This experiment will not merge or apply a label that triggers another workflow run.

## Expected triggers and evidence

On `be58968f` the four changed paths select full CI. A branch push alone has no matching push workflow. Opening the draft and synchronizing the candidate each trigger `CI` and `agent-workflow`. The dashboard load paths do not match. The two manual workflows and the label-only qualification stay idle. Avoid labeling or reopening during measurement: either can start additional governance jobs. Stop on an unexpected trigger.

For each arm keep first-attempt run metadata, full paginated job and step timestamps, logs and artifacts from both workflows. Save the PR base/head and tested merge SHA, the selector summary, runner image and setup cache messages, installed packages, pytest exit and summary, all XML and manifests, upload and download status, verification and gate outcomes. Validate the control evidence above before any candidate push. Record the conservative cutoff, full gate times, total non-skipped job seconds and budget checks separately.

## Recovery

`chore/full-pr-timing` is based on `be58968f`. Redline: RED, architecture checkpoint in shadow mode, no boundary violations. Keep the base fixed for both arms. The release owner controls the draft and budget. Stop if the control fails; otherwise run the candidate once. The PR is for measurement only and must not merge.
