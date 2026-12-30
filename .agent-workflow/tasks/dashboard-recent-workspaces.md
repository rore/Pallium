# Shortlist workspaces in the History picker

<!-- agent-workflow:start -->
**Outcome:** History opens with a short list of recent and active workspaces. Older workspaces remain discoverable by name or on demand.

**Target:** The Session History workspace picker.

**Scope:** Dashboard workspace metadata, picker presentation, guide, and HTTP and browser coverage.

**Constraints:** Keep the existing complete workspace directory and exact History scope. Use read-only metadata and no additional background requests, retrieval signals, or persistent state.

**Completion criteria:** Default choices are bounded and combine prompt recency and active days. Typing searches the full directory; a separate control reveals it. Existing API callers and workspace selection still work.

**Requirement baseline:**
{"source":"work-record-initial","outcome":"History opens with a short list of recent and active workspaces. Older workspaces remain discoverable by name or on demand.","scope":"Dashboard workspace metadata, picker presentation, guide, and HTTP and browser coverage.","constraints":"Keep the existing complete workspace directory and exact History scope. Use read-only metadata and no additional background requests, retrieval signals, or persistent state.","completion_criteria":"Default choices are bounded and combine prompt recency and active days. Typing searches the full directory; a separate control reveals it. Existing API callers and workspace selection still work."}

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:add-dashboard-operations-and-relay-workspace"}],"pull_requests":[]}

**Risk:** Routine

**Complexity:** Simple

**Reason:** Blue dashboard paths; optional read-only metadata over the existing directory. No change to History retrieval or scope.

**Approach:** Include up to eight suggestions from the last 14 days, four by most recent prompt and the rest by active days, breaking ties by recency. Supplement the existing response only when requested; search the full directory already loaded.

**Verification:** Test ranking and compatibility through HTTP and the default, lookup, and expansion behavior through the isolated browser journey.

**State:** Ready for review
<!-- agent-workflow:end -->

An aggregate-only, read-only check showed a small active set and high overlap between the recency and repeat-activity rankings. A shortlist fits this distribution. No workspace names or prompt contents were collected for the evidence record.

All 78 isolated dashboard HTTP tests passed, including ranking, ties, repeated prompts on one day, legacy records, hidden activity, empty responses, invalid parameters, and the unchanged directory response. Chromium passed the default shortlist, full-directory toggle, selection of an older workspace, and existing History and Memory Browser flows. The three dashboard JavaScript harnesses, local workflow check, and diff check passed.
