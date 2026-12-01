#include <Arduino.h>
#include <ArduinoJson.h>
#include <atomic>
#include <cstring>
#include "esp_http_client.h"
#include "esp_http_server.h"
#include "esp_random.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "lwip/sockets.h"
#include "portal_setup.h"
#include "radio.h"

static std::atomic<bool> active{false};
static std::atomic<bool> dns_running{false};
static httpd_handle_t server;
static TaskHandle_t dns_task_handle;
static int dns_socket = -1;
static PortalCallbacks handlers;
static char ap_password[9];

static const char PORTAL_HTML[] = R"HTML(<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="color-scheme" content="light dark">
<title>Slate Setup</title>
<style>
:root{--ink:#000;--soft:#1a1a1a;--muted:#596069;--rule:#e6e6e6;--line:rgba(0,0,0,.12);--tile:#f2f2f2;--hover:#e9e9e9;--page:#fff;--accent:#fe432a;--danger:#c92a14;--good:#1f9d55;--off:#c4c4c4;color-scheme:light dark;font-family:-apple-system,BlinkMacSystemFont,'Helvetica Neue',Arial,sans-serif;font-size:16px;line-height:1.375;color:var(--ink);background:var(--page)}
@media(prefers-color-scheme:dark){:root{--ink:#fff;--soft:#e5e5e5;--muted:#9aa0a6;--rule:#242424;--line:rgba(255,255,255,.16);--tile:#161616;--hover:#202020;--page:#0a0a0a;--accent:#ff563f;--danger:#ff7360;--good:#2ec26b;--off:#525252}}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;padding:env(safe-area-inset-top) max(20px,env(safe-area-inset-right)) calc(56px + env(safe-area-inset-bottom)) max(20px,env(safe-area-inset-left))}
main{max-width:34rem;margin:0 auto}
header{display:flex;align-items:center;justify-content:space-between;padding:18px 0 14px;border-bottom:1px solid var(--rule);margin-bottom:32px;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:13px;letter-spacing:.05em;text-transform:uppercase;color:var(--soft)}
.status{display:inline-flex;align-items:center;gap:.6rem;margin:0 0 1rem;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:13px;letter-spacing:.05em;text-transform:uppercase;color:var(--soft)}
.dot{width:8px;height:8px;border-radius:50%;background:var(--ink);flex:none}
.dot.w{background:var(--accent)}.dot.g{background:var(--good)}.dot.b{background:var(--danger)}.dot.o{background:var(--off)}
h1{margin:0 0 .9rem;font-size:32px;line-height:1.08;font-weight:600;letter-spacing:-.03em}
p{margin:0 0 1rem;font-size:17px;line-height:1.35;color:var(--ink)}
p.q{color:var(--muted)}
.err{color:var(--danger);font-size:15px}
.tiles{display:grid;gap:6px;margin:1.25rem 0 0;padding:0;list-style:none}
.tile{display:flex;align-items:center;gap:.85rem;width:100%;min-height:58px;padding:10px 18px;border:0;border-radius:22px;background:var(--tile);color:var(--ink);font:inherit;text-align:left;cursor:pointer}
.tile:hover{background:var(--hover)}
.grow{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.meta{color:var(--muted);font-size:14px;white-space:nowrap}
.open{border-radius:22px;background:var(--tile)}
.open>.tile{background:none}
.body{padding:0 18px 18px}
label{display:block;margin:.85rem 0 .35rem;color:var(--muted);font-size:14px}
input{font:inherit;width:100%;min-height:48px;padding:0 16px;color:var(--ink);background:var(--page);border:1px solid var(--line);border-radius:9999px}
input:focus{outline:2px solid var(--ink);outline-offset:1px}
.fld{position:relative}.fld input{padding-right:76px}
.fld button{position:absolute;right:4px;top:50%;transform:translateY(-50%);min-height:44px;min-width:44px;padding:0 14px;border:0;border-radius:9999px;background:none;color:var(--muted);font:inherit;cursor:pointer}
.pill{display:inline-flex;align-items:center;justify-content:center;min-height:44px;padding:10px 18px;border-radius:9999px;border:1px solid var(--line);background:var(--page);color:var(--ink);font:inherit;font-weight:500;cursor:pointer}
.pill.s{background:var(--ink);color:var(--page);border-color:var(--ink)}
.pill:disabled{opacity:.38;cursor:default}
.txt{background:none;border:0;min-height:44px;padding:8px 4px;font:inherit;color:var(--muted);text-decoration:underline;text-underline-offset:4px;cursor:pointer}
.acts{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-top:1.1rem}
.note{padding:14px 18px;border-radius:20px;background:var(--tile);margin:0 0 1rem;font-size:15px}
.open .note{background:var(--page)}
.note.bad strong{color:var(--danger)}
.sig{display:inline-flex;align-items:flex-end;gap:2px;height:14px}
.sig i{width:3px;border-radius:1px;background:var(--line)}.sig i.on{background:var(--ink)}
.tabs{display:inline-flex;flex-wrap:wrap;gap:2px;padding:3px;border:1px solid var(--line);border-radius:9999px;margin:.6rem 0;background:var(--page)}
.tabs button{min-height:40px;padding:0 14px;border:0;border-radius:9999px;background:none;color:var(--muted);font:inherit;font-size:14px;cursor:pointer}
.tabs button[aria-selected="true"]{background:var(--ink);color:var(--page)}
.steps{display:grid;gap:6px;list-style:none;padding:0;margin:1rem 0}
.steps li{display:flex;align-items:center;gap:.85rem;min-height:52px;padding:0 18px;border-radius:20px;background:var(--tile);color:var(--muted)}
.steps li.now,.steps li.done{color:var(--ink)}
.steps li.now .dot{background:var(--accent)}.steps li.done .dot{background:var(--good)}
</style>
</head>
<body>
<main>
<header><span id="hdr">Slate</span><span id="mac"></span></header>
<div id="app"></div>
</main>
<script>
const el=id=>document.getElementById(id),app=el('app');
let info=null,nets=[],opened='',bundle='',lastFail=null,pollTimer=null,chosenName='',otherKind='personal',phoneTab=/Android/.test(navigator.userAgent)?'android':'iphone';
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const bars=r=>r>=-55?4:r>=-65?3:r>=-75?2:r>=-85?1:0;
const sig=r=>'<span class="sig">'+[5,8,11,14].map((h,i)=>`<i class="${i<bars(r)?'on':''}" style="height:${h}px"></i>`).join('')+'</span>';
const failText={wrong_password:'The password did not work. Check it and try again.',not_found:'Slate cannot see that network. Slate uses 2.4 GHz Wi-Fi.',rejected:'The network turned down that username and password.',weak_signal:'The signal is too weak where Slate is.',no_address:'Slate joined, but the network never gave it an address.',timeout:'Slate could not finish joining in time.'};
async function load(){
  app.innerHTML='<p class="status"><span class="dot w"></span><span>Connecting</span></p><h1>Reading Slate</h1><p class="q">Looking for nearby Wi-Fi networks.</p>';
  try{
    info=await(await fetch('/api/info')).json();
    el('hdr').textContent=info.name||'Slate';
    el('mac').textContent=info.mac||'';
    await scan();
  }catch(e){
    app.innerHTML='<p class="status"><span class="dot b"></span><span>Error</span></p><h1>Could not reach Slate</h1><p class="err">'+esc(e.message)+'</p><div class="acts"><button class="pill s" type="button" onclick="load()">Try again</button></div>';
  }
}
async function scan(){
  app.innerHTML='<p class="status"><span class="dot w"></span><span>Wi-Fi</span></p><h1>Looking for networks</h1><p class="q">'+(info?esc(info.name):'Slate')+' is scanning 2.4 GHz Wi-Fi.</p>';
  const res=await(await fetch('/api/scan')).json();
  nets=res.networks||[];
  renderList();
}
function renderList(){
  const needCode=info&&!info.linked;
  let html='<p class="status"><span class="dot"></span><span>Wi-Fi</span></p><h1>Choose Slate’s Wi-Fi</h1>';
  html+='<p class="q">'+(info?esc(info.name):'Slate')+' found these networks.</p>';
  if(needCode){
    html+='<div class="note"><label for="bundle" style="margin-top:0">Setup code from the Slate app</label><input id="bundle" value="'+esc(bundle)+'" placeholder="Paste your setup code" autocomplete="off" spellcheck="false" oninput="bundle=this.value.trim()"></div>';
  }
  if(lastFail&&lastFail.global){
    html+='<div class="note bad" role="alert"><p><strong>'+esc(lastFail.title)+'</strong> '+esc(lastFail.body)+'</p></div>';
  }
  html+='<ul class="tiles">';
  if(!nets.length)html+='<li><p class="q">No 2.4 GHz networks found. Move Slate closer to your router.</p></li>';
  for(const n of nets){
    const key=n.name+'|'+n.security,exp=opened===key;
    const meta=n.security==='open'?'Open':n.security==='enterprise'?'Work or school':'';
    html+='<li class="'+(exp?'open':'')+'"><button type="button" class="tile" aria-expanded="'+exp+'" onclick="toggle(\''+encodeURIComponent(key)+'\')">'+sig(n.rssi)+'<span class="grow">'+esc(n.name)+'</span><span class="meta">'+esc(meta)+'</span></button>';
    if(exp)html+=formHtml(n.name,n.security);
    html+='</li>';
  }
  const hsOpen=opened==='__hotspot__';
  html+='<li class="'+(hsOpen?'open':'')+'"><button type="button" class="tile" aria-expanded="'+hsOpen+'" onclick="toggle(\'__hotspot__\')"><span class="grow">Use your phone’s hotspot</span></button>';
  if(hsOpen)html+=hotspotHtml();
  html+='</li>';
  const otherOpen=opened==='__other__';
  html+='<li class="'+(otherOpen?'open':'')+'"><button type="button" class="tile" aria-expanded="'+otherOpen+'" onclick="toggle(\'__other__\')"><span class="grow">Other network</span></button>';
  if(otherOpen)html+=otherHtml();
  html+='</li></ul><div class="acts"><button type="button" class="txt" onclick="scan()">Scan again</button></div>';
  app.innerHTML=html;
}
function toggle(k){k=decodeURIComponent(k);opened=opened===k?'':k;renderList();}
function hotspotHtml(){
  const ip=phoneTab==='iphone';
  return '<div class="body"><div class="tabs" role="tablist"><button type="button" role="tab" aria-selected="'+ip+'" onclick="phoneTab=\'iphone\';renderList()">iPhone</button><button type="button" role="tab" aria-selected="'+(!ip)+'" onclick="phoneTab=\'android\';renderList()">Android</button></div>'+(ip?'<ol style="margin:0;padding-left:1.25rem;font-size:15px;line-height:1.45"><li>Open <strong>Settings</strong>, then <strong>Personal Hotspot</strong>.</li><li>Turn on <strong>Allow Others to Join</strong> and <strong>Maximize Compatibility</strong>. Slate needs 2.4 GHz.</li><li>Stay on that screen, then scan again here.</li></ol>':'<ol style="margin:0;padding-left:1.25rem;font-size:15px;line-height:1.45"><li>Open <strong>Settings</strong>, then <strong>Hotspot &amp; tethering</strong>.</li><li>Set <strong>AP band</strong> to <strong>2.4 GHz</strong> and security to <strong>WPA2</strong>, then turn it on.</li><li>Scan again here and pick the hotspot name.</li></ol>')+'<div class="acts"><button type="button" class="pill" onclick="opened=\'\';scan()">Scan again</button></div></div>';
}
function formHtml(name,sec){
  let h='<div class="body">';
  if(lastFail&&lastFail.name===name)h+='<div class="note bad" role="alert"><p><strong>'+esc(lastFail.title)+'</strong> '+esc(lastFail.body)+'</p></div>';
  if(sec==='open'){
    h+='<div class="acts"><button type="button" class="pill s" onclick="submitJoin(\''+encodeURIComponent(name)+'\',\'open\')">Join '+esc(name)+'</button></div></div>';
    return h;
  }
  h+='<form onsubmit="event.preventDefault();submitJoin(\''+encodeURIComponent(name)+'\',\''+esc(sec)+'\')">';
  if(sec==='enterprise'){
    h+='<label for="id">Username</label><input id="id" placeholder="name@school.edu" autocomplete="username" spellcheck="false">';
    h+='<label for="pw">Password</label><div class="fld"><input id="pw" type="password" autocomplete="current-password"><button type="button" aria-pressed="false" aria-label="Show password" onclick="vis(this)">Show</button></div>';
    h+='<label for="an">Outer identity (optional)</label><input id="an" placeholder="anonymous@school.edu" spellcheck="false">';
    h+='<label for="dm">Server name (optional)</label><input id="dm" placeholder="radius.school.edu" spellcheck="false">';
    h+='<label for="ca">CA certificate PEM (optional)</label><input id="ca" type="file" accept=".pem,.crt,.cer">';
  }else{
    h+='<label for="pw">Password</label><div class="fld"><input id="pw" type="password" autocomplete="current-password" oninput="pwHint(this)"><button type="button" aria-pressed="false" aria-label="Show password" onclick="vis(this)">Show</button></div><p id="pwh" class="q" style="font-size:13px;margin:.4rem 0 0;display:none">Wi-Fi passwords are at least 8 characters.</p>';
  }
  h+='<div class="acts"><button type="submit" class="pill s">Join '+esc(name)+'</button></div></form></div>';
  return h;
}
function otherHtml(){
  let h='<div class="body"><form onsubmit="event.preventDefault();submitOther()"><label for="oname">Network name</label><input id="oname" spellcheck="false"><div class="tabs" role="tablist"><button type="button" role="tab" aria-selected="'+(otherKind==='personal')+'" onclick="otherKind=\'personal\';renderList()">Password</button><button type="button" role="tab" aria-selected="'+(otherKind==='enterprise')+'" onclick="otherKind=\'enterprise\';renderList()">Work or school</button><button type="button" role="tab" aria-selected="'+(otherKind==='open')+'" onclick="otherKind=\'open\';renderList()">None</button></div>';
  if(otherKind==='enterprise'){
    h+='<label for="oid">Username</label><input id="oid" placeholder="name@school.edu" spellcheck="false"><label for="opw">Password</label><div class="fld"><input id="opw" type="password"><button type="button" aria-pressed="false" aria-label="Show password" onclick="vis(this)">Show</button></div><label for="oan">Outer identity (optional)</label><input id="oan" spellcheck="false"><label for="odm">Server name (optional)</label><input id="odm" spellcheck="false"><label for="oca">CA certificate PEM (optional)</label><input id="oca" type="file" accept=".pem,.crt,.cer">';
  }else if(otherKind==='personal'){
    h+='<label for="opw">Password</label><div class="fld"><input id="opw" type="password" oninput="pwHint(this)"><button type="button" aria-pressed="false" aria-label="Show password" onclick="vis(this)">Show</button></div><p id="pwh" class="q" style="font-size:13px;margin:.4rem 0 0;display:none">Wi-Fi passwords are at least 8 characters.</p>';
  }
  h+='<div class="acts"><button type="submit" class="pill s">Join network</button></div></form></div>';
  return h;
}
function pwHint(i){const h=el('pwh');if(h)h.style.display=(i.value.length>0&&i.value.length<8)?'block':'none';}
function vis(b){const i=b.previousElementSibling,show=i.type==='password';i.type=show?'text':'password';b.textContent=show?'Hide':'Show';b.setAttribute('aria-pressed',String(show));b.setAttribute('aria-label',show?'Hide password':'Show password');}
async function submitOther(){
  const name=(el('oname')?.value||'').trim();
  if(!name)return;
  const payload={ssid:name,password:otherKind==='open'?'':(el('opw')?.value||'')};
  if(otherKind==='enterprise'){
    payload.identity=(el('oid')?.value||'').trim();
    payload.anonymous=(el('oan')?.value||'').trim();
    payload.domain=(el('odm')?.value||'').trim();
    const f=el('oca')?.files?.[0];
    if(f)payload.ca=await f.text();
  }
  await sendJoin(payload);
}
async function submitJoin(encName,sec){
  const name=decodeURIComponent(encName);
  const payload={ssid:name,password:sec==='open'?'':(el('pw')?.value||'')};
  if(sec==='enterprise'){
    payload.identity=(el('id')?.value||'').trim();
    payload.anonymous=(el('an')?.value||'').trim();
    payload.domain=(el('dm')?.value||'').trim();
    const f=el('ca')?.files?.[0];
    if(f)payload.ca=await f.text();
  }
  await sendJoin(payload);
}
async function sendJoin(payload){
  const needCode=info&&!info.linked;
  if(needCode){
    if(!bundle){lastFail={global:true,title:'Paste your setup code first.',body:'Copy it from the Slate app before joining.'};renderList();return;}
    payload.bundle=bundle;
  }
  chosenName=payload.ssid;
  lastFail=null;
  renderProgress('joining');
  const res=await fetch('/api/join',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
  const data=await res.json();
  if(!res.ok){lastFail={name:chosenName,global:!opened,title:'Slate could not use those settings.',body:data.error||'Try again.'};renderList();return;}
  poll();
}
function renderProgress(st){
  const s1=st==='joining'?'now':'done';
  const s2=st==='joined'?'now':(st==='claiming'||st==='online'||st==='done'||st==='needs_replace')?'done':'';
  const s3=st==='claiming'?'now':(st==='done'||st==='needs_replace')?'done':'';
  app.innerHTML='<p class="status"><span class="dot w"></span><span>Connecting</span></p><h1>Connecting to '+esc(chosenName)+'</h1><p class="q">This takes up to a minute.</p><ul class="steps"><li class="'+s1+'"><span class="dot"></span>Joining '+esc(chosenName)+'</li><li class="'+s2+'"><span class="dot"></span>Checking the internet</li>'+(info&&!info.linked?'<li class="'+s3+'"><span class="dot"></span>Linking to your account</li>':'')+'</ul>';
}
async function poll(){
  clearTimeout(pollTimer);
  try{
    const s=await(await fetch('/api/status')).json();
    if(s.state==='joining'||s.state==='joined'||s.state==='claiming'){renderProgress(s.state);pollTimer=setTimeout(poll,700);return;}
    if(s.state==='done'||s.state==='online'){
      app.innerHTML='<p class="status"><span class="dot g"></span><span>Connected</span></p><h1>Return to the Slate app</h1><p class="q">'+(info?esc(info.name):'Slate')+' joined '+esc(chosenName)+' and is coming online now. Switch back to the Slate app to finish.</p>';
      return;
    }
    if(s.state==='needs_replace'){
      app.innerHTML='<p class="status"><span class="dot w"></span><span>Confirm in Slate</span></p><h1>Confirm relink in the Slate app</h1><p class="q">This Slate is already on your account. Switch back to the Slate app and tap Link it again.</p>';
      return;
    }
    if(s.state==='error_portal'){
      app.innerHTML='<p class="status"><span class="dot b"></span><span>Sign-in page</span></p><h1>'+esc(chosenName)+' needs a sign-in page</h1><p class="q">It wants a web sign-in first, and Slate has no browser.</p>'+(info&&info.mac?'<p class="q">Wi-Fi address: '+esc(info.mac)+'</p>':'')+'<div class="acts"><button type="button" class="pill s" onclick="renderList()">Pick another network</button></div>';
      return;
    }
    if(s.state==='error_internet'){
      app.innerHTML='<p class="status"><span class="dot b"></span><span>No internet</span></p><h1>'+esc(chosenName)+' has no internet</h1><p class="q">Slate joined it, but nothing gets through. Pick another network.</p><div class="acts"><button type="button" class="pill s" onclick="renderList()">Pick another network</button></div>';
      return;
    }
    if(s.state==='error_claim'){
      lastFail={global:true,title:'Could not link to your account.',body:s.detail||'Check your setup code and try again.'};
      renderList();return;
    }
    if(s.state==='error_join'){
      lastFail={name:chosenName,title:'Could not join '+chosenName+'.',body:failText[s.detail]||s.detail||'Try again.'};
      renderList();return;
    }
    pollTimer=setTimeout(poll,700);
  }catch(_){
    app.innerHTML='<p class="status"><span class="dot g"></span><span>Finishing</span></p><h1>Return to the Slate app</h1><p class="q">Slate closed its setup Wi-Fi to connect. Switch back to the Slate app.</p>';
  }
}
load();
</script>
</body>
</html>)HTML";

static bool host_allowed(httpd_req_t* req) {
  char host[64] = {};
  if (httpd_req_get_hdr_value_str(req, "Host", host, sizeof(host)) != ESP_OK) return false;
  char* colon = strchr(host, ':');
  if (colon) *colon = 0;
  if (!strcmp(host, "192.168.4.1") || !strcmp(host, "slate.local")) return true;
  if (RADIO_SIMULATED && (!strcmp(host, "127.0.0.1") || !strcmp(host, "localhost"))) return true;
  return false;
}

static esp_err_t send_json(httpd_req_t* req, const char* status, const String& body) {
  httpd_resp_set_status(req, status);
  httpd_resp_set_type(req, "application/json");
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
  return httpd_resp_send(req, body.c_str(), body.length());
}

static esp_err_t handle_root(httpd_req_t* req) {
  if (!host_allowed(req)) {
    httpd_resp_set_status(req, "302 Found");
    httpd_resp_set_hdr(req, "Location", "http://192.168.4.1/");
    return httpd_resp_send(req, "", 0);
  }
  httpd_resp_set_type(req, "text/html; charset=utf-8");
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
  return httpd_resp_send(req, PORTAL_HTML, sizeof(PORTAL_HTML) - 1);
}

static esp_err_t handle_info(httpd_req_t* req) {
  if (!host_allowed(req)) return httpd_resp_send_err(req, HTTPD_403_FORBIDDEN, "Forbidden host");
  PortalInfo info{};
  if (handlers.info) handlers.info(info);
  JsonDocument doc;
  doc["name"] = info.name;
  doc["mac"] = info.mac;
  doc["hardware_id"] = info.hardware_id;
  doc["linked"] = info.linked;
  doc["net"] = info.online ? "up" : "down";
  doc["ssid"] = info.ssid;
  String out;
  serializeJson(doc, out);
  return send_json(req, "200 OK", out);
}

static esp_err_t handle_scan(httpd_req_t* req) {
  if (!host_allowed(req)) return httpd_resp_send_err(req, HTTPD_403_FORBIDDEN, "Forbidden host");
  SetupNetwork* list = static_cast<SetupNetwork*>(calloc(SETUP_SCAN_MAX, sizeof(SetupNetwork)));
  if (!list) return send_json(req, "500 Internal Server Error", "{\"error\":\"no memory\"}");
  int count = handlers.scan ? handlers.scan(list, SETUP_SCAN_MAX) : -1;
  if (count < 0) {
    free(list);
    return send_json(req, "503 Service Unavailable", "{\"error\":\"scan failed\"}");
  }
  JsonDocument doc;
  JsonArray array = doc["networks"].to<JsonArray>();
  for (int i = 0; i < count; ++i) {
    char name[WIFI_SSID_MAX + 1];
    memcpy(name, list[i].ssid, list[i].ssid_length);
    name[list[i].ssid_length] = 0;
    JsonObject item = array.add<JsonObject>();
    item["name"] = name;
    item["rssi"] = list[i].rssi;
    item["security"] = setup_security_name(list[i].security);
    item["channel"] = list[i].channel;
  }
  free(list);
  String out;
  serializeJson(doc, out);
  return send_json(req, "200 OK", out);
}

static esp_err_t handle_status(httpd_req_t* req) {
  if (!host_allowed(req)) return httpd_resp_send_err(req, HTTPD_403_FORBIDDEN, "Forbidden host");
  PortalStatus st{};
  if (handlers.status) handlers.status(st);
  JsonDocument doc;
  doc["state"] = st.state[0] ? st.state : "idle";
  doc["detail"] = st.detail;
  doc["ip"] = st.ip;
  String out;
  serializeJson(doc, out);
  return send_json(req, "200 OK", out);
}

static esp_err_t handle_join(httpd_req_t* req) {
  if (!host_allowed(req)) return httpd_resp_send_err(req, HTTPD_403_FORBIDDEN, "Forbidden host");
  if (req->content_len <= 0 || req->content_len > 6144) {
    return send_json(req, "400 Bad Request", "{\"error\":\"Invalid request size\"}");
  }
  char* body = static_cast<char*>(calloc(1, req->content_len + 1));
  if (!body) return send_json(req, "500 Internal Server Error", "{\"error\":\"no memory\"}");
  size_t received = 0;
  while (received < req->content_len) {
    int n = httpd_req_recv(req, body + received, req->content_len - received);
    if (n <= 0) {
      memset(body, 0, req->content_len);
      free(body);
      return send_json(req, "400 Bad Request", "{\"error\":\"Incomplete body\"}");
    }
    received += size_t(n);
  }
  JsonDocument doc;
  DeserializationError parsed = deserializeJson(doc, body, received);
  memset(body, 0, req->content_len);
  free(body);
  if (parsed) {
    return send_json(req, "400 Bad Request", "{\"error\":\"Invalid JSON\"}");
  }
  PortalJoinRequest* join = new (std::nothrow) PortalJoinRequest{};
  if (!join) return send_json(req, "500 Internal Server Error", "{\"error\":\"no memory\"}");
  strlcpy(join->ssid, doc["ssid"] | "", sizeof(join->ssid));
  strlcpy(join->password, doc["password"] | "", sizeof(join->password));
  strlcpy(join->identity, doc["identity"] | "", sizeof(join->identity));
  strlcpy(join->anonymous, doc["anonymous"] | "", sizeof(join->anonymous));
  strlcpy(join->domain, doc["domain"] | "", sizeof(join->domain));
  if (doc["ca"].is<const char*>()) join->ca = doc["ca"].as<const char*>();
  const char* bundle = doc["bundle"] | "";
  if (bundle[0]) {
    const char* hash = strchr(bundle, '#');
    if (hash && hash > bundle && hash[1]) {
      size_t origin_len = std::min<size_t>(size_t(hash - bundle), sizeof(join->origin) - 1);
      memcpy(join->origin, bundle, origin_len);
      join->origin[origin_len] = 0;
      strlcpy(join->claim_code, hash + 1, sizeof(join->claim_code));
    } else {
      strlcpy(join->claim_code, bundle, sizeof(join->claim_code));
    }
  } else {
    strlcpy(join->origin, doc["origin"] | "", sizeof(join->origin));
    strlcpy(join->claim_code, doc["claim_code"] | "", sizeof(join->claim_code));
  }
  char error[128] = {};
  bool ok = handlers.join && handlers.join(*join, error, sizeof(error));
  memset(join->password, 0, sizeof(join->password));
  memset(join->claim_code, 0, sizeof(join->claim_code));
  delete join;
  if (!ok) {
    JsonDocument reply;
    reply["error"] = error[0] ? error : "Could not start Wi-Fi join";
    String out;
    serializeJson(reply, out);
    return send_json(req, "400 Bad Request", out);
  }
  return send_json(req, "202 Accepted", "{\"ok\":true}");
}

static esp_err_t handle_redirect(httpd_req_t* req) {
  httpd_resp_set_status(req, "302 Found");
  httpd_resp_set_hdr(req, "Location", RADIO_SIMULATED ? "/" : "http://192.168.4.1/");
  return httpd_resp_send(req, "", 0);
}

static void dns_task(void*) {
  dns_socket = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
  if (dns_socket < 0) {
    dns_running.store(false);
    vTaskDelete(nullptr);
    return;
  }
  struct timeval tv{};
  tv.tv_sec = 0;
  tv.tv_usec = 250000;
  setsockopt(dns_socket, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
  struct sockaddr_in addr{};
  addr.sin_family = AF_INET;
  addr.sin_port = htons(53);
  addr.sin_addr.s_addr = htonl(INADDR_ANY);
  if (bind(dns_socket, reinterpret_cast<struct sockaddr*>(&addr), sizeof(addr)) < 0) {
    close(dns_socket);
    dns_socket = -1;
    dns_running.store(false);
    vTaskDelete(nullptr);
    return;
  }
  uint8_t packet[512];
  while (dns_running.load()) {
    struct sockaddr_in peer{};
    socklen_t peer_len = sizeof(peer);
    int len = recvfrom(dns_socket, packet, sizeof(packet) - 16, 0,
                       reinterpret_cast<struct sockaddr*>(&peer), &peer_len);
    if (len < 12) continue;
    int offset = 12;
    while (offset < len && packet[offset] != 0) offset += packet[offset] + 1;
    if (offset + 5 > len) continue;
    int end = offset + 5;
    packet[2] = 0x81;
    packet[3] = 0x80;
    packet[6] = 0x00;
    packet[7] = 0x01;
    packet[8] = 0x00;
    packet[9] = 0x00;
    packet[10] = 0x00;
    packet[11] = 0x00;
    const uint8_t answer[16] = {0xc0, 0x0c, 0x00, 0x01, 0x00, 0x01, 0x00, 0x00,
                                0x00, 0x1e, 0x00, 0x04, 192,  168,  4,    1};
    if (end + int(sizeof(answer)) <= int(sizeof(packet))) {
      memcpy(packet + end, answer, sizeof(answer));
      sendto(dns_socket, packet, end + sizeof(answer), 0,
             reinterpret_cast<struct sockaddr*>(&peer), peer_len);
    }
  }
  close(dns_socket);
  dns_socket = -1;
  dns_task_handle = nullptr;
  vTaskDelete(nullptr);
}

bool portal_setup_start(const char* name, const PortalCallbacks& callbacks) {
  if (active.load()) return true;
  handlers = callbacks;
  snprintf(ap_password, sizeof(ap_password), "%08lu",
           static_cast<unsigned long>(esp_random() % 100000000UL));
  if (!radio_ap_start(name, ap_password)) {
    memset(ap_password, 0, sizeof(ap_password));
    return false;
  }
  httpd_config_t config = HTTPD_DEFAULT_CONFIG();
  config.server_port = 80;
  config.max_uri_handlers = 8;
  config.stack_size = 6144;
  config.lru_purge_enable = true;
  config.uri_match_fn = httpd_uri_match_wildcard;
  if (httpd_start(&server, &config) != ESP_OK) {
    Serial.println("slate.portal: http server start failed");
    radio_ap_stop();
    memset(ap_password, 0, sizeof(ap_password));
    return false;
  }
  static const httpd_uri_t root = {"/", HTTP_GET, handle_root, nullptr};
  static const httpd_uri_t info = {"/api/info", HTTP_GET, handle_info, nullptr};
  static const httpd_uri_t scan = {"/api/scan", HTTP_GET, handle_scan, nullptr};
  static const httpd_uri_t status = {"/api/status", HTTP_GET, handle_status, nullptr};
  static const httpd_uri_t join = {"/api/join", HTTP_POST, handle_join, nullptr};
  static const httpd_uri_t any = {"/*", HTTP_GET, handle_redirect, nullptr};
  httpd_register_uri_handler(server, &root);
  httpd_register_uri_handler(server, &info);
  httpd_register_uri_handler(server, &scan);
  httpd_register_uri_handler(server, &status);
  httpd_register_uri_handler(server, &join);
  httpd_register_uri_handler(server, &any);
  if (!RADIO_SIMULATED) {
    dns_running.store(true);
    xTaskCreate(dns_task, "portal-dns", 3072, nullptr, 1, &dns_task_handle);
  }
  active.store(true);
  Serial.printf("slate.portal: setup portal listening for %s\n", name);
  return true;
}

void portal_setup_stop() {
  if (!active.exchange(false)) return;
  dns_running.store(false);
  if (server) {
    httpd_stop(server);
    server = nullptr;
  }
  radio_ap_stop();
  memset(ap_password, 0, sizeof(ap_password));
  Serial.println("slate.portal: setup portal stopped");
}

bool portal_setup_active() { return active.load(); }

void portal_setup_password(char out[9]) { memcpy(out, ap_password, 9); }

int portal_http_post(const char* endpoint, const char* json_body, const char* ca_pem) {
  esp_http_client_config_t config = {};
  config.url = endpoint;
  config.method = HTTP_METHOD_POST;
  config.timeout_ms = 12000;
  if (!strncmp(endpoint, "https://", 8) && ca_pem) config.cert_pem = ca_pem;
  esp_http_client_handle_t client = esp_http_client_init(&config);
  if (!client) return -1;
  esp_http_client_set_header(client, "Content-Type", "application/json");
  esp_http_client_set_post_field(client, json_body, int(strlen(json_body)));
  esp_err_t err = esp_http_client_perform(client);
  int status = err == ESP_OK ? esp_http_client_get_status_code(client) : -1;
  if (err != ESP_OK) Serial.printf("slate.cloud: claim post failed %s\n", esp_err_to_name(err));
  esp_http_client_cleanup(client);
  return status;
}
