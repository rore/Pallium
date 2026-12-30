# Shortlist workspaces in the History picker

<!-- agent-workflow:start -->
**Outcome:** History opens with a short list of recent and active workspaces. Older workspaces remain discoverable by name or on demand.

**Target:** The Session History workspace picker.

**Scope:** Dashboard workspace metadata, picker presentation, dashboard deferral handling, guide, and HTTP and browser coverage.

**Constraints:** Keep the existing complete workspace directory and exact History scope. Use read-only metadata and no additional background requests, retrieval signals, or persistent state.

**Completion criteria:** Default choices are bounded and combine prompt recency and active days. Typing searches the full directory; a separate control reveals it. Existing API callers and workspace selection still work. A deferred search gets one retry in the same visible view and scope. The owner list loads on demand. An incomplete health refresh keeps previous stats and shows their freshness.

**Requirement baseline:**
{"source":"work-record-initial","outcome":"History opens with a short list of recent and active workspaces. Older workspaces remain discoverable by name or on demand.","scope":"Dashboard workspace metadata, picker presentation, guide, and HTTP and browser coverage.","constraints":"Keep the existing complete workspace directory and exact History scope. Use read-only metadata and no additional background requests, retrieval signals, or persistent state.","completion_criteria":"Default choices are bounded and combine prompt recency and active days. Typing searches the full directory; a separate control reveals it. Existing API callers and workspace selection still work."}

**Behavior changes:**
[
  {
    "target":"task-context.scope","classification":"requirement-change",
    "before":"Dashboard workspace metadata, picker presentation, guide, and HTTP and browser coverage.",
    "after":"Dashboard workspace metadata, picker presentation, dashboard deferral handling, guide, and HTTP and browser coverage.",
    "reason":"The owner reported frequent History deferrals and stats disappearing during Operations checks.",
    "impact":"The same release includes foreground search recovery and keeps Operations stats visible during deferrals.",
    "alternatives":"Release the picker alone and address search separately.",
    "authority":{"scope":"task","name":"task-owner"},
    "approval":{"by":"user","reference":"Owner request to fix frequent History search deferrals","verbatim":"[Private report retained in the local session]"}
  },
  {
    "target":"task-context.completion_criteria","classification":"requirement-change",
    "before":"Default choices are bounded and combine prompt recency and active days. Typing searches the full directory; a separate control reveals it. Existing API callers and workspace selection still work.",
    "after":"Default choices are bounded and combine prompt recency and active days. Typing searches the full directory; a separate control reveals it. Existing API callers and workspace selection still work. A deferred search gets one retry in the same visible view and scope. The owner list loads on demand. An incomplete health refresh keeps previous stats and shows their freshness.",
    "reason":"A transient deferral should not force a second search click or remove known stats.",
    "impact":"One bounded retry for an explicit search, less contention from optional filters, and old stats are marked when a check fails.",
    "alternatives":"Keep manual-only recovery.",
    "authority":{"scope":"task","name":"task-owner"},
    "approval":{"by":"user","reference":"Owner request to fix frequent History search deferrals","verbatim":"[Private report retained in the local session]"}
  }
]

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:add-dashboard-operations-and-relay-workspace"}],"pull_requests":["https://github.com/rore/Pallium/pull/538"]}

**Risk:** Routine

**Complexity:** Simple

**Reason:** Blue dashboard paths; optional read-only metadata over the existing directory. No change to History retrieval or scope.

**Approach:** Include up to eight suggestions from the last 14 days, four by most recent prompt and the rest by active days, breaking ties by recency. Supplement the existing response only when requested; search the full directory already loaded. Use the shared bounded deferral retry for History results and load optional owner choices on demand. Keep Operations snapshots separate from their latest read outcome and show freshness in the existing status lines.

**Verification:** Test ranking and compatibility through HTTP. The isolated browser journey covers picker behavior, on-demand owner loading, transient and persistent deferrals, stale retries, retained health values, and recovery without additional polling.

**State:** Ready for review
<!-- agent-workflow:end -->

An aggregate-only, read-only check showed a small active set and high overlap between the recency and repeat-activity rankings. A shortlist fits this distribution. No workspace names or prompt contents were collected for the evidence record.

All 78 isolated dashboard HTTP tests passed, including ranking, ties, repeated prompts on one day, legacy records, hidden activity, empty responses, invalid parameters, and the unchanged directory response. Chromium passed the default shortlist, full-directory toggle, selection of an older workspace, and existing History and Memory Browser flows. The three dashboard JavaScript harnesses, local workflow check, and diff check passed.

The browser journey also passed with a one-off History deferral that recovered, a repeated deferral that stopped, and a filter edit that canceled the retry. Operations kept previous values across service, queue, and Relay failures, marked stale evidence, replaced each section on success, and preserved existing polling and pause behavior. The HTTP implementation is unchanged from the earlier dashboard suite.

Review noted that SQLite's stored `occurred_at` can lose a submitted UTC offset. This can affect the shortlist order and cutoff for affected rows. Name search and the full directory still include those workspaces. Fixing persistence and interpreting existing rows needs a separate ingestion change.
