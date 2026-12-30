// Run with Node and Playwright available to require(). All requests stay in this browser context.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { join } from 'node:path';

const { chromium } = createRequire(import.meta.url)('playwright');
const html = readFileSync(new URL('../app/dashboard.html', import.meta.url), 'utf8');
const now = '2026-06-20T12:00:00Z';
const workspace = 'git:example.org/studio/atlas';
const sessions = ['Planner', 'Reviewer', 'Builder', '東京', 'Records'].map((alias, i) => ({
  id: 'relay-session-' + String(i).repeat(32), alias, session_ref: 'session-' + i,
  runtime: ['opencode', 'codex', 'claude-code'][i % 3], lifecycle: 'recent',
  destination_health: 'active', container_ref: workspace, last_seen_at: now,
}));
const messages = [
  ['pending', 'Can you review the latest changes to the export?'],
  ['delivered', 'The export is ready. I checked the column order and date formats.'],
  ['claimed', 'Collecting the remaining examples for the report.'],
  ['expired', 'Check the nightly results before publishing.'],
  ['suppressed', 'A later update superseded this request.'],
  ['delivered', 'Updated the sample data and verified the build.'],
  ['delivered', '<img src=x onerror=alert(1)> ' + 'long'.repeat(200)],
].map(([state, payload], i) => ({
  id: `m${i}`, created_at: `2026-06-20T11:${59-i}:00Z`, payload, in_reply_to: i === 0 ? 'm1' : null,
  sender_endpoint_id: sessions[i % 4].id, recipient_selector: '@' + sessions[(i+1)%4].alias,
  deliveries: [{ recipient_endpoint_id: sessions[(i+1)%4].id, state, attempts: i === 0 ? 0 : 1 }],
}));
const summary = {
  status: 'active', sessions: { opencode: { recent: 2 }, codex: { recent: 2 }, 'claude-code': { recent: 1 } },
  messages: { total: 1280, last_24h: 68 }, deliveries: { pending_now: 2, oldest_pending_age_seconds: 95,
    last_24h: 66, delivered_total: 1278, expired_total: 0, expired_last_24h: 0 },
  latency_seconds: { sample_size: 66, total_p50: 0.42, total_p95: 3.7 },
  relay_wake: { assessment: 'codex_scheduling_only', state: 'usable', reason: 'recovery_running',
    eligible_pending_count: 0, unresolved_uncertain_count: 0 },
};
const responses = {
  '/status': { uptime_seconds: 116500, ingestion: { status: 'ok' }, vector_expected: true,
    vector_index_ready: true, embedding_provider_ok: true, total_source_items: 42861,
    total_memory_objects: 1589, active_memory_objects: 1254, derived_memory: { enabled: false },
    storage: { sqlite_mb: 84, relay_sqlite_mb: 15, vector_index_mb: 12 } },
  '/debug/queue/health': { status_counts: { completed: 42861 }, status_counts_24h: { completed: 346 } },
  '/relay/summary': summary,
  '/relay/overview': { containers: [{ container_ref: workspace, active_session_count: 5, session_count: 5 }] },
  '/relay/sessions': { sessions, total: sessions.length },
  '/containers': {
    containers: [workspace,'git:example.org/studio/atlas-mobile','東京 <img src=x>'],
    history_suggestions: [workspace],
  },
  '/actors': {actors:['Morgan','Kai']},
  '/sources': {sources:[{id:'first',content:'Earlier notes. '.repeat(30)+'Review the export? Include the translated headings and review it on mobile.',role:'user',created_at:now,thread_ref:'Discussion 1'}],total:1},
  '/sources/first': {source:{id:'first',content:'Review the export?',role:'user',created_at:now,container_ref:workspace,actor_ref:'Morgan',thread_ref:'Discussion 1'}},
  '/source/first/context': {items:[
    {is_anchor:true,role:'user',content:'Review the export?',recorded_at:now},
    {role:'assistant',content:'東京 <img src=x> checked',recorded_at:now},
  ]},
  '/relay/messages': { messages, endpoint_sessions: sessions, until: now, has_more: true,
    next_before_created_at: messages.at(-1).created_at, next_before_id: 'm6' },
};
const browser = await chromium.launch();
try {
  const page = await browser.newPage({ viewport: { width: 1440, height: 920 }, timezoneId: 'UTC' });
  page.setDefaultTimeout(4000);
  const errors = [], reads = [];
  const health = ['/status','/debug/queue/health','/relay/summary'];
  const relay = ['/relay/messages'];
  let holdStatus, holdMessages, holdSessions, holdQueue, evaluation=false;
  page.on('pageerror', e => errors.push(e.message));
  await page.route('**/*', route => {
    const url = new URL(route.request().url());
    const path = url.pathname.replace('/dashboard/api', '');
    if (url.origin !== 'http://dashboard.test' || route.request().method() !== 'GET') {
      errors.push('Unexpected request: ' + path);
      return route.abort();
    }
    if (path === '/dashboard') return route.fulfill({ contentType: 'text/html', body: evaluation ?
      html.replace('<body data-roi-enabled="false">','<body data-roi-enabled="true">') : html });
    reads.push(path);
    if (health.includes(path) || (url.pathname.startsWith('/dashboard/api/') && path !== '/effectiveness/reports')) {
      assert.equal(route.request().headers()['x-pallium-dashboard'], 'background', path);
    }
    if (path === '/status' && holdStatus) return holdStatus(route);
    if (path === '/debug/queue/health' && holdQueue) return holdQueue(route);
    if (path === '/relay/sessions' && holdSessions) return holdSessions(route);
    if (path === '/relay/messages' && holdMessages) return holdMessages(route);
    if (path === '/relay/overview') assert.equal(url.searchParams.get('include_summary'),'false');
    if (path.startsWith('/sources')||path.startsWith('/source/')) {
      assert.equal(url.searchParams.get('container_ref'),workspace);
      assert.equal(url.searchParams.get('query_visibility'),'private');
      if(path.startsWith('/source/'))assert.equal(url.searchParams.get('query_actor_ref'),'Morgan');
    }
    const data = responses[path];
    if (data === 'deferred') return route.fulfill({ status: 503, headers: { 'Retry-After': '1' } });
    if (data === null) return route.fulfill({ status: 503 });
    if (path === '/relay/messages') {
      assert.equal(url.searchParams.get('limit'),'25');
      if (url.searchParams.has('before_id')) {
        assert.equal(url.searchParams.get('until'), data.until);
        return route.fulfill({ json: { ...data, messages: [messages.at(-1), { ...messages[0], id: 'older' }], has_more: false } });
      }
      const state = url.searchParams.get('delivery_state');
      if (state) return route.fulfill({ json: { ...data, has_more: false,
        messages: data.messages.filter(m => m.deliveries[0].state === state) } });
    }
    return route.fulfill({ json: data ?? {} });
  });
  const capture = async name => {
    if (process.env.DASHBOARD_SHOTS) await page.screenshot({ path: join(process.env.DASHBOARD_SHOTS, name + '.png') });
  };
  await page.goto('http://dashboard.test/dashboard');
  await page.getByText('Pallium is operating normally').waitFor();
  const text = selector => page.locator(selector).innerText();
  const checkWidth = async () => assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), page.viewportSize().width);
  assert.equal(await text('#relay-latency'), '420 ms');
  assert.equal(await page.isVisible('#tab-evaluation'), false);
  assert.equal(await page.isVisible('#relay-wake-health'), false);
  assert.equal(await page.isVisible('#memory-browser > summary'),false,'disabled derivation starts collapsed');
  assert.deepEqual(reads.splice(0),health);
  await capture('operations');
  for (const path of ['/status', '/debug/queue/health', '/relay/summary']) {
    const original = responses[path];
    responses[path] = path === '/relay/summary' ? 'deferred' : null;
    await page.reload();
    await page.getByText('Health check incomplete').waitFor();
    assert.doesNotMatch(await text('#health-badge'), /healthy/i);
    if (path === '/relay/summary') assert.match(await text('#ops-updated'),/Relay stats refresh postponed/);
    responses[path] = original;
  }
  const usable = summary.relay_wake;
  summary.relay_wake = {...usable, state:'unknown', reason:'authority_unavailable'};
  await page.reload();
  await page.getByText('Health check incomplete').waitFor();
  assert.equal(await text('#health-badge'),'Health unknown');
  assert.match(await text('#ops-updated'),/Codex scheduling unavailable/);
  assert.match(await text('#ops-systems'),/scheduling unknown/);
  summary.relay_wake = {...usable, state:'degraded', reason:'authority_uninitialized'};
  await page.reload();
  await page.getByText('Codex scheduling is degraded.').waitFor();
  assert.equal(await text('#health-badge'),'Warning');
  summary.relay_wake = usable;
  summary.status = 'attention';
  summary.awaiting_recipient_checkin={status:'actionable',count:6,failure_count:2,details_truncated:true,details:[
    {endpoint_id:sessions[1].id,trace_outcome:'deferred',message_id:'m0',trace_recorded_at:now},
    {endpoint_id:'invalid',trace_outcome:'failed',message_id:'m1'}]};
  summary.possible_identity_collisions={claimable_delivery_count:1,groups:[{runtime:'opencode',endpoints:[
    {endpoint_id:sessions[0].id,container_ref:'東京 <img src=x>',lifecycle:'recent',claimable_delivery_count:1}]}]};
  summary.relay_wake={...usable,unresolved_uncertain_count:4};
  summary.deliveries.live_unacknowledged_total=summary.deliveries.pending_now=36;
  evaluation=true;
  await page.reload();
  await page.locator('#refresh-health:enabled').waitFor();
  await page.check('#auto-health');
  const warnings=page.locator('#ops-issues button');
  assert.equal(await warnings.count(),3);
  for(const [width,height] of [[2000,996],[1490,728],[1366,720],[1280,720],[1100,720],[900,844],[390,844],[320,844]]){
    await page.setViewportSize({width,height});
    await checkWidth();
    assert.ok(await warnings.evaluateAll(items=>items.every(b=>b.scrollWidth<=b.clientWidth&&b.scrollHeight<=b.clientHeight)));
    if(width>=1100){
      const stats=page.locator('#relay-health-panel .relay-grid>div');
      assert.equal(await stats.count(),5);
      assert.ok(await stats.evaluateAll(items=>items.every(el=>{
        const box=el.getBoundingClientRect();
        return box.height>0&&box.top>=0&&box.bottom<=innerHeight&&el.scrollWidth<=el.clientWidth;
      })),`All Relay statistics fit at ${width} × ${height}`);
    }
  }
  await page.setViewportSize({width:1490,height:728});
  await capture('operations-compact');
  await warnings.last().click();
  assert.ok(await page.locator('#relay-diagnostics').evaluate(el=>el.open));
  assert.match(await text('#relay-waiting-guidance'),/Waiting for receipt: 36/);
  assert.match(await text('#relay-actions'),/2 of 6.*Retries paused: 4.*Do not resend.*Sharing can be intentional.*overlap/s);
  assert.equal(await page.isVisible('#relay-note'),false);
  await capture('delivery-actions');
  await page.click('#relay-recipients summary');
  assert.equal(await page.locator('#relay-links a').count(),2);
  assert.equal(await page.locator('#relay-links img').count(),0);
  assert.match(await text('#relay-links'),/deferred.*東京.*Only part/s);
  await page.setViewportSize({width:320,height:844});
  await checkWidth();
  await page.locator('#relay-links a').first().click();
  await page.getByText('Opened Reviewer.').waitFor();
  await page.click('#tab-operational');
  await page.getByText('View pending messages →').click();
  await page.locator('[data-rmsg="m0"]').waitFor();
  assert.equal(await page.inputValue('#relay-state-filter'),'pending');
  await page.click('#tab-operational');
  await page.getByText('View claimed messages →').click();
  await page.locator('[data-rmsg="m2"]').waitFor();
  assert.equal(await page.inputValue('#relay-state-filter'),'claimed');
  await page.click('#tab-operational');
  summary.deliveries.live_unacknowledged_total=summary.deliveries.pending_now=2;
  await page.setViewportSize({width:1440,height:920});
  evaluation=false;
  delete summary.awaiting_recipient_checkin;
  delete summary.possible_identity_collisions;
  summary.relay_wake=usable;
  summary.codex_readiness = { state: 'review_required' };
  await page.reload();
  await page.locator('[data-ops-target="relay-diagnostics"]').click();
  assert.match(await text('#relay-actions'),/restart Codex/);
  await page.click('#relay-evidence summary');
  assert.match(await text('#relay-note'), /restart Codex/);
  assert.match(await text('#ops-title'), /warnings/);
  summary.status = 'active';
  delete summary.codex_readiness;
  await page.reload();
  await page.getByText('Pallium is operating normally').waitFor();
  reads.length=0;
  await page.click('#tab-relay');
  await page.locator('[data-rmsg="m0"]').waitFor();
  assert.ok((await page.locator('[data-rmsg="m0"]').boundingBox()).y < 500);
  assert.match(await text('#relay-snapshot'), /Snapshot.*Older messages/);
  assert.equal(await page.isVisible('#refresh-health'), false);
  assert.deepEqual(reads.splice(0),relay);
  assert.equal(await page.isVisible('#relay-work-ref-find'), false);
  assert.equal(await page.locator('[data-rsession]').count(), 4);
  await capture('relay');
  responses['/relay/sessions']=null;
  await page.locator('#relay-window-note').evaluate(el=>el.textContent='Previous timeline retained.');
  await page.click('#relay-session-discovery');
  await page.getByText(/Directory unavailable/).waitFor();
  assert.equal(await text('#relay-window-note'),'Previous timeline retained.');
  assert.equal(await page.locator('[data-rsession]').count(),4);
  assert.deepEqual(reads.splice(0),['/relay/sessions']);
  responses['/relay/sessions']={sessions,total:sessions.length};
  await page.click('#relay-session-discovery');
  await page.locator('[data-rsession]').nth(4).waitFor();
  assert.equal(await page.locator('[data-rsession]').count(), 5);
  assert.equal(await page.isVisible('#relay-directory-error'),false);
  assert.equal(await text('#relay-window-note'),'Previous timeline retained.');
  assert.deepEqual(reads.splice(0),['/relay/sessions']);
  await page.fill('#relay-session-search', '@Records');
  await page.locator('[data-rsession]').click();
  assert.match(await text('#relay-messages'), /No matches/);
  await page.click('#relay-clear');
  await page.fill('#relay-session-search', '');
  await page.click('#relay-session-discovery');
  await page.locator('[data-rsession]').first().press('Enter');
  assert.match(await text('#relay-selection'), /Planner/);
  await page.getByText('Session addresses & name').click();
  assert.equal(await text('#rselector'), sessions[0].id);
  assert.deepEqual(reads,[]);
  await page.locator('summary').filter({hasText:/^Work references$/}).click();
  await page.locator('#rworkadd').waitFor();
  assert.deepEqual(reads.splice(0),['/relay/sessions/work-refs']);
  await page.click('[data-rmsg="m0"]');
  assert.match(await text('#relay-message-detail'), /Waiting for the recipient/);
  assert.equal(await page.isVisible('#relay-connections'),false);
  assert.ok((await page.locator('#rparent').boundingBox()).y<page.viewportSize().height);
  await page.click('#rparent');
  assert.match(await text('#relay-message-detail'), /Receipt confirmed/);
  assert.equal(await text('#relay-selection'), 'Newest first');
  assert.deepEqual(reads,[]);
  await page.getByText('Delivery trace & addresses',{exact:true}).click();
  await page.getByText('No trace events are available.').waitFor();
  assert.match(await text('#relay-trace-content'), /No trace events/);
  assert.deepEqual(reads.splice(0),['/relay/messages/m1/trace']);
  await page.click('#relay-more');
  await page.locator('[data-rmsg="older"]').waitFor();
  assert.equal(await page.locator('[data-rmsg]').count(), messages.length + 1);
  assert.equal(await page.isVisible('#relay-more'), false);
  assert.deepEqual(reads.splice(0),relay);
  await page.click('#relay-session-discovery');
  const snapshot=await text('#relay-snapshot'),detail=await text('#relay-message-detail');
  const waitingDirectory=new Promise(resolve=>{holdSessions=resolve});
  await page.selectOption('#relay-lifecycle-filter','dormant');
  const lateDirectory=await waitingDirectory;
  holdSessions=null;
  assert.equal(new URL(lateDirectory.request().url()).searchParams.get('lifecycle'),'dormant');
  responses['/relay/sessions']={sessions:[sessions[4]],total:1};
  await page.selectOption('#relay-lifecycle-filter','closed');
  await page.locator(`[data-rsession="${sessions[4].id}"]`).waitFor();
  await lateDirectory.fulfill({json:{sessions:[sessions[0]],total:1}});
  await page.waitForLoadState('networkidle');
  assert.equal(await page.locator('[data-rsession]').getAttribute('data-rsession'),sessions[4].id);
  assert.equal(await text('#relay-snapshot'),snapshot);
  assert.equal(await text('#relay-message-detail'),detail);
  assert.ok(await page.isVisible('[data-rmsg="older"]'));
  responses['/relay/sessions']={sessions,total:sessions.length};
  await page.selectOption('#relay-lifecycle-filter','recent');
  await page.locator('[data-rsession]').nth(4).waitFor();
  assert.deepEqual(reads.splice(0),Array(3).fill('/relay/sessions'));
  await page.click('#relay-session-discovery');
  await page.click('#rconversation');
  assert.match(await text('#relay-selection'),/↔/);
  await page.click('#relay-clear');
  await page.locator('#relay-connections button').first().press('Enter');
  assert.match(await text('#relay-selection'), /↔/);
  await page.click('#relay-pairs');
  await page.click('#relay-network');
  await page.locator('#relay-map [data-rfrom]').first().press('Enter');
  assert.match(await text('#relay-selection'), /↔/);
  await page.click('#relay-pairs');
  await page.click('#relay-expand');
  await page.click('#relay-zoom-in');
  await page.click('#relay-zoom-fit');
  await page.click('#relay-expand');
  reads.length=0;
  await page.click('#relay-filters-toggle');
  await page.locator('#relay-container-filter option').nth(1).waitFor({state:'attached'});
  assert.deepEqual(reads.splice(0),['/relay/overview']);
  await page.selectOption('#relay-state-filter', 'expired');
  await page.locator('[data-rmsg="m3"]').waitFor();
  assert.deepEqual(reads.splice(0),relay);
  assert.equal(await page.locator('[data-rmsg]').count(), 1);
  await page.click('#relay-reset');
  await page.click('#relay-filters-toggle');
  await page.locator('[data-rmsg="m6"]').click();
  assert.equal(await text('.message-body'), messages[6].payload);
  assert.equal(await page.locator('#relay-workspace img').count(), 0);
  for (const width of [1100, 900, 390, 320]) {
    await page.setViewportSize({ width, height: 844 });
    await checkWidth();
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await page.click('#relay-clear');
  await page.locator('[data-rmsg="m0"]').scrollIntoViewIfNeeded();
  await page.evaluate(() => window.scrollTo(0,0));
  await capture('relay-phone');
  await page.click('[data-rmsg="m0"]');
  assert.equal(await page.evaluate(() => document.activeElement.classList.contains('relay-detail-pane')), true);
  await page.getByText('Back to messages').click();
  const activity = responses['/relay/messages'];
  responses['/relay/messages'] = null;
  await page.getByRole('button', {name:/Refresh activity/}).click();
  await page.getByText('Could not load messages.').waitFor();
  assert.equal(await page.isVisible('#relay-more'), false);
  responses['/relay/messages'] = { messages: [], until: now };
  await page.getByRole('button', {name:/Refresh activity/}).click();
  await page.getByText('No delivery records to show.').waitFor();
  responses['/relay/messages'] = activity;
  await page.click('#check-health');
  await page.locator('#refresh-health:enabled').waitFor();
  await checkWidth();
  await capture('operations-phone');
  await page.click('#relay-expired-24h');
  await page.locator('[data-rmsg="m3"]').waitFor();
  assert.equal(await page.inputValue('#relay-state-filter'), 'expired');
  assert.match(await text('#relay-filters-toggle'), /expired/);
  assert.equal(await page.isVisible('#relay-reset'),true);
  await page.click('#relay-filters-toggle');
  await page.click('#relay-reset');
  await page.locator('[data-rmsg="m0"]').waitFor();
  await page.selectOption('#relay-container-filter', workspace);
  await page.waitForFunction(() => document.querySelector('#relay-snapshot').textContent.includes('loaded'));
  await page.click('#relay-filters-toggle');
  await checkWidth();
  await page.click('#tab-operational');
  await page.locator('#refresh-health:enabled').waitFor();
  reads.length=0;
  await page.click('#find-history');
  await page.waitForSelector('#source-container-options button');
  assert.deepEqual(reads.splice(0),['/containers'],'opening History does not load optional owners');
  assert.deepEqual(await page.locator('[data-workspace]').allTextContents(),[workspace]);
  await page.getByRole('button',{name:'Show all workspaces'}).click();
  assert.equal(await page.locator('[data-workspace]').count(),3);
  assert.equal(await page.locator('#source-container-options img').count(),0);
  await page.getByRole('button',{name:'Show recent and active workspaces'}).click();
  assert.equal(await page.locator('[data-workspace]').count(),1);
  await page.fill('#source-container','atlas-mobile');
  await page.getByRole('button',{name:'git:example.org/studio/atlas-mobile',exact:true}).click();
  assert.equal(await page.inputValue('#source-container'),'git:example.org/studio/atlas-mobile');
  assert.ok(await page.isEnabled('#source-load'));
  await page.fill('#source-container','atlas');
  assert.equal(await page.locator('[data-workspace]').count(),2);
  await page.press('#source-container','Enter');
  assert.ok(await page.isDisabled('#source-load'));
  assert.deepEqual(reads,[]);
  await page.press('#source-container','ArrowDown');
  assert.ok(await page.locator('[data-workspace]:focus').count());
  await page.keyboard.press('Enter');
  assert.equal(await page.inputValue('#source-container'),workspace);
  assert.ok(await page.locator('#source-query:focus').count());
  await page.clock.install();
  const sourceResults=responses['/sources'];
  responses['/sources']='deferred';
  await page.fill('#source-query','export');
  await page.click('#source-load');
  await page.locator('#source-status').getByText(/retrying/).waitFor();
  responses['/sources']=sourceResults;
  await page.clock.runFor(1000);
  await page.waitForSelector('[data-source]');
  assert.equal(await text('[data-source] mark'),'export');
  assert.ok(await page.locator('[data-source]').evaluate(el=>el.scrollWidth<=el.clientWidth));
  await page.click('[data-source]');
  await page.locator('#source-context').waitFor();
  assert.equal(await text('#source-detail mark'),'export');
  await page.setViewportSize({width:1490,height:728});
  await page.locator('#source-browser-panel').evaluate(el=>el.scrollIntoView());
  await capture('search-history');
  await page.setViewportSize({width:390,height:844});
  await checkWidth();
  await page.click('#source-context');
  await page.locator('.history-turn.anchor').waitFor();
  assert.match(await text('.history-turn.anchor'),/Selected.*Review the export/s);
  assert.match(await text('.history-turn:last-of-type'),/東京 <img src=x> checked/);
  assert.equal(await page.locator('#source-context-result img').count(),0);
  assert.equal(await page.isVisible('#source-detail .message-body'),false);
  await page.click('#source-context');
  assert.ok(await page.isVisible('#source-detail .message-body'));
  await page.click('#source-context');
  await page.click('#source-back');
  assert.ok(await page.locator('[data-source]:focus').count());
  assert.deepEqual(reads.splice(0),['/sources','/sources','/sources/first','/source/first/context']);
  await page.fill('#source-query','missing');
  assert.equal(await page.locator('[data-source],.history-turn').count(),0);
  assert.ok(await page.isDisabled('#source-next'));
  assert.deepEqual(reads,[]);
  responses['/sources']={items:[],total:0};
  await page.press('#source-query','Enter');
  await page.getByText('0 results',{exact:true}).waitFor();
  assert.equal(await text('#source-page'),'0 results');
  assert.match(await text('#source-rows'),/Try fewer words/);
  await page.click('#source-browser .source-advanced summary');
  await page.selectOption('#source-actor','Morgan');
  assert.deepEqual(reads.splice(0),['/sources','/actors']);
  await page.fill('#source-role','user');
  const filtered=page.waitForRequest(r=>r.url().includes('/sources?'));
  responses['/sources']='deferred';
  await page.click('#source-load');
  const params=new URL((await filtered).url()).searchParams;
  assert.equal(params.get('actor_ref'),'Morgan');
  assert.equal(params.get('role'),'user');
  await page.locator('#source-status').getByText(/retrying/).waitFor();
  await page.clock.runFor(1000);
  await page.locator('#source-status').getByText(/Choose Search history to try again/).waitFor();
  assert.deepEqual(reads.splice(0),['/sources','/sources']);
  await page.click('#source-load');
  await page.locator('#source-status').getByText(/retrying/).waitFor();
  await page.click('#source-clear');
  await page.clock.runFor(1000);
  assert.deepEqual(reads.splice(0),['/sources'],'a changed scope cancels the retry');
  assert.equal(await page.inputValue('#source-query'),'');
  assert.equal(await page.inputValue('#source-container'),workspace);
  assert.equal(await page.inputValue('#source-actor'),'');
  assert.equal(await page.inputValue('#source-role'),'');
  await page.setViewportSize({width:320,height:844});
  const phrase='[v2.0] 東京';
  const long={...responses['/sources/first'].source,content:'Earlier notes.\n'.repeat(80)+phrase+' <img src=x>\n'+'After.\n'.repeat(80)};
  const firstPage={sources:Array.from({length:25},(_,i)=>({...long,id:`entry-${i}`})),total:26};
  responses['/sources']=firstPage;
  await page.fill('#source-query',phrase);
  await page.press('#source-query','Enter');
  await page.getByText('1–25 of 26').waitFor();
  assert.equal(await page.locator('[data-source]').count(),25);
  assert.ok(await page.isDisabled('#source-prev'));
  responses['/sources']={sources:[long],total:26};
  const nextPage=page.waitForRequest(r=>r.url().includes('/sources?'));
  await page.click('#source-next');
  assert.equal(new URL((await nextPage).url()).searchParams.get('offset'),'25');
  await page.getByText('26–26 of 26').waitFor();
  assert.ok(await page.isDisabled('#source-next'));
  responses['/sources/first']=null;
  await page.click('[data-source]');
  await page.locator('#source-detail .evidence-error').waitFor();
  responses['/sources/first']={source:long};
  await page.click('[data-source]');
  const match=page.locator('#source-detail mark');
  await match.waitFor();
  assert.equal(await match.textContent(),phrase);
  assert.equal(await page.locator('#source-browser img').count(),0);
  assert.ok(await match.evaluate(mark=>{
    const box=mark.getBoundingClientRect();
    return box.top>=document.querySelector('#source-context').getBoundingClientRect().bottom &&
      box.bottom<=Math.min(innerHeight,document.querySelector('#source-detail').getBoundingClientRect().bottom);
  }),'long message opens at the match with actions visible');
  await capture('history-phone');
  responses['/source/first/context']=null;
  await page.click('#source-context');
  await page.locator('#source-context-result.evidence-error').waitFor();
  responses['/source/first/context']={items:[]};
  await page.click('#source-context');
  await page.getByText(/No surrounding messages available/).last().waitFor();
  assert.ok(await page.isVisible('#source-detail .message-body'));
  await page.click('#source-back');
  responses['/sources']=firstPage;
  await page.click('#source-prev');
  await page.getByText('1–25 of 26').waitFor();
  await page.click('#source-browser-panel > summary');
  const containers=responses['/containers'],actors=responses['/actors'];
  responses['/containers']=responses['/actors']=null;
  await page.click('#find-history');
  await page.getByText(/Workspace list unavailable. Reopen to retry/).waitFor();
  await page.getByText(/Owner list unavailable/).waitFor();
  assert.equal(await page.inputValue('#source-container'),workspace);
  await page.click('#source-browser-panel > summary');
  responses['/containers']=containers;
  responses['/actors']=actors;
  await page.click('#find-history');
  await page.waitForFunction(()=>!document.querySelector('#source-owner-note').textContent && !document.querySelector('#source-container-options').textContent);
  await page.fill('#source-container','unknown');
  assert.ok(await page.isDisabled('#source-load'));
  assert.match(await text('#source-container-options'),/No workspace matches/);
  await checkWidth();

  // A single page can connect many sessions to one participant.
  const group=Array.from({length:18},(_,i)=>({...sessions[0],id:`peer-${i}`,alias:i===1?'東京 <img> '+ 'wide'.repeat(20):`Peer ${i}`}));
  group[2].alias=group[3].alias=null;
  group[3].container_ref='git:example.org/studio/other';
  const busy=Array.from({length:25},(_,i)=>({
    ...messages[1],id:`busy-${i}`,sender_endpoint_id:group[i<17?0:i-16].id,
    deliveries:[{recipient_endpoint_id:group[i<17?i+1:0].id,state:'delivered'}],
  }));
  responses['/relay/messages']={...activity,messages:busy,endpoint_sessions:group,total:20000};
  await page.setViewportSize({width:1440,height:920});
  reads.length=0;
  await page.goto('http://dashboard.test/dashboard?dense#relay');
  await page.locator('[data-rmsg="busy-24"]').waitFor();
  assert.match(await text('#relay-snapshot'),/25 of 20,000 messages loaded/);
  const connections=page.locator('#relay-connections button');
  assert.equal(await connections.count(),17);
  await page.click('#relay-expand');
  assert.equal(await page.inputValue('#relay-map-center'),'peer-0');
  assert.equal(await page.locator('#relay-map-center option').count(),18);
  assert.match(await text('#relay-map-center'),/studio\/atlas · opencode:session-0/);
  assert.match(await text('#relay-map-center'),/studio\/other · opencode:session-0/);
  assert.equal(await page.locator('#relay-map svg,#relay-connections img').count(),0);
  assert.equal(await connections.count(),17);
  assert.match(await connections.first().innerText(),/1 outgoing · 1 incoming/);
  assert.match(await connections.last().innerText(),/1 outgoing · 0 incoming/);
  await capture('relay-dense');
  await page.selectOption('#relay-map-center','peer-17');
  assert.equal(await connections.count(),1);
  assert.match(await connections.first().innerText(),/0 outgoing · 1 incoming/);
  await connections.first().press('Enter');
  assert.equal(await page.locator('[data-rmsg]').count(),1);
  assert.equal(await page.inputValue('#relay-map-center'),'peer-17');
  await page.click('#relay-clear');
  await page.click('#relay-network');
  assert.equal(await page.locator('.relay-node').count(),18);
  assert.ok(await page.locator('.relay-node text').evaluateAll(labels=>labels.every(label=>label.getBoundingClientRect().right<=label.parentNode.querySelector('rect').getBoundingClientRect().right)));
  assert.equal(await page.locator('.relay-edge').count(),17);
  assert.equal(await page.locator('.edge-count:visible').count(),0);
  await page.locator('.relay-edge').first().focus();
  assert.match(await text('.relay-map-hint'),/delivered 1/);
  await page.click('#relay-network');
  await page.selectOption('#relay-map-center','peer-0');
  for(const width of [900,390,320]){
    await page.setViewportSize({width,height:844});
    await checkWidth();
    assert.ok(await connections.evaluateAll(rows=>rows.every(b=>b.scrollWidth<=b.clientWidth)));
  }
  await page.click('#relay-pairs');
  assert.equal(await connections.count(),17);
  assert.deepEqual(reads.splice(0),relay,'navigating dense connections reuses loaded messages');
  responses['/relay/messages']=activity;

  // Virtual time advances browser timers only. Hold a real response across several cycles.
  await page.setViewportSize({width:1440,height:920});
  responses['/status'].derived_memory.enabled=true;
  const service=responses['/status'];
  service.uptime_seconds=1222;
  reads.length=0;
  await page.goto('http://dashboard.test/dashboard?performance');
  await page.getByText('Pallium is operating normally').waitFor();
  assert.ok(await page.isVisible('#memory-browser > summary'),'enabled derivation opens automatically');
  const uptime=()=>text('#header-uptime');
  await page.clock.runFor(90000);
  assert.equal(await uptime(),'uptime at check: 20m 22s');
  assert.deepEqual(reads.splice(0),health,'no background reads even with derivation enabled');
  await page.click('#refresh-health');
  await page.locator('#refresh-health:enabled').waitFor();
  assert.deepEqual(reads.splice(0),health);

  responses['/relay/summary']='deferred';
  await page.reload();
  await page.locator('#refresh-health:enabled').waitFor();
  assert.equal(await text('#relay-messages-24h'),'—');
  assert.match(await text('#relay-capability-state'),/No delivery counts available/);
  assert.equal(await text('#relay-pending-sub'),'Unavailable');
  assert.deepEqual(reads.splice(0),health,'initial check does not retry');

  const retrying=page.getByText('Relay stats refresh postponed · retrying…',{exact:true});
  await page.click('#refresh-health');
  await retrying.waitFor();
  assert.ok(await page.isDisabled('#refresh-health'));
  assert.deepEqual(reads.splice(0),health);
  responses['/relay/summary']=summary;
  await page.clock.runFor(1000);
  await page.locator('#refresh-health:enabled').waitFor();
  assert.deepEqual(reads.splice(0),['/relay/summary'],'retry reads only Relay stats');
  assert.equal(await text('#relay-messages-24h'),'68');
  assert.equal(await text('#relay-latency'),'420 ms');
  assert.match(await text('#ops-updated'),/^Checked /);
  const lastCompleteCheck=(await text('#ops-updated')).slice('Checked '.length);
  const previousWake=await text('#relay-wake-health');

  responses['/relay/summary']='deferred';
  await page.click('#tab-relay');
  await page.locator('[data-rmsg="m0"]').waitFor();
  reads.length=0;
  await page.click('#check-health');
  await retrying.waitFor();
  await page.clock.runFor(1000);
  await page.locator('#refresh-health:enabled').waitFor();
  await page.clock.runFor(30000);
  assert.deepEqual(reads.splice(0),[...health,'/relay/summary'],'persistent deferrals stop after one retry');
  assert.equal(await text('#relay-messages-24h'),'68');
  assert.ok((await text('#relay-capability-state')).includes('Showing stats from '+lastCompleteCheck));
  assert.equal(await text('#relay-wake-health'),previousWake);
  assert.match(await text('#ops-updated'),/Relay stats refresh postponed/);
  assert.ok((await text('#ops-updated')).includes('Last complete check '+lastCompleteCheck));

  await page.click('#refresh-health');
  await retrying.waitFor();
  await page.evaluate(()=>Object.defineProperty(document,'hidden',{value:true,configurable:true}));
  await page.clock.runFor(1000);
  await page.locator('#refresh-health:enabled').waitFor();
  assert.deepEqual(reads.splice(0),health,'leaving the dashboard skips the retry');
  await page.evaluate(()=>delete document.hidden);

  responses['/relay/summary']=null;
  await page.click('#refresh-health');
  await page.locator('#refresh-health:enabled').waitFor();
  await page.clock.runFor(1000);
  assert.deepEqual(reads.splice(0),health,'ordinary errors do not retry');
  assert.equal(await text('#relay-messages-24h'),'68','an ordinary error also keeps the last count');
  const queueStats=responses['/debug/queue/health'];
  const completed=await text('#qs-completed-24h');
  responses['/status']=responses['/debug/queue/health']='deferred';
  responses['/relay/summary']={...summary, latency_seconds:{...summary.latency_seconds,total_p50:0.5}};
  await page.click('#refresh-health');
  await page.locator('#refresh-health:enabled').waitFor();
  assert.deepEqual(reads.splice(0),health);
  assert.equal(await uptime(),'uptime at check: 20m 22s');
  assert.equal(await text('#qs-completed-24h'),completed);
  assert.equal(await text('#relay-latency'),'500 ms','a successful section updates during a partial check');
  assert.equal(await page.locator('#storage-panel[data-stale],#history-processing-panel[data-stale]').count(),2);
  assert.match(await text('#ops-updated'),/Service status, History processing refresh postponed/);
  responses['/status']=service;
  responses['/debug/queue/health']=queueStats;
  responses['/relay/summary']=summary;
  await page.click('#refresh-health');
  await page.locator('#refresh-health:enabled').waitFor();
  assert.deepEqual(reads.splice(0),health);
  assert.equal(await page.locator('#storage-panel[data-stale],#history-processing-panel[data-stale]').count(),0);
  assert.match(await text('#ops-updated'),/^Checked /);
  await page.reload();
  await page.locator('#refresh-health:enabled').waitFor();
  assert.deepEqual(reads.splice(0),health);
  await page.check('#auto-health');
  await page.clock.runFor(11000);
  assert.equal(await text('#health-timer'),'Next in 4s');
  assert.equal(await uptime(),'est. uptime: 20m 33s');
  assert.deepEqual(reads,[],'uptime ticks do not poll the server');
  service.uptime_seconds=0;
  await page.clock.runFor(4000);
  await page.locator('#refresh-health:enabled').waitFor();
  assert.equal(await uptime(),'est. uptime: 0s','a restart replaces the estimate');
  assert.deepEqual(reads.splice(0),health);
  await page.clock.runFor(1000);
  assert.equal(await uptime(),'est. uptime: 1s');
  for(const sample of [null, {...service,uptime_seconds:undefined}, {...service,uptime_seconds:-1}, {...service,uptime_seconds:'10'}]){
    responses['/status']=sample;
    await page.clock.runFor(15000);
    await page.locator('#refresh-health:enabled').waitFor();
    assert.equal(await uptime(),sample?'uptime: —':'uptime at check: 0s');
    assert.deepEqual(reads.splice(0),health);
  }
  responses['/status']=service;
  service.uptime_seconds=3599.5;
  await page.clock.runFor(15000);
  await page.locator('#refresh-health:enabled').waitFor();
  await page.clock.runFor(1000);
  assert.equal(await uptime(),'est. uptime: 1h 0m 0s');
  assert.deepEqual(reads.splice(0),health);
  await page.uncheck('#auto-health');
  await page.clock.runFor(90000);
  assert.equal(await uptime(),'uptime at check: 59m 59s');
  assert.deepEqual(reads,[],'turning off the estimate also stops polling');
  assert.equal(await text('#health-timer'),'15s');
  responses['/relay/summary']='deferred';
  await page.check('#auto-health');
  let lastAttempt='';
  for(const width of [1440,320]){
    await page.setViewportSize({width,height:844});
    assert.equal(await text('#health-timer'),'Next in 15s');
    await page.clock.runFor(14000);
    assert.equal(await text('#health-timer'),'Next in 1s');
    assert.deepEqual(reads,[]);
    await page.clock.runFor(1000);
    await page.locator('#refresh-health:enabled').waitFor();
    const attempt=await text('#ops-updated');
    assert.match(attempt,/Last attempt .*Relay stats refresh postponed.*stale/);
    assert.match(await text('#ops-systems'),/Relay · stats refresh postponed/);
    assert.notEqual(attempt,lastAttempt);
    lastAttempt=attempt;
    assert.equal(await text('#health-badge'),'Health unknown');
    assert.deepEqual(reads.splice(0),health);
    await checkWidth();
  }
  const deferredStatus = new Promise(resolve=>{holdStatus=resolve});
  await page.clock.runFor(15000);
  const deferredHealthCheck = await deferredStatus;
  holdStatus=null;
  await page.evaluate(()=>Object.defineProperty(document,'hasFocus',{value:()=>false,configurable:true}));
  await deferredHealthCheck.fulfill({json:service});
  await page.locator('#refresh-health:enabled').waitFor();
  assert.match(await text('#ops-updated'),/Check interrupted.*Relay stats refresh postponed/);
  assert.match(await text('#ops-systems'),/Relay · stats refresh postponed/);
  assert.deepEqual(reads.splice(0),['/status']);
  responses['/relay/summary']=summary;
  await page.setViewportSize({width:1440,height:920});
  await page.evaluate(()=>{
    delete document.hasFocus;
    window.dispatchEvent(new Event('blur'));
    window.dispatchEvent(new Event('focus'));
  });
  await page.getByText('Pallium is operating normally').waitFor();
  assert.match(await text('#ops-updated'),/^Checked /);
  assert.deepEqual(reads.splice(0),health,'the next automatic attempt recovers without a manual retry');
  const delayed = new Promise(resolve=>{holdStatus=resolve});
  await page.clock.runFor(15000);
  await page.locator('#refresh-health:disabled').waitFor();
  const held=await delayed;
  holdStatus=null;
  assert.equal(await text('#health-badge'),'Checking health');
  assert.equal(await text('#health-timer'),'Refreshing…');
  assert.equal(await text('#ops-title'),'Checking Pallium…');
  assert.equal(await page.locator('#operational-summary.ok').count(),0);
  await page.clock.runFor(90000);
  assert.ok(await page.isDisabled('#refresh-health'));
  assert.deepEqual(reads,['/status']);
  await held.fulfill({json:responses['/status']});
  await page.locator('#refresh-health:enabled').waitFor();
  assert.deepEqual(reads.splice(0),health);
  const hide=hidden=>page.evaluate(value=>{
    Object.defineProperty(document,'hidden',{value,configurable:true});
    document.dispatchEvent(new Event('visibilitychange'));
  },hidden);
  const focus=focused=>page.evaluate(value=>{
    Object.defineProperty(document,'hasFocus',{value:()=>value,configurable:true});
    window.dispatchEvent(new Event(value?'focus':'blur'));
  },focused);
  const oneCycle=async()=>{
    await page.locator('#refresh-health:enabled').waitFor();
    assert.deepEqual(reads.splice(0),health);
  };
  summary.awaiting_recipient_checkin={status:'actionable',count:7,failure_count:2};
  await page.clock.runFor(15000);
  await oneCycle();
  assert.match(await text('#ops-issues'),/failed or deferred: 2/);
  await page.click('#ops-issues button');
  summary.awaiting_recipient_checkin.failure_count=1;
  await page.clock.runFor(10000);
  await focus(false);
  await page.clock.runFor(90000);
  assert.deepEqual(reads,[],'blur pauses the 15-second health countdown');
  await focus(true);
  await oneCycle();
  assert.match(await text('#ops-issues'),/failed or deferred: 1/);
  await page.click('#relay-evidence summary');
  assert.match(await text('#relay-note'),/1 of 7/);
  assert.match(await text('#relay-actions'),/1 of 7/);
  await focus(true);
  await hide(false);
  assert.deepEqual(reads,[],'duplicate foreground events do not refresh again');
  responses['/relay/summary']='deferred';
  await hide(true);
  await page.clock.runFor(90000);
  assert.deepEqual(reads,[],'hidden Operations stays quiet');
  await hide(false);
  await oneCycle();
  assert.match(await text('#relay-waiting-guidance'),/Waiting for receipt: 2/);
  assert.equal(await page.locator('#relay-advice').evaluate(el=>el.hidden),true);
  assert.match(await text('#relay-note'),/1 of 7/);
  assert.match(await text('#relay-capability-state'),/Stats refresh postponed · Showing stats from/);
  responses['/relay/summary']=summary;
  delete summary.awaiting_recipient_checkin;
  await page.clock.runFor(15000);
  await oneCycle();
  assert.equal(await text('#ops-issues'),'');
  assert.doesNotMatch(await text('#relay-note'),/1 of 7/);
  assert.equal(await page.locator('#relay-advice').evaluate(el=>el.hidden),false);
  assert.doesNotMatch(await text('#relay-actions'),/1 of 7/);
  assert.equal(await text('#health-badge'),'Healthy');
  await focus(false);
  assert.match(await text('#health-timer'),/Paused.*focus this window/);
  const pausedUptime=await uptime();
  await page.clock.runFor(90000);
  assert.equal(await uptime(),pausedUptime);
  assert.deepEqual(reads,[],'a visible but unfocused window stays quiet');
  const interrupt=new Promise(resolve=>{holdStatus=resolve});
  await focus(true);
  const interrupted=await interrupt;
  holdStatus=null;
  await hide(true);
  await hide(false);
  assert.deepEqual(reads,['/status'],'returning while a health check is running does not start another');
  await focus(false);
  await interrupted.fulfill({status:503});
  await page.locator('#refresh-health:enabled').waitFor();
  await page.clock.runFor(90000);
  assert.deepEqual(reads.splice(0),['/status'],'blur stops the rest of the automatic health check');
  assert.equal(await uptime(),'uptime at check: 59m 59s','a failed check keeps the last sampled uptime');
  assert.match(await text('#ops-updated'),/Last attempt .*interrupted/);
  assert.equal(await text('#health-badge'),'Health unknown');
  assert.equal(await text('#ops-title'),'Health check incomplete');
  await focus(true);
  await page.getByText('Pallium is operating normally').waitFor();
  assert.deepEqual(reads.splice(0),health);
  const waitingQueue=new Promise(resolve=>{holdQueue=resolve});
  await page.clock.runFor(15000);
  const queue=await waitingQueue;
  holdQueue=null;
  await focus(false);
  await queue.fulfill({json:{status_counts_24h:{failed:3}}});
  await page.locator('#refresh-health:enabled').waitFor();
  assert.match(await text('#ops-issues'),/History processing failures in 24h: 3/);
  assert.equal(await text('#health-badge'),'Health unknown');
  assert.deepEqual(reads.splice(0),health.slice(0,2));
  await hide(true);
  await page.clock.runFor(90000);
  await hide(false);
  assert.deepEqual(reads,[],'a visible but unfocused page does not refresh');
  await focus(true);
  await oneCycle();
  assert.equal(await text('#health-badge'),'Healthy');
  const retryingActivity=page.getByText('Relay activity deferred · retrying…',{exact:true});
  responses['/relay/messages']='deferred';
  await page.click('#tab-relay');
  await retryingActivity.waitFor();
  assert.ok(await page.isDisabled('#relay-refresh'));
  assert.deepEqual(reads.splice(0),relay);
  responses['/relay/messages']=activity;
  await page.clock.runFor(1000);
  await page.locator('[data-rmsg="m0"]').waitFor();
  await page.clock.runFor(90000);
  assert.deepEqual(reads.splice(0),relay,'opening Relay retries once with auto-refresh off');
  assert.ok(await page.locator('[data-rsession]').count());
  assert.ok(await page.locator('#relay-connections button, #relay-map .relay-edge').count());

  responses['/relay/messages']={messages:[],until:now};
  const directory=responses['/relay/sessions'];
  responses['/relay/sessions']='deferred';
  await page.click('#relay-refresh');
  await retryingActivity.waitFor();
  assert.deepEqual(reads.splice(0),[...relay,'/relay/sessions']);
  responses['/relay/sessions']=directory;
  await page.clock.runFor(1000);
  await page.getByText('No delivery records to show.').waitFor();
  assert.deepEqual(reads.splice(0),['/relay/sessions'],'retry only the deferred directory read');

  responses['/relay/messages']='deferred';
  await page.click('#relay-refresh');
  await retryingActivity.waitFor();
  responses['/relay/messages']={messages:[],until:now};
  responses['/relay/sessions']='deferred';
  await page.clock.runFor(1000);
  await page.getByText(/^Activity unavailable/).waitFor();
  await page.clock.runFor(30000);
  assert.deepEqual(reads.splice(0),[...relay,...relay,'/relay/sessions'],'one retry is shared across the load');

  responses['/relay/sessions']=directory;
  responses['/relay/messages']='deferred';
  await page.click('#relay-refresh');
  await retryingActivity.waitFor();
  await hide(true);
  await page.clock.runFor(1000);
  await page.locator('#relay-refresh:enabled').waitFor();
  assert.deepEqual(reads.splice(0),relay,'a hidden page does not retry');
  await hide(false);
  responses['/relay/messages']=activity;
  await page.click('#relay-refresh');
  await page.locator('[data-rmsg="m0"]').waitFor();
  assert.deepEqual(reads.splice(0),[...relay,'/relay/sessions']);
  await page.getByRole('button',{name:'Show message participants'}).click();
  await page.click('#tab-operational');
  await page.click('#tab-relay');
  await page.clock.runFor(60000);
  assert.deepEqual(reads,[],'switching between loaded snapshots makes no requests');
  await page.check('#auto-relay');
  await focus(false);
  assert.match(await text('#relay-timer'),/Paused.*focus this window/);
  await page.clock.runFor(90000);
  await hide(true);
  await focus(true);
  await page.clock.runFor(90000);
  assert.deepEqual(reads,[],'Relay stays quiet until both visible and focused');
  const nextMessages=new Promise(resolve=>{holdMessages=resolve});
  await hide(false);
  const firstAuto=await nextMessages;
  assert.equal(await text('#relay-timer'),'Refreshing…');
  holdMessages=null;
  assert.equal(new URL(firstAuto.request().url()).searchParams.has('until'),false);
  await page.clock.runFor(90000);
  assert.deepEqual(reads.splice(0),relay,'one message read even when a refresh takes longer than the interval');
  await page.click('[data-rmsg="m0"]');
  await firstAuto.fulfill({json:{...activity,messages:[]}});
  await page.locator('#relay-refresh:enabled').waitFor();
  await focus(false);
  await focus(true);
  await page.clock.runFor(90000);
  assert.deepEqual(reads,[]);
  assert.match(await text('#relay-message-detail'),/Waiting for the recipient/);
  assert.match(await text('#relay-auto-note'),/paused/);
  assert.equal(await text('#relay-timer'),'Paused');
  await page.click('#relay-clear');
  assert.equal(await text('#relay-timer'),'Next in 30s');
  const fresh={...messages[0],id:'fresh',payload:'New request'};
  assert.match(await text('#relay-snapshot'),/12:00:00/);
  responses['/relay/messages']={...activity,until:'2026-06-20T12:00:30Z',messages:[fresh,...messages]};
  await page.clock.runFor(30000);
  await page.locator('[data-rmsg="fresh"]').waitFor();
  const freshSnapshot=await text('#relay-snapshot');
  assert.match(freshSnapshot,/12:00:30/);
  assert.deepEqual(reads.splice(0),relay);
  responses['/relay/messages']=null;
  await page.clock.runFor(30000);
  await page.getByText(/Auto-refresh failed/).waitFor();
  assert.equal(await text('#relay-snapshot'),freshSnapshot);
  assert.ok(await page.isVisible('[data-rmsg="fresh"]'));
  assert.deepEqual(reads.splice(0),relay);
  responses['/relay/messages']='deferred';
  await page.clock.runFor(30000);
  await page.getByText(/Check deferred.*previous snapshot/).waitFor();
  assert.match(await text('#relay-window-note'),/^Last attempt /);
  assert.equal(await text('#relay-snapshot'),freshSnapshot);
  assert.equal(await text('#relay-timer'),'Next in 30s');
  assert.ok(await page.isVisible('[data-rmsg="fresh"]'));
  assert.deepEqual(reads.splice(0),relay);
  responses['/relay/messages']={...activity,until:'2026-06-20T12:02:00Z'};
  await page.clock.runFor(30000);
  await page.locator('#relay-refresh:enabled').waitFor();
  assert.equal(await text('#relay-window-note'),'');
  assert.match(await text('#relay-snapshot'),/12:02:00/);
  assert.deepEqual(reads.splice(0),relay);
  await page.click('#relay-more');
  await page.locator('[data-rmsg="older"]').waitFor();
  await page.clock.runFor(90000);
  assert.deepEqual(reads.splice(0),relay,'paging older messages suspends automatic checks');
  await page.click('#relay-refresh');
  await page.locator('[data-rmsg="m0"]').waitFor();
  await page.locator('[data-rsession]').first().click();
  await page.getByText('Session addresses & name').click();
  await page.fill('#raliasinput','unsaved');
  await page.clock.runFor(90000);
  assert.equal(await page.inputValue('#raliasinput'),'unsaved');
  assert.deepEqual(reads.splice(0),relay,'an edit stays in place');
  await page.click('#relay-clear');
  const lastMessages=new Promise(resolve=>{holdMessages=resolve});
  await page.clock.runFor(30000);
  const lastAuto=await lastMessages;
  holdMessages=null;
  await page.click('#tab-operational');
  assert.equal(await text('#health-timer'),'Waiting for other check');
  await page.clock.runFor(90000);
  assert.deepEqual(reads.splice(0),relay,'auto-refresh cycles never overlap across views');
  await lastAuto.fulfill({json:{...activity,messages:[]}});
  await page.waitForFunction(()=>!document.getElementById('relay-refresh').disabled);
  await page.click('#tab-relay');
  await page.locator('[data-rmsg="m0"]').waitFor();
  await page.uncheck('#auto-relay');
  assert.equal(await text('#relay-timer'),'30s');
  await focus(false);
  await focus(true);
  await page.clock.runFor(60000);
  assert.deepEqual(reads,[],'turning off Relay refresh stops its timer');
  await page.click('#check-health');
  await page.locator('#refresh-health:enabled').waitFor();
  await page.uncheck('#auto-health');
  assert.equal(await text('#health-timer'),'15s');
  await page.click('#refresh-health');
  await page.locator('#refresh-health:enabled').waitFor();
  await page.clock.runFor(60000);
  assert.deepEqual(reads.splice(0),[...health,...health]);
  await hide(true);
  await hide(false);
  assert.deepEqual(reads,[],'returning with Operations auto-refresh off does not start a check');
  const paused = new Promise(resolve=>{holdStatus=resolve});
  await page.click('#refresh-health');
  const inFlight=await paused;
  holdStatus=null;
  await hide(true);
  await inFlight.fulfill({json:responses['/status']});
  await page.locator('#refresh-health:enabled').waitFor();
  assert.deepEqual(reads.splice(0),['/status'],'a hidden page stops after the in-flight read');
  await hide(false);
  await page.locator('#refresh-health:enabled').waitFor();
  assert.deepEqual(reads.splice(0),health,'a partial health check recovers when visible');
  const stamp=await page.evaluate(()=>Date.now());
  responses['/metrics/totals']='deferred';
  await page.click('#query-activity summary');
  await page.getByText(/Query activity incomplete/).waitFor();
  assert.deepEqual(reads.splice(0),['/metrics/totals']);
  await page.click('#query-activity summary');
  responses['/metrics/totals']={};
  responses['/metrics/query']={metrics:[1,48].map(hours=>({timestamp:new Date(stamp-hours*3600000).toISOString(),payload:{skip_reason:'sample'}}))};
  await page.click('#query-activity summary');
  await page.locator('#skip-tbody').getByText('sample').waitFor();
  assert.equal(await text('#query-activity-status'),'');
  assert.deepEqual(await page.locator('#skip-tbody .count').allTextContents(),['1','2']);
  assert.deepEqual(reads.splice(0),['/metrics/totals','/metrics/aggregate','/feedback/stats','/metrics/query']);
  await page.click('#find-memory');
  await page.locator('#pagination-info').getByText(/Showing/).waitFor();
  assert.deepEqual(reads.splice(0).sort(),['/containers','/memories']);
  responses['/memories']={memories:[{id:'memory-a',display_text:'Review the export before publishing.',type:'decision',lifecycle:'active',container_ref:workspace}],total:1};
  responses['/memory/memory-a/expand']=null;
  await page.setViewportSize({width:390,height:844});
  await page.click('#memory-browser .btn.primary');
  const memory=page.locator('.mem-row button');
  await memory.press('Enter');
  await page.locator('.detail-row').waitFor();
  await page.getByText(/Failed to load evidence/).waitFor();
  await memory.press('Enter');
  responses['/memory/memory-a/expand']={items:[{content:'東京 <img src=x> review',source_type:'user_prompt',role:'user'}]};
  await memory.press('Enter');
  await page.locator('.evidence-content').waitFor();
  assert.match(await text('.evidence-content'),/東京 <img src=x>/);
  assert.equal(await page.locator('.detail-row img').count(),0);
  assert.ok((await memory.boundingBox()).width>140,'memory summary has space beside status');
  await checkWidth();
  await memory.press('Enter');
  assert.equal(await page.locator('.detail-row').count(),0);
  await page.fill('#search-input','export');
  const memorySearch=page.waitForRequest(r=>r.url().includes('/memories?'));
  await page.clock.runFor(400);
  assert.equal(new URL((await memorySearch).url()).searchParams.get('search'),'export');
  await page.click('#clear-memory');
  assert.equal(await page.inputValue('#search-input'),'');
  await page.waitForLoadState('networkidle');
  reads.length=0;
  for(const recover of [false,true]){
    if(recover){
      responses['/status']=null;
      await page.reload();
      await page.locator('#refresh-health:enabled').waitFor();
      assert.deepEqual(reads.splice(0),health);
      responses['/status']=service;
    }
    const pending=new Promise(resolve=>{holdStatus=resolve});
    if(recover)await page.click('#refresh-health');
    else await page.reload();
    const status=await pending;
    holdStatus=null;
    await page.click('#find-memory');
    await memory.waitFor();
    await page.fill('#search-input','export');
    await page.clock.runFor(400);
    await memory.waitFor();
    await status.fulfill({json:{...service,total_memory_objects:1,derived_memory:{enabled:false}}});
    await page.locator('#refresh-health:enabled').waitFor();
    assert.ok(await page.isVisible('#search-input'),'late status must not collapse an open Memory Browser');
    assert.ok(await page.locator('#search-input:focus').count());
    assert.equal(await page.inputValue('#search-input'),'export');
    assert.deepEqual(reads.splice(0).sort(),[...health,'/containers','/memories','/memories'].sort());
  }
  evaluation=true;
  await page.addInitScript(()=>Object.defineProperty(document,'hidden',{value:true,configurable:true}));
  await page.goto('http://dashboard.test/dashboard?another#relay');
  await page.clock.runFor(90000);
  assert.deepEqual(reads,[],'a background tab defers its first snapshot');
  await hide(false);
  await page.locator('[data-rmsg="m0"]').waitFor();
  assert.deepEqual(reads.splice(0),relay);
  const report=page.waitForResponse(r=>r.url().endsWith('/effectiveness/reports'));
  await page.click('#tab-evaluation');
  await report;
  await page.clock.runFor(60000);
  assert.deepEqual(reads,['/status','/effectiveness/reports']);
  assert.deepEqual(errors, []);
  console.log('Dashboard browser journeys passed');
} finally {
  await browser.close();
}
