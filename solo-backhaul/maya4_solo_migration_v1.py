#!/usr/bin/env python3
"""Maya4 local Xray direct migration. No transport edits or foreign access."""
import argparse
import copy
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import shutil
import subprocess
import tempfile
import time
from contextlib import closing

IRAN="5.10.249.206"
FOREIGN="185.190.52.166"
ROOT=Path("/root/solo-backhaul-snapshots")
BASE=ROOT/"transport-fingerprint-maya4.json"
LIVE=Path("/usr/local/x-ui/bin/config.json")
DB="/etc/x-ui/x-ui.db"
XUI="x-ui.service"
GW="dual-ha-v2-gateway.service"
HEALTH="dual-ha-v2-health.service"
IPGUARDS=("bh4-backhaul-guard.service","dual-ha-v3-guard.service")
BH1=("dual-ha-backhaul.service","dual-ha-backhaul-router.service","dual-ha-backhaul-tls.service")
LEGACY=("dual-ha-mieru.service",)
FILES=tuple(Path(x) for x in (
    "/opt/dual-ha/bin/backhaul",
    "/etc/dual-ha/backhaul-iran.toml",
    "/etc/dual-ha/backhaul-router.cfg",
    "/etc/dual-ha/backhaul-stunnel.conf",
    "/etc/dual-ha/backhaul-bundle.env",
))
def need(ok,msg):
    if not ok: raise RuntimeError(msg)
def cmd(*a,timeout=60,check=True):
    p=subprocess.run(a,capture_output=True,timeout=timeout)
    if check and p.returncode:raise RuntimeError("Command failed: "+" ".join(a[:3]))
    return p.stdout
def text(*a,**kw):return cmd(*a,**kw).decode().strip()
def prop(u,k):return text("systemctl","show",u,"-p",k,"--value")
def active(u):return prop(u,"ActiveState")=="active"
def digest(b):return hashlib.sha256(b).hexdigest()
def identity():
    need(os.geteuid()==0,"Root required")
    ips=json.loads(cmd("ip","-j","-4","address","show"))
    need(any(a.get("local")==IRAN for row in ips for a in row.get("addr_info",[])),"Wrong Iran host")
def protected_pids():
    out={}
    for u in BH1:
        need(active(u),u+" inactive")
        pid=int(prop(u,"MainPID"))
        need(pid>0,u+" invalid MainPID")
        out[u]=pid
    return out
def fingerprint():
    identity()
    need(all(active(u) for u in IPGUARDS),"Current IP protection is inactive")
    out={}
    for p in FILES:
        need(p.is_file(),"Missing protected file "+str(p))
        out[str(p)]=digest(p.read_bytes())
    for u,pid in protected_pids().items():
        out[u+":definition"]=digest(cmd("systemctl","cat",u))
        out[u+":exe"]=digest(Path(f"/proc/{pid}/exe").read_bytes())
        out[u+":cmdline"]=digest(Path(f"/proc/{pid}/cmdline").read_bytes())
    for u in IPGUARDS:
        out[u+":definition"]=digest(cmd("systemctl","cat",u))
    listen=text("ss","-Hlnpt","( sport = :21001 )")
    need("127.0.0.1:21001" in listen and "pid="+str(protected_pids()[BH1[0]])+"," in listen,"Primary SOCKS listener ownership mismatch")
    return out
def guard(record=False):
    found=fingerprint()
    if not BASE.exists():
        need(record,"No Maya4 baseline exists")
        with BASE.open("x") as f:json.dump(found,f,indent=2)
        print("MAYA4_ORIGINAL_TRANSPORT_BASELINE_SAVED",flush=True)
    need(not BASE.is_symlink() and json.loads(BASE.read_text())==found,"Maya4 protected transport fingerprint mismatch")
    print("MAYA4_TRANSPORT_FINGERPRINT_UNCHANGED",flush=True)
def read_db():
    with closing(sqlite3.connect("file:"+DB+"?mode=ro",uri=True)) as db:
        rows=db.execute("SELECT value FROM settings WHERE key='xrayTemplateConfig'").fetchall()
    need(len(rows)==1,"Unexpected XUI template")
    return rows[0][0]
def server(cfg):
    matches=[]
    for ob in cfg.get("outbounds",[]):
        if ob.get("protocol")=="socks":
            for srv in ob.get("settings",{}).get("servers",[]):matches.append((ob,srv))
    need(len(matches)==1,"Expected one SOCKS outbound server")
    ob,srv=matches[0]
    need(srv.get("address")=="127.0.0.1" and srv.get("port") in (18080,21001),"Unexpected active SOCKS route")
    rules=[r for r in cfg.get("routing",{}).get("rules",[]) if r.get("outboundTag")==ob.get("tag")]
    need(len(rules)==1 and str(rules[0].get("network","")).lower()=="tcp" and bool(rules[0].get("inboundTag")),"Unexpected route rules")
    return srv
def configs():
    raw=read_db()
    tpl=json.loads(raw);live=json.loads(LIVE.read_text())
    for k in ("outbounds","routing"):need(tpl.get(k)==live.get(k),"Live/template mismatch: "+k)
    port=server(live)["port"]
    need(server(tpl)["port"]==port,"Route mismatch")
    return raw,tpl,live,port
def patch(cfg):
    out=copy.deepcopy(cfg);server(out)["port"]=21001;return out
def update(before,after):
    with closing(sqlite3.connect(DB,timeout=15)) as db:
        with db:
            n=db.execute("UPDATE settings SET value=? WHERE key='xrayTemplateConfig' AND value=?",(after,before)).rowcount
            need(n==1,"Template changed concurrently")
def probe(port):
    for url,trace in (("https://www.cloudflare.com/cdn-cgi/trace",True),("https://api.ipify.org",False)):
        body=text("curl","-q","-4","--noproxy","","--socks5-hostname",f"127.0.0.1:{port}","--connect-timeout","5","--max-time","15","-fsS",url,timeout=18)
        actual=[x[3:] for x in body.splitlines() if x.startswith("ip=")] if trace else [body]
        need(actual==[FOREIGN],"Expected primary foreign egress not verified")
    print("BH1_HTTPS_EGRESS_OK",FOREIGN,flush=True)
def xray_binary():
    group=prop(XUI,"ControlGroup")
    need(group.startswith("/"),"XUI cgroup unknown")
    ids=(Path("/sys/fs/cgroup")/group.lstrip("/")/"cgroup.procs").read_text().split()
    found=[]
    for pid in ids:
        try:
            path=(Path("/proc")/pid/"exe").resolve()
            if path.name.startswith("xray") and path.is_file():found.append((path,os.readlink("/proc/"+pid+"/cwd")))
        except OSError:pass
    need(len(found)==1,"Cannot identify running Xray")
    return found[0]
def wait_route(port,expected):
    for i in range(25):
        try:
            need(active(XUI),"XUI inactive")
            raw,tpl,live,actual=configs()
            need(actual==port,"Wrong route")
            for k in ("outbounds","routing"):need(live.get(k)==expected.get(k),"Unexpected live "+k)
            xray_binary()
            need("xray" in text("ss","-Hlnpt","( sport = :443 )"),"Xray listener unavailable")
            return
        except (RuntimeError,OSError,ValueError,sqlite3.Error):time.sleep(1)
    raise RuntimeError("Xray did not load expected route")
def state(unit):
    a=prop(unit,"ActiveState");e=prop(unit,"UnitFileState")
    need(a in ("active","inactive"),"Unexpected state "+unit)
    need(e in ("enabled","disabled","static","masked",""),"Unexpected startup state "+unit)
    return a,e
def restore(unit,s):
    a,e=s
    if e in ("enabled","disabled"):cmd("systemctl","enable" if e=="enabled" else "disable",unit)
    if a=="active":cmd("systemctl","start",unit)
    elif active(unit):cmd("systemctl","stop",unit)
def safe_disable(units):
    allowed=set(units)
    for u in units:
        for k in ("RequiredBy","BoundBy","ConsistsOf","PropagatesStopTo","TriggeredBy","WantedBy"):
            deps=set(prop(u,k).split())
            need(not deps-(allowed|({"multi-user.target"} if k=="WantedBy" else set())),"External dependency on "+u+": "+k)
def no_sessions(port):
    return not text("ss","-Htn","state","established",f"( sport = :{port} )")
def check_health_controller():
    need(not active(HEALTH) and not active("dual-ha-v2-health.timer"),"Old health controller or timer active")
def snapshot(raw,live,states):
    folder=Path(tempfile.mkdtemp(prefix="maya4-solo-cutover-",dir=ROOT))
    (folder/"old-template.json").write_text(raw)
    (folder/"old-live.json").write_text(json.dumps(live))
    (folder/"states.json").write_text(json.dumps(states,indent=2))
    protected=folder/"protected";protected.mkdir(mode=0o700)
    for p in FILES:shutil.copy2(p,protected/p.name)
    for u in (*BH1,*LEGACY,GW,*IPGUARDS):
        (protected/(u+".definition")).write_bytes(cmd("systemctl","cat",u))
    shutil.copy2(BASE,protected/BASE.name)
    with closing(sqlite3.connect("file:"+DB+"?mode=ro",uri=True)) as src:
        with closing(sqlite3.connect(folder/"x-ui.db")) as dst:
            src.backup(dst);need(dst.execute("PRAGMA integrity_check").fetchone()[0]=="ok","DB backup failed")
    print("BACKUP",folder,flush=True)
    return folder
def migrate():
    identity();need(active(XUI),"XUI inactive");check_health_controller()
    raw,tpl,live,port=configs()
    need(port==18080,"Expected original gateway route; do not rerun after cutover")
    need(active(GW),"Expected active gateway")
    guard(record=True);pids=protected_pids();probe(21001);safe_disable((GW,))
    bundle=Path("/etc/dual-ha/backhaul-bundle.env").read_text().splitlines()
    for key,value in (("BH_IRAN_IP",IRAN),("BH_FOREIGN_IP",FOREIGN),("BH_TLS_PORT","18443")):
        need(bundle.count(key+"=\u0027"+value+"\u0027")==1,"Unexpected bundle identity: "+key)
    states={u:state(u) for u in (GW,HEALTH,*LEGACY)}
    need(states[GW]==("active","enabled"),"Unexpected gateway startup state")
    folder=snapshot(raw,live,states)
    new=patch(tpl);cand=patch(live);new_raw=json.dumps(new,ensure_ascii=False)
    candidate=folder/"candidate.json";candidate.write_text(json.dumps(cand))
    binary,cwd=xray_binary()
    with (folder/"xray-test.log").open("w") as log:
        p=subprocess.run([str(binary),"run","-test","-config",str(candidate)],cwd=cwd,stdout=log,stderr=log,timeout=30)
    need(p.returncode==0,"Candidate failed Xray validation")
    print("XRAY_CANDIDATE_TEST=PASS",flush=True)
    need(configs()[0]==raw,"XUI changed before migration")
    mutated=False
    try:
        mutated=True
        cmd("systemctl","stop",XUI)
        update(raw,new_raw)
        cmd("systemctl","start",XUI)
        wait_route(21001,cand)
        need(read_db()==new_raw,"Unexpected persistent template")
        probe(21001);guard();need(protected_pids()==pids,"Primary restarted")
        for i in range(12):
            if no_sessions(18080):break
            time.sleep(1)
        need(no_sessions(18080),"Gateway still has sessions")
        if states[HEALTH][1]=="enabled":cmd("systemctl","disable",HEALTH)
        cmd("systemctl","disable","--now",GW)
        need(not active(GW) and prop(GW,"UnitFileState")=="disabled","Gateway not disabled")
        check_health_controller();wait_route(21001,cand);probe(21001);guard()
        need(protected_pids()==pids,"Protected primary process changed")
    except BaseException as exc:
        print("CUTOVER_FAILED",str(exc),flush=True)
        if mutated:
            try:
                restore(GW,states[GW])
                restore(HEALTH,states[HEALTH])
                cmd("systemctl","stop",XUI)
                try:
                    current=read_db()
                    if current==new_raw:update(new_raw,raw)
                    else:need(current==raw,"Unknown concurrent template")
                finally:cmd("systemctl","start",XUI)
                wait_route(18080,live);guard()
                print("CUTOVER_ROLLBACK_CONFIG_RESTORED",flush=True)
            except BaseException as e:print("ROLLBACK_REQUIRES_MANUAL_REVIEW",str(e),flush=True)
        raise
    print("MAYA4_SOLO_DIRECT_COMPLETE",flush=True)
    # Independent optional cleanup; a cleanup refusal must not undo healthy cutover.
    try:
        safe_disable(LEGACY)
        need(no_sessions(21002),"Mieru SOCKS still has sessions")
        need(not text("ss","-Hunp","( sport = :21002 )"),"Mieru UDP socket present; cleanup requires review")
        need(all(states[u]==("active","enabled") for u in LEGACY),"Unexpected LEGACY unit states")
    except RuntimeError as e:
        print("MIERU_CLEANUP_SKIPPED",str(e),flush=True)
    else:
        try:
            cmd("systemctl","stop",*LEGACY)
            cmd("systemctl","disable",*LEGACY)
            need(all(state(u)==("inactive","disabled") for u in LEGACY),"Mieru did not fully disable")
            guard();probe(21001);wait_route(21001,cand)
            need(protected_pids()==pids,"Protected primary process changed")
            print("MIERU_DISABLED=1",flush=True)
        except BaseException as e:
            print("MIERU_CLEANUP_FAILED",str(e),flush=True)
            try:
                for u in LEGACY:restore(u,states[u])
                guard();probe(21001)
                print("MIERU_CLEANUP_ROLLBACK_COMPLETE",flush=True)
            except BaseException:print("MIERU_ROLLBACK_REQUIRES_MANUAL_REVIEW",flush=True);raise
    print("XRAY_DIRECT_PORT=21001\nFOREIGN_PRIMARY_UNCHANGED="+FOREIGN+"\nBOTH_PRIMARY_IP_GUARDS_PRESERVED=TRUE\nNO_FILES_DELETED=TRUE\nREALITY_CLIENT_TEST_PENDING=TRUE",flush=True)
def main():
    os.umask(0o077);identity()
    ROOT.mkdir(mode=0o700,exist_ok=True)
    need(not ROOT.is_symlink() and ROOT.stat().st_uid==0 and ROOT.stat().st_mode&0o077==0,"Private snapshot directory required")
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("mode",choices=("record","verify","migrate"));a=p.parse_args()
    with open("/run/maya4-solo-migration-v1.lock","a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        if a.mode=="record":guard(record=True)
        elif a.mode=="verify":guard()
        else:migrate()
if __name__=="__main__":main()
