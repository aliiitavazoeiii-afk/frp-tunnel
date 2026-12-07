#!/usr/bin/env python3
"""Explicit promotion of an already provisioned Maya3 candidate.
No provisioning, SSH enrollment, protocol edits or firewall changes.
Keep the old route available until a separate operator-confirmed retirement.
"""
import argparse
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

OLD=Path("/opt/solo-backhaul/operator-v2/maya3_solo_operator_v2.py")
OLD_BLOB="7e0628356645b02e2d17cd2abad62a3ab50c48e7"
STATE=Path("/etc/solo-backhaul/maya3-primary-v3.json")
LOCK=Path("/run/solo-direct-operator-v2.lock")
NEW="82.152.132.206"
PREVIOUS="152.237.230.140"
PORTS={"primary":21002}
AGENT=Path("/usr/local/sbin/hesab-vpn-dash-agent")

def need(ok,msg):
    if not ok:raise RuntimeError(msg)

def blob(raw):
    return hashlib.sha1(("blob "+str(len(raw))+"\0").encode()+raw).hexdigest()

def old_operator():
    need(OLD.is_file() and not OLD.is_symlink() and OLD.stat().st_uid==0,"Original operator absent")
    need(blob(OLD.read_bytes())==OLD_BLOB,"Unexpected original operator version")
    spec=importlib.util.spec_from_file_location("maya3_previous_operator",OLD)
    m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
    return m

def digest(path):
    h=hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda:f.read(65536),b""):h.update(chunk)
    return h.hexdigest()

def capture(op):
    folder=op.ROOT
    files={}
    for p in sorted(folder.rglob("*")):
        need(not p.is_symlink(),"Unexpected symlink in active lane")
        if p.is_dir():continue
        need(p.is_file(),"Unexpected lane file")
        files[str(p)]=digest(p)
    units={}
    for u in op.units("bh2"):
        need(op.sysprop(u,"ActiveState")=="active","New lane inactive")
        pid=op.sysprop(u,"MainPID")
        need(pid.isdigit() and int(pid)>0,"Missing lane process")
        units[u]={"definition":hashlib.sha256(subprocess.check_output(["systemctl","cat",u],timeout=10)).hexdigest(),
                  "executable":digest("/proc/"+pid+"/exe")}
    return {"files":files,"units":units}

def state():
    need(STATE.is_file() and not STATE.is_symlink(),"Promotion not committed")
    need(STATE.stat().st_uid==0 and not STATE.stat().st_mode&0o077,"Invalid role manifest permissions")
    d=json.loads(STATE.read_text())
    need(d.get("primary")==NEW and d.get("previous")==PREVIOUS and d.get("lane")=="bh2","Unexpected role manifest")
    return d

def meta(role):
    need(role=="primary","No configured standby")
    d=state()
    m=old_operator().meta("standby")
    need(m["foreign_ip"]==d["primary"],"Active lane identity differs")
    return m

def configs():
    state()
    raw,t,l,role=old_operator().configs()
    need(role=="standby","Persistent route is not the promoted lane")
    return raw,t,l,"primary"

def verify():
    d=state();op=old_operator()
    configs();meta("primary")
    need(capture(op)==d["baseline"],"Promoted transport fingerprint differs")
    print("SOLO_TRANSPORT_FINGERPRINT_UNCHANGED",flush=True)
    return op

def probe():
    op=verify()
    op.probe("standby")
    print("EGRESS_VERIFIED primary "+NEW,flush=True)

def write_state(op,d):
    STATE.parent.mkdir(mode=0o700,exist_ok=True)
    need(not STATE.parent.is_symlink(),"Unexpected state directory")
    op.atomic(STATE,(json.dumps(d,sort_keys=True,indent=2)+"\n").encode(),0o600)

def promote():
    need(os.geteuid()==0,"Root required")
    op=old_operator()
    if STATE.exists():
        probe();print("ALREADY_ON primary");return
    need(op.meta("primary")["foreign_ip"]==PREVIOUS,"Unexpected previous foreign")
    need(op.meta("standby")["foreign_ip"]==NEW,"Unexpected candidate foreign")
    op.local_preflight()
    op.probe("standby")
    before=capture(op)
    op.switch("standby")
    need(op.configs()[3]=="standby","Production route not switched")
    need(capture(op)==before,"Candidate transport changed during cutover")
    op.probe("standby")
    for u in op.units("bh2"):
        need(op.sysprop(u,"UnitFileState")=="enabled","New lane not enabled for boot")
    write_state(op,{"primary":NEW,"previous":PREVIOUS,"lane":"bh2","baseline":before,"retired":False})
    print("SOLO_PRIMARY "+NEW)
    print("SOLO_ACTIVE primary")
    print("PREVIOUS_PRIMARY_RETAINED_FOR_ROLLBACK=TRUE")
    print("SUCCESS=MAYA3_PRIMARY_PROMOTED")

def retire():
    op=verify();d=state()
    op.probe("standby")
    if d["retired"]:
        print("ALREADY_RETIRED");return
    allowed=set(op.units("bh1"))
    for u in allowed:
        for k in ("RequiredBy","BoundBy","ConsistsOf","PropagatesStopTo","TriggeredBy","WantedBy"):
            deps=set(op.sysprop(u,k).split())
            need(not deps-(allowed|({"multi-user.target"} if k=="WantedBy" else set())),"External dependency on previous lane: "+k)
    op.check_no_socks("primary")
    op.confirm("RETIRE "+PREVIOUS)
    states=op.lane_states("bh1")
    try:
        op.run("systemctl","stop",*op.units("bh1"))
        op.run("systemctl","disable",*op.units("bh1"))
        probe()
        d["retired"]=True
        write_state(op,d)
        print("SUCCESS=MAYA3_PREVIOUS_PRIMARY_RETIRED")
        print("OLD_FOREIGN_FILES_UNCHANGED=TRUE")
    except BaseException:
        op.restore_lane(states)
        raise

def status():
    d=state();op=verify()
    print("IRAN_NODE maya3 IRAN_IP 185.215.230.221")
    print("XRAY_ACTIVE_SOCKS_PORT 21002")
    print("MODE SOLO_DIRECT")
    print("ACTIVE_BACKHAUL BH2")
    print("FOREIGN_CONFIGURED_IP "+NEW)
    print("SOLO_PRIMARY "+NEW)
    print("SOLO_STANDBY UNCONFIGURED")
    print("SOLO_ACTIVE primary")
    print("REPLACEMENT_SLOT NOT_CONFIGURED")
    for u in op.units("bh2"):print("SERVICE "+u+" "+op.sysprop(u,"ActiveState"))
    print("PREVIOUS_PRIMARY "+PREVIOUS+" "+("retired" if d["retired"] else "retained"))

def main():
    os.umask(0o077)
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("action",nargs="?",default="status",choices=["promote","retire","status","health","standby-check"])
    a=p.parse_args()
    need(os.geteuid()==0,"Root required")
    with LOCK.open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        if a.action=="promote":promote()
        elif a.action=="retire":retire()
        elif a.action=="health":probe()
        elif a.action=="standby-check":
            status();print("standby UNCONFIGURED")
        else:status()

if __name__=="__main__":
    try:main()
    except (RuntimeError,OSError,ValueError,KeyError,subprocess.SubprocessError) as e:
        print("MAYA3_PRIMARY_STOP:",str(e)[:200],file=sys.stderr)
        sys.exit(2)
