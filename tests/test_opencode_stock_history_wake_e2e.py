"""Production V2 plugin + real isolated Pallium HTTP; stock host page is controlled.

The companion native-host fixture, not this controlled boundary, qualifies OpenCode.
"""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from tests.test_opencode_relay_wake_e2e import _setup, _send, SCOPE


@pytest.mark.parametrize("case", [
    "success", "legacy-abort", "reload", "199", "200", "201", "unsupported", "empty", "error",
    "missing-anchor", "wrong-id", "wrong-text", "wrong-marker", "wrong-generation", "wrong-delivery",
    "missing-continuation", "oversize", "duplicate", "competing-user", "invalid-first-idle",
    "failed", "interrupted", "changed-prefix", "changed-idle", "reordered", "native-move",
    "native-revert", "native-delete", "backend-close", "terminal-close",
    "no-registration", "wrong-pid", "wrong-info-pid", "wrong-info-version", "no-auth",
    "remote-url", "url-auth", "url-path", "url-query", "redirect", "http-error",
    "registration-replaced", "native-idle-missing", "native-idle-outcome", "oversize-body",
    "native-final-move", "unknown-type", "array-url",
    "timeout", "malformed-registration", "oversize-registration", "empty-page",
    "malformed-page", "malformed-cursor", "invalid-record-id", "missing-idle",
    # Outside-page proof (anchor older than the latest full page) on measured hosts only.
    "o-success", "o-244", "o-unknown", "o-in-page", "o-exact-404", "o-exact-wrong", "o-partial",
    "o-no-idle", "o-changed", "o-revert", "o-duplicate", "o-250", "o-250-in-page", "o-unknown-251",
])
def test_compacted_admitted_wake_uses_exact_stock_page(client, tmp_path, case):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    subprocess.run(["git", "init", "-q", str(workspace)], check=True)
    subprocess.run(["git", "-C", str(workspace), "remote", "add", "origin",
                    "https://example.test/team/relay.git"], check=True)
    base = _setup(client, session="ses_history_wake", location=str(workspace), enroll=False)
    sent = _send(client, base, "HISTORY_PAYLOAD_שלום_界").json()
    calls = []
    host = {"pid": None, "page": {"data": [], "cursor": {"previous": None, "next": None}}, "exact": None}
    version = {"o-244": "2.4.4", "o-unknown": "2.4.5", "o-250": "2.5.0", "o-250-in-page": "2.5.0",
               "o-unknown-251": "2.5.1"}.get(case, "2.4.6" if case.startswith("o-") else "2.4.3")
    positive = case in ("success", "legacy-abort", "199", "200", "failed", "interrupted", "backend-close",
                        "terminal-close", "o-success", "o-244", "o-in-page", "o-250", "o-250-in-page")

    class HTTP(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def forward(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            body = json.loads(raw) if raw else None
            if self.path == "/fixture/pid":
                host["pid"] = body["pid"]
                value, status = {}, 200
            elif self.path == "/fixture/history":
                host["page"] = body
                value, status = {}, 200
            elif self.path == "/fixture/exact":
                host["exact"] = body
                value, status = {}, 200
            elif self.path.startswith("/api/"):
                expected = "Basic " + base64.b64encode(b"opencode:isolated-auth").decode()
                assert self.headers.get("Authorization") == expected
                if case == "timeout":
                    time.sleep(2.25)
                if case == "redirect":
                    self.send_response(302)
                    self.send_header("Location", "/fixture/redirect-must-not-arrive")
                    self.end_headers()
                    return
                value, status = ({"pid": host["pid"] + int(case == "wrong-info-pid"),
                                  "version": "wrong" if case == "wrong-info-version" else version}, 200) \
                    if self.path == "/api/info" else (host["page"], 500 if case == "http-error" else 200)
                if "/message/" in self.path:
                    value, status = ({"data": host["exact"]}, 200) if host["exact"] else ({}, 404)
                if case == "oversize-body" and "/message?" in self.path:
                    value = {"oversize": "x" * (4 * 1024 * 1024)}
            else:
                value = status = None
            if status is not None:
                payload = b"{broken" if case == "malformed-page" and "/message?" in self.path else json.dumps(value).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                try:
                    self.wfile.write(payload)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass
                return
            if self.path == "/fixture/close":
                response = client.post("/relay/sessions/close", json={
                    "runtime": "opencode", "session_ref": base["session_ref"], **SCOPE})
            else:
                if case == "terminal-close" and body and body.get("operation") == "terminal":
                    closed = client.post("/relay/sessions/close", json={
                        "runtime": "opencode", "session_ref": base["session_ref"], **SCOPE})
                    calls.append({"path": "/fixture/close", "body": None, "status": closed.status_code})
                response = client.request(self.command, self.path, content=raw or None,
                                          headers={"Content-Type": "application/json"})
            calls.append({"path": self.path, "body": body, "status": response.status_code})
            payload = response.content
            self.send_response(response.status_code)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_GET = do_POST = forward

    server = ThreadingHTTPServer(("127.0.0.1", 0), HTTP)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    program = tmp_path / "history.mjs"
    program.write_text(r"""import assert from 'node:assert/strict';
import {writeFileSync,mkdirSync} from 'node:fs';
import path from 'node:path';
import childProcess from 'node:child_process';
import {syncBuiltinESMExports} from 'node:module';
const originalSpawn=childProcess.spawn;
childProcess.spawn=(command,args,options)=>{
 assert.equal(command,'git','no CLI discovery or service autostart');
 return originalSpawn(command,args,options);
};
for(const name of ['exec','execFile','spawnSync','execSync','execFileSync']){
 childProcess[name]=()=>assert.fail('no CLI discovery or service autostart');
}
syncBuiltinESMExports();
const mode=process.env.HISTORY_CASE,cwd=process.env.HISTORY_DIRECTORY,id='ses_history_wake';
if(mode==='legacy-abort')Object.defineProperty(AbortSignal,'any',{value:undefined});
const origin='http://localhost:'+process.env.PALLIUM_PORT, hooks={},native=[],prompts=[],logs=[];
let tick,cleanup,compacted=false,historyReads=0,waits=0,exactReads=0;
let corroborations=0;
globalThis.setInterval=fn=>{tick=fn;return{unref(){}}};
globalThis.clearInterval=()=>{};
const turn=()=>new Promise(resolve=>setImmediate(resolve));
const until=async check=>{const end=Date.now()+10000;while(!check()){
 assert.ok(Date.now()<end,JSON.stringify(logs));await new Promise(r=>setTimeout(r,5));}await turn();};
const calls=[],originalFetch=globalThis.fetch;
globalThis.fetch=async(input,options)=>{
 const url=new URL(input?.url??input);
 assert.ok([origin,origin.replace('localhost','127.0.0.1')].includes(url.origin));
 if(url.pathname.endsWith('/message')){
  assert.equal(url.search,'?limit=200&order=desc');
  await publishHistory();
 }
 if(url.pathname.includes('/message/')){
  assert.equal(decodeURIComponent(url.pathname.split('/message/')[1]),native[0].id);
  exactReads++;
  const exact=mode==='o-exact-404'?null:structuredClone(native[0]);
  if(mode==='o-exact-wrong')exact.metadata.generation++;
  await originalFetch(origin+'/fixture/exact',{method:'POST',body:JSON.stringify(exact)});
 }
 const response=await originalFetch(input,options);
 calls.push({body:options?.body?JSON.parse(options.body):null,status:response.status});
 return response;
};
const terminals=()=>calls.filter(c=>c.body?.operation==='terminal'&&c.status===200);
const nativeGet=async()=>({id:mode==='native-delete'&&historyReads?'ses_other':id,
 location:{directory:(mode==='native-move'&&historyReads||mode==='native-final-move'&&historyReads>=2)?cwd+'/moved':cwd},
 revert:(mode==='native-revert'||mode==='o-revert')&&historyReads?{}:null});
const history=async args=>{
 historyReads++;
 if(mode==='error')throw Error('isolated range error');
 const anchor=structuredClone(native[0]);
 let data=structuredClone(native.slice(1));
 if(mode==='empty')data=[];
 if(mode==='missing-anchor')return{data:[...data].reverse(),cursor:{previous:'p',next:'n'}};
 if(mode==='wrong-id')anchor.id='msg_wrong';
 if(mode==='wrong-text')anchor.text='wrong';
 if(mode==='wrong-marker')anchor.metadata.pallium_relay_wake=false;
 if(mode==='wrong-generation')anchor.metadata.generation++;
 if(mode==='wrong-delivery')anchor.metadata.delivery_id='relay-delivery-'+'0'.repeat(32);
 if(mode==='duplicate')data.unshift({...data[0]});
 if(mode==='competing-user')data.unshift({type:'user',id:'msg_competitor',text:'ordinary'});
 if(mode==='invalid-first-idle')data.unshift({type:'idle',id:'msg_invalid',outcome:'unknown'});
 if(mode==='changed-prefix'&&historyReads%2===0)data[0].text='changed';
 if(mode==='changed-idle'&&historyReads%2===0)data.at(-1).id='msg_other_idle';
 if(mode==='reordered'&&historyReads%2===0)data.reverse();
 if(mode==='unknown-type')data[0].type='unknown';
 if(mode==='invalid-record-id')data[0].id='invalid';
 if(mode==='missing-idle')data=data.filter(row=>row.type!=='idle');
 // Keep the page full (anchor still outside it) while it holds no idle.
 if(mode==='o-no-idle')data=data.map(row=>row.type==='idle'?{type:'synthetic',id:row.id,text:'no idle'}:row);
 if(mode==='o-changed'&&historyReads>=4)data.at(-1).id='msg_other_idle';
 if(mode==='o-duplicate')data[0]={...data[1]};
 if(mode==='o-partial')return{data:[anchor,...data].reverse().slice(0,199),cursor:{previous:'p',next:'n'}};
 if(mode==='empty-page')return{data:[],cursor:{previous:null,next:null}};
 if(mode==='backend-close'&&historyReads===1)await fetch(origin+'/fixture/close',{method:'POST'});
 if(mode==='oversize')return{data:Array.from({length:201},(_,n)=>({type:'synthetic',id:'msg_over_'+n})),cursor:{previous:'p',next:'n'}};
 return{data:[anchor,...data].reverse().slice(0,200),
  cursor:mode==='missing-continuation'?{}:{previous:mode==='malformed-cursor'?42:'p',next:'n'}};
};
const serviceFile=path.join(process.env.XDG_STATE_HOME,'opencode','service.json');
mkdirSync(path.dirname(serviceFile),{recursive:true});
const service={id:'isolated-registration',pid:mode==='wrong-pid'?process.pid+1:process.pid,
 version:mode==='unsupported'?'2.4.2':process.env.HISTORY_VERSION,url:origin.replace('localhost','127.0.0.1'),password:'isolated-auth'};
if(mode==='no-auth')delete service.password;
if(mode==='remote-url')service.url='http://192.0.2.1:12345';
if(mode==='url-auth')service.url='http://user:password@localhost:12345';
if(mode==='url-path')service.url=origin+'/other';
if(mode==='url-query')service.url=origin+'?other=1';
if(mode==='array-url')service.url=[service.url];
if(mode!=='no-registration')writeFileSync(serviceFile,JSON.stringify(service));
if(mode==='malformed-registration')writeFileSync(serviceFile,'{broken');
if(mode==='oversize-registration')writeFileSync(serviceFile,JSON.stringify({...service,padding:'x'.repeat(17000)}));
await originalFetch(origin+'/fixture/pid',{method:'POST',body:JSON.stringify({pid:process.pid})});
const publishHistory=async()=>{
 const page=await history();
 await originalFetch(origin+'/fixture/history',{method:'POST',body:JSON.stringify(page)});
 if(mode==='registration-replaced')writeFileSync(serviceFile,JSON.stringify({...service,id:'replacement'}));
};
const session={
 hook:async(name,fn)=>{hooks[name]=fn;return{dispose(){}}},
 get:nativeGet,context:async()=>{
  if(!compacted)return native;
  const result=native.slice(1).map(row=>({...row}));
  if(mode==='native-idle-missing')return result.filter(row=>row.type!=='idle');
  if(mode==='native-idle-outcome'&&++corroborations>1)result.at(-1).outcome='failed';
  return result;
 },
 prompt:async args=>{
  prompts.push(args);assert.equal(prompts.length,1,'failed proof must never replay');
  native.push({type:'user',id:args.id,text:args.text,metadata:args.metadata});
  await hooks.prompt({sessionID:id,messageID:args.id,prompt:{text:args.text},metadata:args.metadata});
  const user={id:args.id,role:'user',content:[{type:'text',text:args.text}],metadata:args.metadata};
  await hooks.context({sessionID:id,messages:[user]});
  assert.match(user.content.at(-1).text,/HISTORY_PAYLOAD_שלום_界/);
  return{id:args.id};
 },
 wait:async()=>{
  waits++;
  if(compacted)return;
  const length=['199','200','201'].includes(mode)?Number(mode)-1:mode.startsWith('o-')&&!mode.endsWith('in-page')?200:3;
  for(let n=0;n<length-1;n++)native.push({type:'synthetic',id:'msg_range_'+n,text:'界_'+n});
  native.push({type:'idle',id:'msg_terminal_history',outcome:['failed','interrupted'].includes(mode)?mode:'succeeded'});
  compacted=true;
 },interrupt:async()=>assert.fail('no interrupt'),
};
const ctx={location:{directory:cwd},app:{log:entry=>logs.push(entry.message)},session,
 event:{subscribe:async function*({signal}){if(!signal.aborted)await new Promise(resolve=>signal.addEventListener('abort',resolve,{once:true}))}}};
try{
 const {default:production}=await import(process.env.HISTORY_PLUGIN);
 cleanup=await production.setup(ctx);
 await until(()=>calls.some(c=>c.body?.operation==='enroll'&&c.status===200));
 // A fetch response can be visible before the plugin consumes its hint body.
 await until(()=>calls.some(c=>c.body?.wait_token&&c.status===200));
 await until(()=>{tick();return compacted});
 await until(()=>calls.some(c=>c.body?.operation==='admitted'&&c.status===200));
 await until(()=>logs.some(l=>l.includes('wake deferred'))||waits>0);
 // Reload during a granted, unsettled wake: no handoff; the successor's enrollment is deferred.
 if(mode==='reload'){await cleanup();cleanup=await production.setup(ctx);
  await until(()=>calls.some(c=>c.body?.operation==='enroll'&&c.status===409));}
 // Close during a granted, unsettled wake is deferred, so the wake still settles.
 const positive=process.env.HISTORY_POSITIVE==='1';
 // Explicit ticks run actual plugin polls; no ordinary prompt or receipt mutation.
 for(let n=0;n<4&&!terminals().length;n++){
  tick();await new Promise(resolve=>setTimeout(resolve,50));
 }
 if(mode==='timeout')await until(()=>logs.some(line=>line.includes('stock history proof unavailable')));
 if(mode==='registration-replaced'){
  const refusals=()=>logs.filter(line=>line.includes('stock history proof unavailable')).length;
  await until(()=>{tick();return refusals()>=2||terminals().length>0});
  assert.equal(historyReads,1,'later polls must refuse the replacement before reading history');
 }
 if(positive)await until(()=>terminals().length===1);
 else assert.equal(terminals().length,0,JSON.stringify(calls));
 assert.equal(prompts.length,1);
 assert.equal(calls.filter(c=>c.body?.delivery_id&&c.body?.claim_token).length,1,'one public ACK');
 writeFileSync(process.env.HISTORY_REPORT,JSON.stringify({historyReads,exactReads,waits,prompts,terminals:terminals(),logs}));
}finally{await cleanup?.()}
""", encoding="utf-8")
    root = Path(__file__).resolve().parents[1]
    env = {key: value for key, value in os.environ.items()
           if key.upper() in {"PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC"}}
    for key in ("HOME", "USERPROFILE", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME",
                "XDG_STATE_HOME", "TEMP", "TMP"):
        directory = tmp_path / key.lower()
        directory.mkdir()
        env[key] = str(directory)
    env.update(PALLIUM_PORT=str(server.server_port), HISTORY_CASE=case, HISTORY_DIRECTORY=str(workspace),
               HISTORY_PLUGIN=(root / "integrations/opencode/.opencode/plugins/pallium-v2.mjs").as_uri(),
               HISTORY_REPORT=str(tmp_path / "report.json"), HISTORY_VERSION=version,
               HISTORY_POSITIVE=str(int(positive)))
    try:
        result = subprocess.run([shutil.which("node") or "node", str(program)], cwd=workspace, env=env,
                                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        (tmp_path / "caller.log").write_text(result.stdout + result.stderr, encoding="utf-8")
        assert result.returncode == 0, result.stdout + result.stderr
        assert not any(row["path"] == "/fixture/redirect-must-not-arrive" for row in calls)
        delivered, = client.get("/relay/messages/" + sent["message_id"], params=SCOPE).json()["deliveries"]
        assert (delivered["state"], delivered["attempts"]) == ("delivered", 1)
        terminals = [row for row in calls if (row["body"] or {}).get("operation") == "terminal" and row["status"] == 200]
        assert len(terminals) == int(positive)
        report = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
        if case in ("o-success", "o-244", "o-250"):
            assert report["exactReads"] == 2, report  # Exact read before the page, in both proofs.
        elif case == "o-no-idle":
            assert report["exactReads"] >= 1, report  # Reached the outside-page guard, which holds.
        elif not case.startswith("o-"):
            assert report["exactReads"] == 0, report  # In-page and 2.4.3 behavior never read outside the page.
        if case in ("backend-close", "terminal-close"):
            closes = [row for row in calls if row["path"] == "/fixture/close"]
            assert closes and all(row["status"] == 409 for row in closes)
        if terminals:
            assert terminals[0]["body"]["terminal_message_id"] == "msg_terminal_history"
    finally:
        server.shutdown()
        thread.join(timeout=10)
        server.server_close()
        assert not thread.is_alive()
