#!/usr/bin/env python3
import os, sqlite3, threading, subprocess, sys, time, yaml, requests, urllib3
from typing import Dict, Any, Optional, Tuple, List
from datetime import datetime, timedelta
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# ----- Audio (VLC via PowerShell; runs on Windows from WSL) -----
def play_mp3(mp3_path: str):
    ps = (
        "$vlc = 'C:\\\\Program Files\\\\VideoLAN\\\\VLC\\\\vlc.exe'; "
        f"Start-Process $vlc -ArgumentList '--intf','dummy','--play-and-exit','{mp3_path}'"
    )
    try:
        subprocess.run(["powershell.exe","-NoProfile","-Command", ps], check=True)
    except Exception as e:
        print(f"[ERR] VLC play: {e}", file=sys.stderr)

# ----- Reolink HTTPS JSON client -----
class ReolinkClient:
    def __init__(self, ip: str, user: str, password: str, channel: int):
        self.ip, self.user, self.password, self.ch = ip, user, password, int(channel)
        self.base = f"https://{self.ip}/cgi-bin/api.cgi"
        self.S = requests.Session(); self.S.verify = False
        self.sid: Optional[str] = None

    def _ok(self, resp): return isinstance(resp, list) and resp and resp[0].get("code")==0

    def _needs_login(self, resp) -> bool:
        try:
            if isinstance(resp, list) and resp and resp[0].get("code")==1:
                rc = (resp[0].get("error") or {}).get("rspCode")
                return rc in (-6,-7)
        except Exception: pass
        return False

    def _post(self, cmd, payload, timeout=5):
        url = f"{self.base}?cmd={cmd}" + (f"&token={self.sid}" if self.sid else "")
        try:
            r = self.S.post(url, json=[payload], headers={"Content-Type":"application/json"}, timeout=timeout)
            if r.ok: return r.json()
            else: print(f"[WARN] HTTP {r.status_code}: {r.text[:200]}", file=sys.stderr)
        except Exception as e:
            print(f"[WARN] POST {cmd}: {e}", file=sys.stderr)
        return None

    def login(self) -> bool:
        self.sid = None
        obj = {"cmd":"Login","param":{"User":{"userName":self.user,"password":self.password}}}
        resp = self._post("Login", obj)
        if self._ok(resp):
            tok = (resp[0].get("value") or {}).get("Token", {})
            sid = tok.get("name")
            if sid:
                self.sid = sid; self.S.cookies.set("uid", self.sid); self.S.headers.update({"Cookie": f"uid={self.sid}"})
                return True
        obj = {"cmd":"Login","param":{"User":{"userName":self.user,"password":self.password}},"token":None}
        resp = self._post("Login", obj)
        if self._ok(resp):
            tok = (resp[0].get("value") or {}).get("Token", {})
            sid = tok.get("name")
            if sid:
                self.sid = sid; self.S.cookies.set("uid", self.sid); self.S.headers.update({"Cookie": f"uid={self.sid}"})
                return True
        return False

    def ensure_login(self) -> bool: return bool(self.sid) or self.login()

    def get_ai(self) -> Optional[Tuple[int,int]]:
        if not self.ensure_login(): return None
        obj = {"cmd":"GetAiState","param":{"channel":self.ch},"token":self.sid}
        resp = self._post("GetAiState", obj)
        if not self._ok(resp):
            if self._needs_login(resp) and self.login():
                obj["token"]=self.sid; resp = self._post("GetAiState", obj)
            else: return None
        try:
            val = resp[0].get("value") or resp[0].get("body") or {}
            state = val.get("state", val)
            people  = state.get("people", state.get("human", {}))
            vehicle = state.get("vehicle", {})
            p = int(people.get("alarm_state",0)) if isinstance(people,dict) else int(people or 0)
            v = int(vehicle.get("alarm_state",0)) if isinstance(vehicle,dict) else int(vehicle or 0)
            return p, v
        except Exception: return None

    def get_motion(self) -> Optional[int]:
        if not self.ensure_login(): return None
        obj = {"cmd":"GetMdState","param":{"channel":self.ch},"token":self.sid}
        resp = self._post("GetMdState", obj)
        if not self._ok(resp):
            if self._needs_login(resp) and self.login():
                obj["token"]=self.sid; resp = self._post("GetMdState", obj)
            else: return None
        try:
            val = resp[0].get("value") or resp[0].get("body") or {}
            return int(val.get("state",0))
        except Exception: return None

# ----- SQLite event store -----
class Store:
    def __init__(self, path="reolink_events.db"):
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.lock = threading.Lock()
        with self.conn:
            self.conn.execute("""CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                camera_id TEXT NOT NULL,
                cause TEXT NOT NULL,
                message TEXT NOT NULL
            )""")
    def add(self, camera_id: str, cause: str, message: str):
        with self.lock, self.conn:
            self.conn.execute(
                "INSERT INTO events (ts,camera_id,cause,message) VALUES (?,?,?,?)",
                (datetime.now().isoformat(timespec="seconds"), camera_id, cause, message)
            )
    def recent(self, limit=100) -> List[Dict[str,Any]]:
        with self.lock:
            cur = self.conn.execute(
                "SELECT ts, camera_id, cause, message FROM events ORDER BY id DESC LIMIT ?",
                (limit,)
            )
            rows = cur.fetchall()
        return [{"ts":r[0], "camera":r[1], "cause":r[2], "message":r[3]} for r in rows]

# ----- Manager & worker thread per camera -----
class CameraRunner(threading.Thread):
    def __init__(self, cam_cfg: Dict[str,Any], store: Store, stop_event: threading.Event):
        super().__init__(daemon=True)
        self.cfg = cam_cfg; self.store = store; self.stop = stop_event
        self.client = ReolinkClient(cam_cfg["ip"], cam_cfg["user"], cam_cfg["pass"], cam_cfg["channel"])
        self.prev = {"person":0, "vehicle":0, "motion":0}
        tmin = datetime.min
        cd = cam_cfg.get("cooldown", {})
        self.next_ok = {"person": tmin, "vehicle": tmin, "motion": tmin}
        self.cooldown = {
            "person": int(cd.get("person", 8)),
            "vehicle": int(cd.get("vehicle", 8)),
            "motion": int(cd.get("motion", 8)),
        }
        # NOTE: self.notify is updated by manager when toggled in UI
        self.notify = cam_cfg.get("notify", {"person":True, "vehicle":True, "motion":False})
        self.sounds = cam_cfg.get("sounds", {})
        self.poll = float(cam_cfg.get("poll_sec", 0.25))

    def run(self):
        name = self.cfg["id"]
        if not self.client.login():
            self.store.add(name, "error", "Login failed")
        else:
            self.store.add(name, "info", "Logged in")
        while not self.stop.is_set():
            try:
                ai = self.client.get_ai() or (None, None)
                p, v = ai
                m = self.client.get_motion()

                rise = {
                    "vehicle": (v == 1 and self.prev["vehicle"] == 0) if v is not None else False,
                    "person":  (p == 1 and self.prev["person"]  == 0) if p is not None else False,
                    "motion":  (m == 1 and self.prev["motion"]  == 0) if m is not None else False,
                }
                if p is not None: self.prev["person"]  = p
                if v is not None: self.prev["vehicle"] = v
                if m is not None: self.prev["motion"]  = m

                for cause in ("vehicle","person","motion"):
                    if cause=="motion" and not self.notify.get("motion", False): continue
                    if rise[cause]:
                        now = datetime.now()
                        if now >= self.next_ok[cause]:
                            if self.notify.get(cause, True):
                                path = self.sounds.get(cause) or self.sounds.get("person")
                                if path: play_mp3(path)
                            self.store.add(name, cause, f"{cause} detected")
                            self.next_ok[cause] = now + timedelta(seconds=self.cooldown[cause])
                time.sleep(self.poll)
            except Exception as e:
                self.store.add(name, "error", f"loop error: {e}")
                time.sleep(1)

class Manager:
    def __init__(self, cfg: Dict[str,Any], store: Store):
        self.cfg = cfg; self.store = store
        self.threads: Dict[str, CameraRunner] = {}
        self.stops: Dict[str, threading.Event] = {}
    def list_cameras(self):
        out=[]
        for c in self.cfg["cameras"]:
            cid = c["id"]; running = cid in self.threads and self.threads[cid].is_alive()
            out.append({"id":cid, "running":running, "notify":c.get("notify",{})})
        return out
    def start(self, camera_id: str):
        c = next((x for x in self.cfg["cameras"] if x["id"]==camera_id), None)
        if not c: raise ValueError("unknown camera id")
        if camera_id in self.threads and self.threads[camera_id].is_alive(): return
        stop = threading.Event(); runner = CameraRunner(c, self.store, stop)
        self.stops[camera_id] = stop; self.threads[camera_id] = runner
        runner.start(); self.store.add(camera_id, "info", "Started")
    def stop(self, camera_id: str):
        t = self.threads.get(camera_id)
        if not t: return
        self.stops[camera_id].set(); t.join(timeout=2.0)
        self.store.add(camera_id, "info", "Stopped")
        del self.threads[camera_id]; del self.stops[camera_id]
    def set_notify(self, camera_id: str, flags: Dict[str,bool]):
        c = next((x for x in self.cfg["cameras"] if x["id"]==camera_id), None)
        if not c: raise ValueError("unknown camera id")
        cur = c.get("notify", {"person":True,"vehicle":True,"motion":False})
        cur.update({k:bool(v) for k,v in flags.items() if k in ("person","vehicle","motion")})
        c["notify"] = cur
        # >>> live-update the running thread too <<<
        if camera_id in self.threads:
            self.threads[camera_id].notify = cur
        self.store.add(camera_id, "info", f"notify updated: {cur}")
    def get_camera_cfg(self, camera_id: str) -> Dict[str,Any]:
        c = next((x for x in self.cfg["cameras"] if x["id"]==camera_id), None)
        if not c: raise ValueError("unknown camera id")
        return c

# ----- Load config (config.local.yaml overrides config.yaml) -----
def load_config() -> Dict[str,Any]:
    base = "config/config.yaml"; local = "config/config.local.yaml"
    with open(base,"r") as f: cfg = yaml.safe_load(f)
    if os.path.exists(local):
        with open(local,"r") as f:
            loc = yaml.safe_load(f)
        if isinstance(loc, dict):
            for k,v in loc.items(): cfg[k] = v
    return cfg

cfg = load_config()
store = Store("reolink_events.db")
manager = Manager(cfg, store)
app = FastAPI()

# ----- Minimal UI -----
@app.get("/", response_class=HTMLResponse)
def index():
    return """
<!doctype html><html><head><meta charset="utf-8"><title>Reolink Gate UI</title>
<style>
body{font-family:system-ui,Segoe UI,Arial;margin:20px}
table{border-collapse:collapse;width:100%} td,th{border:1px solid #ccc;padding:6px}
.row{display:flex;gap:24px;align-items:flex-start}
.card{border:1px solid #ddd;border-radius:12px;padding:16px;box-shadow:0 1px 4px rgba(0,0,0,.06)}
button{padding:6px 10px;border-radius:8px;border:1px solid #888;cursor:pointer}
.on{background:#e9ffe9;border-color:#65b765}.off{background:#ffe9e9;border-color:#e07c7c}.muted{opacity:.55}
.small{font-size:.9em;color:#555;margin-left:8px}
</style></head><body>
<h2>Reolink Gate Control</h2>
<div class="row">
  <div class="card" style="min-width:420px;">
    <h3>Cameras</h3><div id="cams"></div>
  </div>
  <div class="card" style="flex:1">
    <h3>Recent Events</h3>
    <table><thead><tr><th>Time</th><th>Camera</th><th>Cause</th><th>Message</th></tr></thead>
    <tbody id="events"></tbody></table>
  </div>
</div>
<script>
async function j(u,o){const r=await fetch(u,o);if(!r.ok)throw new Error(await r.text());return r.json()}
async function loadCams(){
  const cams=await j('/api/cameras'); const el=document.getElementById('cams'); el.innerHTML='';
  cams.forEach(c=>{
    const d=document.createElement('div'); d.className='card'; d.style.margin='8px 0';
    const run=document.createElement('button'); run.textContent=c.running?'Stop':'Start'; run.className=c.running?'off':'on';
    run.onclick=async()=>{await j('/api/cameras/'+c.id+(c.running?'/stop':'/start'),{method:'POST'}); loadCams();};
    d.innerHTML=`<div style="display:flex;justify-content:space-between;align-items:center">
      <div><strong>${c.id}</strong> <span class="${c.running?'':'muted'}">${c.running?'(running)':'(stopped)'}</span></div>
      <div>
        <button id="test-${c.id}">Test Sound</button>
        <button id="peek-${c.id}">Peek</button>
      </div>
    </div>`;
    d.appendChild(run);
    const t=document.createElement('div'); t.style.marginTop='8px';
    ['person','vehicle','motion'].forEach(k=>{
      const chk=document.createElement('input'); chk.type='checkbox'; chk.checked = !!(c.notify && c.notify[k]);
      chk.onchange=async()=>{const body={}; body[k]=chk.checked;
        await j('/api/cameras/'+c.id+'/notify',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
      };
      const lab=document.createElement('label'); lab.style.marginRight='12px';
      lab.appendChild(chk); lab.appendChild(document.createTextNode(' '+k)); t.appendChild(lab);
    });
    const status=document.createElement('div'); status.className='small'; status.id='status-'+c.id;
    status.textContent='';

    d.appendChild(t);
    d.appendChild(status);
    el.appendChild(d);

    document.getElementById('test-'+c.id).onclick=async()=>{ await j('/api/cameras/'+c.id+'/test',{method:'POST'}); };
    document.getElementById('peek-'+c.id).onclick=async()=>{
      const s=await j('/api/cameras/'+c.id+'/peek');
      document.getElementById('status-'+c.id).textContent = `people=${s.people} vehicle=${s.vehicle} motion=${s.motion}`;
    };
  });
}
async function loadEvents(){
  const ev=await j('/api/events?limit=50'); const tb=document.getElementById('events'); tb.innerHTML='';
  ev.forEach(e=>{ const tr=document.createElement('tr');
    tr.innerHTML=`<td>${e.ts}</td><td>${e.camera}</td><td>${e.cause}</td><td>${e.message}</td>`;
    tb.appendChild(tr);
  });
}
loadCams(); loadEvents(); setInterval(loadEvents, 3000);
</script></body></html>
    """

# ----- API -----
@app.get("/api/cameras")
def api_cameras(): return manager.list_cameras()

@app.post("/api/cameras/{camera_id}/start")
def api_start(camera_id: str):
    try: manager.start(camera_id); return {"ok": True}
    except ValueError as e: raise HTTPException(404, str(e))

@app.post("/api/cameras/{camera_id}/stop")
def api_stop(camera_id: str): manager.stop(camera_id); return {"ok": True}

@app.post("/api/cameras/{camera_id}/notify")
async def api_notify(camera_id: str, req: Request):
    body = await req.json()
    try: manager.set_notify(camera_id, body); return {"ok": True}
    except ValueError as e: raise HTTPException(404, str(e))

@app.get("/api/events")
def api_events(limit: int = 100): return store.recent(limit=limit)

@app.post("/api/cameras/{camera_id}/test")
def api_test(camera_id: str):
    c = manager.get_camera_cfg(camera_id)
    path = c.get("sounds",{}).get("person") or "C:\\Alarm\\someonegate.mp3"
    play_mp3(path)
    store.add(camera_id, "info", f"test sound played: {os.path.basename(path)}")
    return {"ok": True}

@app.get("/api/cameras/{camera_id}/peek")
def api_peek(camera_id: str):
    c = manager.get_camera_cfg(camera_id)
    cli = ReolinkClient(c["ip"], c["user"], c["pass"], c["channel"])
    if not cli.login(): raise HTTPException(500, "login failed")
    ai = cli.get_ai() or (0,0)
    md = cli.get_motion() or 0
    return {"people": ai[0], "vehicle": ai[1], "motion": md}
