// Appended to the existing caller fixture in a disposable checkout.
function resourceBindings(count, label) {
  return Array.from({ length: count }, (_, index) => ({
    ...relaySession,
    session_ref: `ses_resource_${label}_${index}`,
    endpoint_id: `relay-session-${(index + 1).toString(16).padStart(32, "0")}`,
  }));
}

test("PR495 resource: synchronized due repairs", async (t) => {
  const sessions = resourceBindings(101, "repair");
  const [healthy, stalled] = sessions;
  const byID = new Map(sessions.map((row) => [row.session_ref, row]));
  const held = barrier(), attempts = new Map();
  const clock = enrollmentClock(t);
  let startupTimer, waitTimer, due = false, active = 0, peak = 0;
  const f = await callerFixture({
    list: [sessions],
    waitStatus: () => { waitTimer = [...clock.timers.keys()].at(-1); },
    get: async ({ sessionID: id }) => {
      if (due && id === stalled.session_ref) await held.wait();
      return { id, location: { directory: location } };
    },
    fetch: async (route, body) => {
      if (route === "/relay/sessions") {
        [startupTimer] = clock.timers.keys();
        assert.ok(startupTimer, "startup tokenless timer is active before discovery returns");
      }
      const session = byID.get(body.session_ref);
      if (body.operation === "poll") return jsonResponse({ session, wake: null });
      if (body.operation !== "enroll") return;
      const attempt = (attempts.get(session.session_ref) ?? 0) + 1;
      attempts.set(session.session_ref, attempt);
      if (session !== healthy && attempt === 1)
        return outageResponse({ detail: { code: "relay_busy", retryable: true } }, 503);
      if (due) {
        peak = Math.max(peak, ++active);
        try { await delay(50); } finally { active--; }
      }
      return jsonResponse({ session, wake: null, wait_token: "resource-wait" });
    },
  });
  try {
    await until(() => attempts.size === sessions.length && f.waits.length > 0, "all initial enrollments attempted");
    await outageFlush();
    const timers = [...clock.timers].filter(([timer, { due }]) =>
      timer !== startupTimer && timer !== waitTimer && due === 30000);
    assert.equal(timers.length, 1, "one due repair timer");
    const started = Date.now();
    due = true;
    await clock.fire(timers[0][0]);
    await held.entered;
    f.hint([healthy.endpoint_id]);
    await until(() => f.calls.some(({ body }) => body.operation === "poll" && body.session_ref === healthy.session_ref),
      "healthy address polls while the repair lookup is held");
    await until(() => sessions.slice(2).every(({ session_ref }) => attempts.get(session_ref) === 2) && active === 0,
      "all 99 ready due repairs complete without the held lookup");
    assert.equal(attempts.get(stalled.session_ref), 1);
    held.release();
    await until(() => attempts.get(stalled.session_ref) === 2 && active === 0, "the released binding repairs exactly once");
    assert.equal(attempts.get(healthy.session_ref), 1);
    assert.equal(f.native.prompt.length, 0);
    console.log("repair_metrics", JSON.stringify({ scheduled: 100, repaired: 100, peakEnrollRequests: peak,
      elapsedMs: Date.now() - started, healthyPoll: true, nativePrompts: 0 }));
  } finally {
    held.release();
    await f.close();
  }
});

for (const [index, size] of [1, 1, 0, 100, 1000].entries()) {
  test(`PR495 resource: quiet ${size} run ${index + 1}`, async () => {
    const sessions = resourceBindings(size, `quiet${index}`);
    const byID = new Map(sessions.map((row) => [row.session_ref, row]));
    const f = await callerFixture({
      fetch: (route, body) => {
        if (route === "/relay/sessions") return jsonResponse(sessions);
        if (body.operation === "enroll")
          return jsonResponse({ session: byID.get(body.session_ref), wake: null, wait_token: "resource-wait" });
      },
    });
    const iterate = Map.prototype[Symbol.iterator];
    try {
      if (size)
        await until(() => f.calls.filter(({ body }) => body.operation === "enroll").length === size && f.waits.length === 1,
          "the quiet cohort is enrolled");
      await outageFlush();
      let visits = 0;
      Map.prototype[Symbol.iterator] = function* () {
        for (const pair of iterate.call(this)) {
          if (byID.has(pair[0]) && pair[1]?.abort) visits++;
          yield pair;
        }
      };
      const calls = f.calls.length, trace = f.trace.length, waits = f.waits.length;
      const cpu = process.cpuUsage(), memory = process.memoryUsage(), start = performance.now();
      for (let i = 0; i < 240; i++) await f.timer();
      const operations = f.calls.slice(calls).map(({ path, body }) => body.operation ?? path);
      const metrics = {
        size, ticks: 240, visits, operations: [...new Set(operations)], requests: operations.length,
        waits: f.waits.length - waits, nativeReads: f.trace.slice(trace).filter((item) => item === "get" || item === "raw").length,
        cpu: process.cpuUsage(cpu), rssDelta: process.memoryUsage().rss - memory.rss, wallMs: performance.now() - start,
      };
      console.log("quiet_metrics", JSON.stringify(metrics));
      if (size && process.env.RESOURCE_ARM === "candidate") {
        assert.equal(metrics.visits, 0);
        assert.equal(metrics.nativeReads, 0);
        assert.equal(metrics.requests, 0);
        assert.equal(metrics.waits, 0);
      }
    } finally {
      Map.prototype[Symbol.iterator] = iterate;
      await f.close();
    }
  });
}
