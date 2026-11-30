#!/usr/bin/env python3
"""Maya4 Solo operator V2: permanent single-primary rotation."""
import argparse
import fcntl
import getpass
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys

GUARD=Path("/root/maya4-solo-v1/maya4_solo_migration_v1.py")
PORTS={"primary":21001}
IRAN="5.10.249.206"
ENGINE=Path("/opt/solo-backhaul/operator-v2/maya4_rotation_v2.py")
ENGINE_BLOB="c4e04422872775611bfd95b0a17d296649a7dd01"
UNITS=("x-ui.service","dual-ha-backhaul.service","dual-ha-backhaul-router.service","dual-ha-backhaul-tls.service","bh4-backhaul-guard.service","dual-ha-v3-guard.service")
LOCK="/run/solo-direct-operator-v2.lock"

def need(ok,msg):
    if not ok:raise RuntimeError(msg)

def run(*a,timeout=60):
    return subprocess.run(a,stdin=subprocess.DEVNULL,capture_output=True,text=True,check=True,timeout=timeout).stdout.strip()

def migration():
    spec=importlib.util.spec_from_file_location("maya4_migration",GUARD)
    m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);return m

def engine():
    need(ENGINE.is_file() and not ENGINE.is_symlink() and ENGINE.stat().st_uid==0,"Rotation engine missing")
    raw=ENGINE.read_bytes()
    need(hashlib.sha1(("blob "+str(len(raw))+"\0").encode()+raw).hexdigest()==ENGINE_BLOB,"Rotation engine version mismatch")
    spec=importlib.util.spec_from_file_location("maya4_rotation",ENGINE)
    m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);return m

def prop(unit,key):return run("systemctl","show",unit,"-p",key,"--value")

def guard():
    engine().verify_baseline(migration())
    print("MAYA4_TRANSPORT_FINGERPRINT_UNCHANGED",flush=True)

def configs():
    m=migration();m.identity()
    raw,tpl,live,port=m.configs()
    need(port==21001,"Unexpected Maya4 Solo route")
    return raw,tpl,live,"primary"

def meta(which):
    need(which=="primary","Replacement lane not provisioned")
    return {"foreign_ip":engine().current_ip()}

def preflight():
    configs()
    for u in ("dual-ha-v2-gateway.service","dual-ha-v2-health.service","dual-ha-v2-health.timer","dual-ha-mieru.service"):
        need(prop(u,"ActiveState") in ("inactive","failed"),"Legacy service active: "+u)
    guard()

def status():
    preflight()
    print("IRAN_NODE maya4 IRAN_IP "+IRAN)
    print("FOREIGN_CONFIGURED_IP "+meta("primary")["foreign_ip"])
    print("MODE SOLO_DIRECT")
    print("XRAY_ACTIVE_SOCKS_PORT 21001")
    print("SOLO_ACTIVE primary")
    print("STANDBY_SERVICE NOT_REQUIRED")
    print("REPLACEMENT_SLOT PERMANENT_REPLACE")
    print("UPTIME",run("uptime","-p"))
    disk=shutil.disk_usage("/")
    print("DISK_FREE_GB",round(disk.free/10**9,2),"DISK_TOTAL_GB",round(disk.total/10**9,2))
    for u in UNITS:print("SERVICE",u,prop(u,"ActiveState"))

def health_metrics(text):
    code,size,speed=text.strip().split()
    size=float(size);speed=float(speed)
    need(code=="200" and size==5000000 and math.isfinite(speed) and speed>0,"Incomplete download")
    return speed*8/1000000

def health():
    configs()
    vpn_ready="xray" in run("ss","-Hlnpt","( sport = :443 )",timeout=5).lower()
    print("VPN port: 443 - "+("LISTENING" if vpn_ready else "NOT VERIFIED"),flush=True)
    base=["curl","-q","-4","--noproxy","","--socks5-hostname","127.0.0.1:21001","--connect-timeout","5","--max-time","15","-fsS"]
    try:
        trace=run(*base,"-w","\nDASH_TTFB=%{time_starttransfer}\n","https://www.cloudflare.com/cdn-cgi/trace",timeout=18)
        ips=[x[3:] for x in trace.splitlines() if x.startswith("ip=")]
        timing=[float(x.split("=",1)[1]) for x in trace.splitlines() if x.startswith("DASH_TTFB=")]
        need(ips==[meta("primary")["foreign_ip"]] and len(timing)==1 and math.isfinite(timing[0]) and timing[0]>0,"Egress verification failed")
    except (OSError,ValueError,RuntimeError,subprocess.SubprocessError):
        print("Connection: FAILED\nInternet: NOT VERIFIED\nHTTPS response: N/A\nDownload speed: N/A\nHealth: FAILED",flush=True);raise
    print("Connection: CONNECTED\nInternet: HTTPS VERIFIED",flush=True)
    print("HTTPS response: "+str(round(timing[0]*1000))+" ms",flush=True)
    speed_ok=False
    try:
        result=run(*base,"--max-time","25","--max-filesize","5000000","-o","/dev/null","-w","%{http_code} %{size_download} %{speed_download}","https://speed.cloudflare.com/__down?bytes=5000000",timeout=28)
        print("Download speed: "+format(health_metrics(result),".2f")+" Mbps (5 MB sample)",flush=True);speed_ok=True
    except (OSError,ValueError,RuntimeError,subprocess.SubprocessError):
        print("Download speed: N/A (test incomplete)",flush=True)
    if not vpn_ready:
        print("Health: FAILED (VPN listener missing)",flush=True);raise RuntimeError("VPN listener missing")
    print("Health: "+("HEALTHY" if speed_ok else "PARTIAL (speed unavailable)"),flush=True)

def audit():
    preflight()
    print("KEEP_ALL=/etc/dual-ha,/opt/dual-ha,x-ui,firewall,SSH,SSL,systemd,backups")
    for u in (*UNITS,"dual-ha-mieru.service","dual-ha-v2-gateway.service","dual-ha-v2-health.service"):
        print("SERVICE",u,prop(u,"ActiveState"),prop(u,"UnitFileState"))

def optimize():
    preflight()
    before=shutil.disk_usage("/").free
    run("apt-get","clean",timeout=60)
    guard()
    print("OPTIMIZER_SUCCESS")
    print("FREE_DISK_CHANGE_MB",round((shutil.disk_usage("/").free-before)/10**6,2))

def logs():
    for u in UNITS:
        rows=run("journalctl","-u",u,"-p","warning","--since","24 hours ago","-n","50","-o","json","--no-pager")
        print("WARNINGS",u,"last_24h_count_up_to_50="+str(sum(x.startswith("{") for x in rows.splitlines())))

def self_test():
    assert health_metrics("200 5000000 1000000")==8
    for bad in ("200 4999999 1000000","404 5000000 1000000","200 5000000 nan","200 5000000 0"):
        try:health_metrics(bad)
        except (RuntimeError,ValueError):pass
        else:raise AssertionError("Invalid sample accepted")
    engine().self_test()
    assert meta("primary")["foreign_ip"]==engine().current_ip()
    try:meta("standby")
    except RuntimeError:pass
    else:raise AssertionError("Unprovisioned standby accepted")
    print("MAYA4_OPERATOR_SELF_TEST=PASS")

def main():
    os.umask(0o077);need(os.geteuid()==0,"Root required")
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("command",nargs="?",default="menu",choices=("menu","status","health","audit","optimizer","logs","standby-check","self-test","replace","rotation-preflight"))
    p.add_argument("target",nargs="?")
    p.add_argument("--request-stdin",action="store_true")
    a=p.parse_args()
    if a.command=="self-test":self_test();return
    if a.command=="rotation-preflight":engine().validate_local(migration());return
    if a.command=="menu":
        status()
        print("1) Status  2) Health  3) Replace Foreign Permanently  5) Optimizer  6) Audit  8) Logs  0) Exit")
        c=input("dual > ").strip()
        if c=="0":return
        names={"1":"status","2":"health","3":"replace","5":"optimizer","6":"audit","8":"logs"}
        need(c in names,"Option unavailable until replacement lane is provisioned")
        a.command=names[c]
        if a.command=="optimizer":need(input("Type OPTIMIZE: ").strip()=="OPTIMIZE","Cancelled")
    with open(LOCK,"a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        if a.command=="standby-check":print("STANDBY_SERVICE NOT_REQUIRED")
        elif a.command=="replace":
            if a.request_stdin:
                request=json.loads(sys.stdin.buffer.readline(4097))
                need(set(request)=={"target","password","fingerprint"},"Invalid replacement input")
                target,password,fingerprint=request["target"],request["password"],request["fingerprint"]
            else:
                target=a.target or input("New foreign IPv4: ").strip()
                fingerprint=input("Verified ED25519 SHA256 host fingerprint: ").strip()
                password=getpass.getpass("New root password: ")
                need(input("Replace current foreign permanently? Type YES: ").strip()=="YES","Cancelled")
            engine().rotate(target,password,fingerprint,migration())
        else:{"status":status,"health":health,"audit":audit,"optimizer":optimize,"logs":logs}[a.command]()

if __name__=="__main__":
    try:main()
    except (RuntimeError,OSError,ValueError,subprocess.SubprocessError) as e:
        print("SOLO_OPERATOR_STOP:",str(e)[:160],file=sys.stderr);sys.exit(2)
