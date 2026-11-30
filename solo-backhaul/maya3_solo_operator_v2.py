#!/usr/bin/env python3
"""Maya3 Solo operator: explicit staged replacement and direct Xray switch.
Never edits BH1, firewall, shared binaries or legacy HAProxy. No auto failover.
Only one replacement slot (BH2); cannot replace the original frozen BH1.
"""
import argparse
import copy
import fcntl
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

ROOT=Path("/etc/dual-ha/bh2-experiment")
SNAPS=Path("/root/solo-backhaul-snapshots")
GUARD="/root/maya3-solo-v1/maya3_solo_migration_v1.py"
LIVE=Path("/usr/local/x-ui/bin/config.json")
DB="/etc/x-ui/x-ui.db"
XUI="x-ui.service"

PORTS={"primary":21001,"standby":21002}
ROLES={"primary":"bh1","standby":"bh2"}
REF="57b9079f609bf0ce2fa797b4a544aff1e33066dd"
INSTALLER_BLOB="affd2f709e98dca74cc2b0090ecd7dc43f5fe00e"
INSTALLER_URL="https://raw.githubusercontent.com/aliiitavazoeiii-afk/frp-tunnel/"+REF+"/dual-backhaul-mieru-ha/v2/maya1-foreign-fresh-poolguard.sh"
FILES=("foreign-bundle.env","iran.toml","router.cfg","state.json")

def need(ok,msg):
    if not ok: raise RuntimeError(msg)

def run(*a,timeout=60,ok=True):
    p=subprocess.run(a,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,timeout=timeout)
    if ok and p.returncode: raise RuntimeError("Command failed: "+" ".join(a[:2]))
    return p.stdout.strip()

def sysprop(u,k):
    return run("systemctl","show",u,"-p",k,"--value")

def units(role):
    if role=="bh1":return ["dual-ha-backhaul"+suffix+".service" for suffix in ("","-router","-tls")]
    need(role=="bh2","Unknown lane")
    return ["dual-ha-bh2-"+part+".service" for part in ("server","router","tls")]

def guard():
    print(run("python3",GUARD,"verify"),flush=True)

def pids():
    out={}
    for u in units("bh1"):
        need(sysprop(u,"ActiveState")=="active","Frozen BH1 service inactive")
        out[u]=sysprop(u,"MainPID")
        need(int(out[u])>0,"Invalid BH1 PID")
    return out

def local_preflight():
    need(os.geteuid()==0,"Root required")
    need(sysprop(XUI,"ActiveState")=="active","XUI inactive")
    for u in ("dual-ha-v2-gateway.service","dual-ha-v2-health.service"):
        need(sysprop(u,"ActiveState")=="inactive","Legacy gateway/controller active")
    need(sysprop("dual-ha-v2-health.timer","ActiveState")!="active","Legacy timer active")
    guard()
    return pids()

def meta(which):
    need(which in PORTS,"Unknown lane")
    if which=="primary":
        data=bundle_fields(Path("/etc/dual-ha/backhaul-bundle.env").read_text())
        need(data["BH_IRAN_IP"]=="185.215.230.221" and data["BH_FOREIGN_IP"]=="152.237.230.140","Primary identity changed")
        return {"foreign_ip":data["BH_FOREIGN_IP"]}
    p=ROOT/"state.json"
    need(p.is_file() and not p.is_symlink(),"Missing standby state")
    d=json.loads(p.read_text())
    bundle=bundle_fields((ROOT/"foreign-bundle.env").read_text())
    need(d["mode"]=="active" and d["primary_ip"]=="152.237.230.140" and bundle["BH_IRAN_IP"]=="185.215.230.221" and d["foreign_ip"]==bundle["BH_FOREIGN_IP"],"Standby identity mismatch")
    need(ipaddress.IPv4Address(d["foreign_ip"]).is_global,"Invalid lane egress")
    return d

def socks_server(cfg):
    servers=[]
    for o in cfg.get("outbounds",[]):
        if o.get("protocol")=="socks":
            for s in o.get("settings",{}).get("servers",[]):
                servers.append((o,s))
    need(len(servers)==1,"Expected exactly one SOCKS server")
    o,s=servers[0]
    need(s.get("address")=="127.0.0.1" and s.get("port") in PORTS.values(),"Not a recognized Solo direct route")
    rules=[r for r in cfg.get("routing",{}).get("rules",[]) if r.get("outboundTag")==o.get("tag")]
    need(len(rules)==1 and str(rules[0].get("network","")).lower()=="tcp" and bool(rules[0].get("inboundTag")),"Unexpected SOCKS routing rules")
    return s

def read_db():
    with sqlite3.connect("file:"+DB+"?mode=ro",uri=True) as db:
        rows=db.execute("SELECT value FROM settings WHERE key='xrayTemplateConfig'").fetchall()
    need(len(rows)==1,"Unexpected XUI template")
    return rows[0][0]

def configs():
    raw=read_db(); template=json.loads(raw); live=json.loads(LIVE.read_text())
    for k in ("outbounds","routing"):
        need(template.get(k)==live.get(k),"Live/template mismatch: "+k)
    port=socks_server(live)["port"]
    need(socks_server(template)["port"]==port,"Route mismatch")
    return raw,template,live,next(k for k,v in PORTS.items() if v==port)

def probe(which):
    port=PORTS[which]; expected=meta(which)["foreign_ip"]
    for url,trace in (("https://www.cloudflare.com/cdn-cgi/trace",True),("https://api.ipify.org",False)):
        body=run("curl","-q","-4","--noproxy","","--socks5-hostname","127.0.0.1:"+str(port),"--connect-timeout","5","--max-time","14","-fsS",url,timeout=18)
        actual=[x[3:] for x in body.splitlines() if x.startswith("ip=")] if trace else [body.strip()]
        need(actual==[expected],"Egress verification failed for "+which)
    print("EGRESS_VERIFIED",which,expected,flush=True)

def backup_dir(prefix):
    return Path(tempfile.mkdtemp(prefix=prefix+"-",dir=SNAPS))

def atomic(path,data,mode):
    fd,tmp=tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd,"wb") as f: f.write(data);f.flush();os.fsync(f.fileno())
        os.chmod(tmp,mode);os.replace(tmp,path)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)

def update_db(before,after):
    with sqlite3.connect(DB,timeout=15) as db:
        cur=db.execute("UPDATE settings SET value=? WHERE key='xrayTemplateConfig' AND value=?",(after,before))
        need(cur.rowcount==1,"Template changed concurrently")

def xray_binary():
    group=sysprop(XUI,"ControlGroup")
    need(group.startswith("/"),"XUI cgroup unknown")
    p=Path("/sys/fs/cgroup")/group.lstrip("/")/"cgroup.procs"
    found=[]
    for pid in p.read_text().split():
        try:
            exe=Path("/proc")/pid/"exe"
            target=exe.resolve()
            if target.name.startswith("xray") and target.is_file(): found.append((target,os.readlink("/proc/"+pid+"/cwd")))
        except OSError: pass
    need(len(found)==1,"Cannot identify Xray binary")
    return found[0]

def candidate_test(live,folder):
    binary,cwd=xray_binary()
    candidate=folder/"candidate.json"
    candidate.write_text(json.dumps(live))
    with (folder/"test.log").open("w") as log:
        p=subprocess.run([str(binary),"run","-test","-config",str(candidate)],cwd=cwd,stdout=log,stderr=log,timeout=30)
    need(p.returncode==0,"Xray candidate test failed; private backup has log")

def wait_route(which):
    for i in range(20):
        try:
            need(configs()[3]==which,"Wrong live route")
            xray_binary()
            need("xray" in run("ss","-Hlnpt","( sport = :443 )"),"Xray listener unavailable")
            return
        except (RuntimeError,OSError,ValueError,KeyError):
            time.sleep(1)
    raise RuntimeError("Xray did not load expected route")

def lane_states(role):
    out={}
    for u in units(role):
        a=sysprop(u,"ActiveState"); e=sysprop(u,"UnitFileState")
        need(a in ("active","inactive") and e in ("enabled","disabled"),"Unexpected lane service state")
        out[u]=(a,e)
    return out

def restore_lane(states):
    for u,(a,e) in states.items():
        run("systemctl","enable" if e=="enabled" else "disable",u)
        run("systemctl","start" if a=="active" else "stop",u)

def check_no_socks(which):
    need(not run("ss","-Htn","state","established","( sport = :"+str(PORTS[which])+" )"),"Lane SOCKS sessions still present")

def candidate_dependencies():
    allowed=set(units("bh2"))
    for u in allowed:
        for k in ("RequiredBy","BoundBy","ConsistsOf","PropagatesStopTo","TriggeredBy","WantedBy"):
            deps=set(sysprop(u,k).split())
            need(not deps-(allowed|({"multi-user.target"} if k=="WantedBy" else set())),"External dependency on BH2: "+k)

def start_standby():
    candidate_dependencies()
    run("systemctl","start",*units("bh2"))
    for i in range(12):
        try: probe("standby"); return
        except RuntimeError: time.sleep(3)
    raise RuntimeError("Standby unavailable; not switching users")

def confirm(phrase):
    need(sys.stdin.isatty(),"Interactive terminal required")
    need(input("Type "+phrase+" to continue: ").strip()==phrase,"Cancelled")

def switch(target):
    before_pids=local_preflight()
    old,template,live,current=configs()
    if current==target:
        print("ALREADY_ON",target);probe(target);return
    confirm("SWITCH "+target.upper())
    states=lane_states("bh2")
    folder=backup_dir("direct-switch")
    (folder/"old-template.json").write_text(old)
    (folder/"old-live.json").write_text(json.dumps(live))
    (folder/"bh2-state.json").write_text(json.dumps(states))
    mutated=False
    try:
        if target=="standby": start_standby()
        else: probe("primary")
        new=copy.deepcopy(template); cand=copy.deepcopy(live)
        socks_server(new)["port"]=PORTS[target];socks_server(cand)["port"]=PORTS[target]
        new_raw=json.dumps(new,ensure_ascii=False)
        candidate_test(cand,folder)
        if target=="standby": run("systemctl","enable",*units("bh2"))
        need(read_db()==old and configs()[3]==current,"XUI changed before cutover")
        mutated=True
        run("systemctl","stop",XUI)
        update_db(old,new_raw)
        run("systemctl","start",XUI)
        wait_route(target)
        actual_raw,actual_template,actual_live,_=configs()
        need(actual_raw==new_raw,"Unexpected persistent template")
        for k in ("outbounds","routing"):
            need(actual_live.get(k)==cand.get(k),"Unexpected live Xray "+k)
        probe(target);guard()
        need(pids()==before_pids,"Original BH1 process changed")
        print("SOLO_DIRECT_SWITCH_COMPLETE",target,"USER_END_TO_END_TEST_PENDING=TRUE",flush=True)
        print("Previous lane retained for rollback; no load balancer enabled")
    except BaseException:
        print("SWITCH_FAILED; attempting rollback",flush=True)
        try:
            if mutated:
                run("systemctl","stop",XUI)
                try:
                    actual=read_db()
                    if actual==new_raw: update_db(new_raw,old)
                    else: need(actual==old,"Unexpected concurrent template; manual recovery required")
                finally:
                    run("systemctl","start",XUI)
                wait_route(current)
            restore_lane(states)
            guard()
            print("ROLLBACK_CONFIG_RESTORED",flush=True)
        except BaseException as e: print("ROLLBACK_REQUIRES_MANUAL_REVIEW",type(e).__name__,flush=True)
        raise

def bundle_fields(data):
    fields={}
    for line in data.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):continue
        m=re.fullmatch(r"([A-Z_]+)='([^']*)'",line)
        need(m is not None,"Unexpected private bundle format")
        need(m[1] not in fields,"Duplicate bundle field")
        fields[m[1]]=m[2]
    return fields

def replace_once(text,old,new):
    need(text.count(old)==1,"Unexpected inactive lane configuration")
    return text.replace(old,new,1)

def prepare_files(folder,new_ip):
    path=ROOT
    for n in FILES:
        f=path/n
        need(f.is_file() and not f.is_symlink() and f.stat().st_uid==0,"Unexpected candidate file")
    source={n:(path/n).read_text() for n in FILES}
    b=bundle_fields(source["foreign-bundle.env"])
    need(b["BH_FOREIGN_IP"]==meta("standby")["foreign_ip"] and b["BH_TLS_PORT"] in ("18443","18445") and b["BH_IRAN_IP"]=="185.215.230.221" and b["BH_DOMAIN"]=="bh3-new.biya2film.top","Candidate bundle mismatch")
    replacements={"BH_TOKEN":secrets.token_hex(32),"BH_CONTROL_PATH":"/assets/"+secrets.token_hex(16),"BH_TUNNEL_PATH":"/socket/"+secrets.token_hex(16)}
    new=dict(source)
    for k,v in replacements.items():
        old=b[k]
        new["foreign-bundle.env"]=replace_once(new["foreign-bundle.env"],old,v)
        new["iran.toml"]=replace_once(new["iran.toml"],old,v)
        if k!="BH_TOKEN": new["router.cfg"]=replace_once(new["router.cfg"],old,v)
    new["foreign-bundle.env"]=replace_once(new["foreign-bundle.env"],b["BH_FOREIGN_IP"],new_ip)
    new["foreign-bundle.env"]=replace_once(new["foreign-bundle.env"],"BH_TLS_PORT=\u0027"+b["BH_TLS_PORT"]+"\u0027","BH_TLS_PORT=\u002718445\u0027")
    d=json.loads(source["state.json"]);d["foreign_ip"]=new_ip
    new["state.json"]=json.dumps(d,indent=2)+"\n"
    for name in FILES:
        f=path/name
        need(f.is_file() and not f.is_symlink(),"Unexpected candidate file")
        shutil.copy2(f,folder/name)
    return new

def stage_replace(ip):
    original=local_preflight()
    need(configs()[3]=="primary","Replacement slot occupied: BH2 is active. Frozen BH1 cannot be replaced.")
    target=str(ipaddress.IPv4Address(ip))
    need(ipaddress.ip_address(target).is_global,"New VPS needs public IPv4")
    forbidden={meta("primary")["foreign_ip"],meta("standby")["foreign_ip"],meta("standby").get("old_mieru_ip"),"185.215.230.221","94.184.4.38","152.237.230.159","82.152.132.159","152.237.230.77"}
    need(target not in forbidden,"New VPS must differ from current and previous endpoints")
    states=lane_states("bh2");candidate_dependencies()
    need(all(a=="inactive" and e=="disabled" for a,e in states.values()),"BH2 must be inactive and disabled; use standby-off first")
    check_no_socks("standby")
    print("Fresh AMD64 VPS only. Verify SSH host key independently. Existing BH2 port 18445 must already allow the candidate at both host and provider firewall. No firewall changes are automated.")
    rules=run("iptables-save","-t","filter")
    need("DUAL_BH2_GUARD" not in rules,"BH2 source guard requires a separate reviewed update; replacement refused")
    confirm("REPLACE "+target)
    folder=backup_dir("stage-replace")
    new=prepare_files(folder,target)
    # Preserve exact downloaded bytes for the pinned Git blob check.
    raw=subprocess.check_output(["curl","-q","-fsSL",INSTALLER_URL],timeout=60)
    digest=hashlib.sha1(("blob "+str(len(raw))+"\0").encode()+raw).hexdigest()
    need(digest==INSTALLER_BLOB,"Foreign installer source hash mismatch")
    original_pair='("152.237.230.77","18448")'
    script=replace_once(raw.decode(),original_pair,'("'+target+'","18445")')
    script=replace_once(script,'values["BH_DOMAIN"]=="bh-new.biya2film.top"','values["BH_DOMAIN"]=="bh3-new.biya2film.top"')
    script=replace_once(script,'values["BH_IRAN_IP"]=="94.184.4.38"','values["BH_IRAN_IP"]=="185.215.230.221"')
    script_path=folder/"foreign-install.sh";script_path.write_text(script)
    bundle_path=folder/"candidate-bundle.env";bundle_path.write_text(new["foreign-bundle.env"])
    ssh=["ssh","-o","StrictHostKeyChecking=yes","-o","ConnectTimeout=10","root@"+target]
    # No login to old servers; only the explicitly confirmed candidate.
    subprocess.run(ssh+["test ! -e /root/solo-candidate-install.sh && test ! -e /root/dual-ha-backhaul-bundle.env && test ! -e /opt/dual-ha/bin/backhaul && test ! -e /etc/danted.conf && test \"$(uname -m)\" = x86_64"],check=True,timeout=60)
    changed=False
    try:
        changed=True
        for n in FILES:
            path=ROOT/n
            atomic(path,new[n].encode(),path.stat().st_mode & 0o777)
        run("haproxy","-c","-f",str(ROOT/"router.cfg"))
        run("systemctl","start",*units("bh2"))
        subprocess.run(["scp","-o","StrictHostKeyChecking=yes",str(script_path),"root@"+target+":/root/solo-candidate-install.sh"],check=True,timeout=120)
        subprocess.run(["scp","-o","StrictHostKeyChecking=yes",str(bundle_path),"root@"+target+":/root/dual-ha-backhaul-bundle.env"],check=True,timeout=120)
        subprocess.run(ssh+["chmod 600 /root/dual-ha-backhaul-bundle.env /root/solo-candidate-install.sh && bash /root/solo-candidate-install.sh "+REF+" /root/dual-ha-backhaul-bundle.env"],check=True,timeout=1800)
        start_standby();guard()
        need(pids()==original and configs()[3]=="primary","Primary unexpectedly changed")
        print("FRESH_STANDBY_STAGED",target)
        print("NO_USER_ROUTE_CHANGED=TRUE")
        print("Run sudo dual switch standby to apply; primary retained.")
    except BaseException:
        if changed:
            try:
                run("systemctl","stop",*units("bh2"))
                for n in FILES:
                    p=folder/n;atomic(ROOT/n,p.read_bytes(),p.stat().st_mode & 0o777)
                restore_lane(states);guard()
                print("LOCAL_CANDIDATE_ROLLBACK_COMPLETE")
            except BaseException: print("LOCAL_ROLLBACK_REQUIRES_MANUAL_REVIEW")
        print("Fresh remote VPS may be partially installed; inspect separately; old servers untouched")
        raise

def standby_off():
    before=local_preflight()
    need(configs()[3]=="primary","Standby carries production; refusing")
    check_no_socks("standby");candidate_dependencies();probe("primary")
    confirm("STANDBY OFF")
    states=lane_states("bh2")
    try:
        run("systemctl","stop",*units("bh2"));run("systemctl","disable",*units("bh2"))
        guard();need(pids()==before,"BH1 changed");probe("primary");print("STANDBY_DISABLED")
    except BaseException:
        restore_lane(states);raise

def status():
    local_preflight()
    _,_,_,current=configs()
    print("SOLO_PRIMARY",meta("primary")["foreign_ip"])
    print("SOLO_STANDBY",meta("standby")["foreign_ip"])
    print("STANDBY_SERVICE", "ACTIVE" if all(sysprop(u,"ActiveState")=="active" for u in units("bh2")) else "OFF")
    print("SOLO_ACTIVE",current)
    print("IRAN_NODE maya3 IRAN_IP 185.215.230.221")
    print("XRAY_ACTIVE_SOCKS_PORT",PORTS[current])
    print("FOREIGN_CONFIGURED_IP",meta(current)["foreign_ip"])
    print("MODE SOLO_DIRECT")
    print("UPTIME",run("uptime","-p"))
    usage=shutil.disk_usage("/")
    print("DISK_FREE_GB",round(usage.free/10**9,2),"DISK_TOTAL_GB",round(usage.total/10**9,2))
    print("REPLACEMENT_SLOT","AVAILABLE_IF_BH2_OFF" if current=="primary" else "OCCUPIED")

def standby_check():
    local_preflight()
    for which in PORTS:
        print(which,meta(which)["foreign_ip"],lane_states(ROLES[which]))
    print("Read-only: no inactive lane started")

def main():
    os.umask(0o077)
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("command",nargs="?",default="menu",choices=("menu","status","health","audit","optimizer","logs","standby-check","standby-off","switch","replace"))
    p.add_argument("target",nargs="?")
    a=p.parse_args()
    need(os.geteuid()==0,"Root required")
    if a.command=="menu":
        status()
        print("1) Status  2) Health  3) Replace fresh foreign  4) Switch primary/standby  5) Optimizer  6) Audit  7) Standby off  8) Logs  0) Exit")
        c=input("dual > ").strip()
        names={"1":"status","2":"health","3":"replace","4":"switch","5":"optimizer","6":"audit","7":"standby-off","8":"logs"}
        if c=="0":return
        need(c in names,"Invalid menu choice");a.command=names[c]
    if a.command=="status":status();return
    if a.command=="standby-check":standby_check();return
    if a.command in ("health","audit","optimizer","logs"):
        with open("/run/solo-direct-operator-v2.lock","a") as lock:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            local_preflight()
            if a.command=="health":
                probe(configs()[3])
            elif a.command=="audit":
                print("KEEP_ALL=/etc/dual-ha,/opt/dual-ha,x-ui,firewall,SSH,SSL,systemd,backups")
                for u in units("bh1")+units("bh2"):
                    print("SERVICE",u,sysprop(u,"ActiveState"),sysprop(u,"UnitFileState"))
            elif a.command=="optimizer":
                before=shutil.disk_usage("/").free
                run("apt-get","clean",timeout=60)
                guard()
                print("OPTIMIZER_SUCCESS")
                print("FREE_DISK_CHANGE_MB",round((shutil.disk_usage("/").free-before)/10**6,2))
            else:
                for u in [XUI]+units("bh1")+units("bh2"):
                    rows=run("journalctl","-u",u,"-p","warning","--since","24 hours ago","-n","50","-o","json","--no-pager")
                    print("WARNINGS",u,"last_24h_count_up_to_50="+str(sum(line.startswith("{") for line in rows.splitlines())))
        return
    with open("/run/solo-direct-operator-v2.lock","a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        if a.command=="switch":
            target=a.target or input("primary or standby: ").strip()
            need(target in PORTS,"Invalid destination");switch(target)
        elif a.command=="replace":
            stage_replace(a.target or input("Fresh foreign public IPv4: ").strip())
        elif a.command=="standby-off":standby_off()

if __name__=="__main__":
    try: main()
    except (RuntimeError,OSError,ValueError,KeyError,subprocess.SubprocessError,sqlite3.Error) as e:
        print("SOLO_OPERATOR_STOP:",str(e)[:200],file=sys.stderr);sys.exit(2)
