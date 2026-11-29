#!/usr/bin/env python3
"""Guarded manual primary/standby switch for EXISTING dual HAProxy gateway.

Does not provision any foreign host, install a standby, change XUI/REALITY, or
alter Backhaul protocol/binaries. Requires *two PRE-EXISTING and tested*
distinct reverse Backhaul lanes and a root-only explicit operator manifest.
No auto failover, no mid-connection TCP migration. Temporary (runtime) routing
choice reverts on HAProxy restart/reboot; use sudo dual status afterwards.
"""
from __future__ import annotations
import argparse
import csv
import fcntl
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time

from ops_inventory_v1 import identity, state, Stop, KNOWN_IRAN

CONFIG=Path("/etc/solo-backhaul/manual-standby-v1.json")
SOCK=Path("/run/dual-ha-v2/haproxy.sock")
LOCK=Path("/run/solo-backhaul-manual-switch.lock")
JOURNAL=Path("/var/lib/solo-backhaul/manual-switch-v1.json")
GATEWAY_SERVICE="dual-ha-v2-gateway.service"
AUTO_SERVICE="dual-ha-v2-health.service"
ALLOWED_BACKENDS=frozenset(("backhaul","mieru"))
TARGETS=(
    ("https://www.cloudflare.com/cdn-cgi/trace", "trace"),
    ("https://api.ipify.org", "plain"),
)

def required(ok,why):
    if not ok:
        raise Stop(why)

def conf():
    role,iran,primary=identity()
    required(CONFIG.is_file() and not CONFIG.is_symlink(),
             "Standby mapping not provisioned; read the manual-standby guide")
    required(CONFIG.stat().st_mode & 0o077 == 0,
             "Manifest must be chmod 0600; no switch attempted")
    doc=json.loads(CONFIG.read_text(encoding="utf-8"))
    required(doc.get("format")=="SOLO_MANUAL_STANDBY_V1"
             and doc.get("iran_ip")==iran and doc.get("node")==role,
             "Standby manifest identity does not match local Backhaul host")
    p,s=doc.get("primary"),doc.get("standby")
    required(isinstance(p,dict) and isinstance(s,dict),"Missing primary/standby")
    required({p.get("backend"),s.get("backend")}==ALLOWED_BACKENDS,
             "Unexpected HAProxy backend names")
    required(p.get("backend")!=s.get("backend"),"One lane cannot be its own standby")
    required(p.get("port") in (21001,21002,21101,21102) and
             s.get("port") in (21001,21002,21101,21102) and
             p["port"] != s["port"],"Wrong/duplicate SOCKS ports")
    for item in (p,s):
        try:
            ip=ipaddress.ip_address(item["egress_ip"])
            required(ip.version==4 and ip.is_global,"Invalid claimed public egress IP")
        except (TypeError,KeyError,ValueError) as exc:
            raise Stop("Invalid claimed public egress IP") from exc
    required(p.get("egress_ip")!=s.get("egress_ip"),
             "Standby foreign must have independent egress identity")
    required(isinstance(doc.get("foreign_standby_instance"),str) and
             re.fullmatch(r"[a-z0-9_-]{4,80}",doc["foreign_standby_instance"]),
             "Per-Iran foreign standby instance ID missing")
    # This is a declared, externally verified capacity/namespace, not proof.
    required(doc.get("foreign_provisioning_ack")==
             "INDEPENDENT_REVERSE_CLIENT_FOR_THIS_IRAN",
             "No independently provisioned reverse-client acknowledgement")
    return doc

def command(*argv,timeout=22):
    result=subprocess.run(argv,stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True,timeout=timeout)
    if result.returncode:
        raise Stop("HTTPS egress test failed")
    return result.stdout.strip()

def sockcmd(line):
    required(SOCK.is_socket(),"HAProxy control socket absent")
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as conn:
        conn.settimeout(4)
        conn.connect(str(SOCK))
        conn.sendall((line+"\n").encode())
        conn.shutdown(socket.SHUT_WR)
        chunks=[]
        total=0
        while True:
            part=conn.recv(16384)
            if not part:
                break
            chunks.append(part)
            total+=len(part)
            required(total<=1024*1024,"Unexpected HAProxy response size")
    response=b"".join(chunks).decode(errors="replace")
    if line!="show stat":
        required(not re.search(r"unknown|error|invalid|no such|not found|permission",response,re.I),
                 "HAProxy did not accept the state change")
    return response

def rows():
    raw=sockcmd("show stat").splitlines()
    required(bool(raw) and raw[0].startswith("# pxname,"),
             "Unexpected HAProxy stats format")
    names=raw[0][2:].split(",")
    result={}
    for record in csv.DictReader(io.StringIO("\n".join(raw[1:])),fieldnames=names):
        if record.get("pxname")=="dual_egress" and record.get("svname") in ALLOWED_BACKENDS:
            result[record["svname"]]=record
    required(set(result)==ALLOWED_BACKENDS,"Unexpected HAProxy backend list")
    return result

def xray_routes_gateway():
    # A SOLO direct SOCKS path has no HAProxy traffic; never pretend
    # switching HAProxy would affect live customers in that topology.
    candidates=(Path("/usr/local/x-ui/bin/config.json"),
                Path("/usr/local/x-ui/bin/xray-config.json"))
    socks_ports=[]
    seen=False
    for p in candidates:
        if not p.is_file():
            continue
        try:
            obj=json.loads(p.read_text(encoding="utf-8"))
        except (OSError,ValueError):
            raise Stop("Xray config unreadable; cannot prove gateway is active")
        for outbound in obj.get("outbounds",[]):
            if outbound.get("protocol")!="socks":
                continue
            settings=outbound.get("settings",{})
            servers=settings.get("servers",[])
            for srv in servers:
                socks_ports.append(srv.get("port"))
                if srv.get("address") in ("127.0.0.1","localhost") and srv.get("port")==18080:
                    seen=True
    required(seen and socks_ports==[18080],
             "SOLO_DIRECT_OR_MULTIPLE_XRAY_PATHS: HAProxy switch might not switch users; refused")

def test_endpoint(port,expected):
    found=[]
    for url,kind in TARGETS:
        reply=command("curl","-q","-4","--noproxy","",
               "--socks5-hostname","127.0.0.1:"+str(port),
               "--connect-timeout","5","--max-time","14","-fsS",url,timeout=18)
        if kind=="trace":
            matches=re.findall(r"(?m)^ip=(\d{1,3}(?:\.\d{1,3}){3})$",reply)
            required(len(matches)==1,"No unique Cloudflare public egress IP")
            actual=matches[0]
        else:
            actual=reply.strip()
        required(actual==expected,
                 "SOCKS egress IP differs from the verified foreign IP")
        found.append(actual)
    return found[0]

def preflight():
    doc=conf()
    required(state("x-ui.service")=="active","Xray unavailable")
    required(state(GATEWAY_SERVICE)=="active","Gateway unavailable")
    required(state(AUTO_SERVICE)!="active" and
             state("dual-ha-v2-health.timer")!="active",
             "Health controller/timer active and may override manual choice; stop")
    xray_routes_gateway()
    current=rows()
    for alias in ("primary","standby"):
        spec=doc[alias]
        r=current[spec["backend"]]
        required(r["addr"]=="127.0.0.1:"+str(spec["port"]),
                 "Backend points to a different SOCKS port; refusing")
        required(r.get("status","").upper() not in ("DOWN","MAINT","STOPPED"),
                 "Configured "+alias+" is DOWN/maintenance")
        print(alias.upper(),"SOCKS",spec["port"],"HAProxy",r.get("status","?"),
              "EXPECTED_FOREIGN_EGRESS",spec["egress_ip"])
        test_endpoint(spec["port"],spec["egress_ip"])
    print("BOTH_REVERSE_BACKHAUL_PATHS_HTTPS=PASS")
    print("FOREIGN_INSTANCE_CAPACITY_NOT_VERIFIED_FROM_IRAN=TRUE")
    return doc,current

def destination_current(doc,live):
    enabled=[]
    for tag in ("primary","standby"):
        item=live[doc[tag]["backend"]]
        if (item.get("status","").upper().startswith("UP") and
            int(item.get("weight","0") or "0")>0):
            enabled.append(tag)
    if len(enabled)==1:
        return enabled[0]
    return "ambiguous"

def persist_event(doc,before,after):
    JOURNAL.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    event={"format":"SOLO_STANDBY_SWITCH_EVENT_V1",
           "iran_ip":doc["iran_ip"],"prior":before,"current":after,
           "utc":int(time.time()),"runtime_only":True}
    temp=JOURNAL.parent/(JOURNAL.name+".tmp-"+str(os.getpid()))
    fd=os.open(str(temp),os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    with os.fdopen(fd,"w") as stream:
        json.dump(event,stream)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp,JOURNAL)

def switch(to):
    if os.geteuid()!=0 or not sys.stdin.isatty():
        raise Stop("Switch requires an interactive root terminal")
    LOCK.parent.mkdir(parents=True,exist_ok=True)
    with LOCK.open("a+") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        doc,live=preflight()
        before=destination_current(doc,live)
        required(before in ("primary","standby"),
                 "Route not uniquely pinned to one backend; make no changes")
        required(to!=before,"Already on requested endpoint")
        active=doc[to]
        old=doc[before]
        print("SWITCH",doc["node"],before,"->",to,
              "only NEW connections; current TCP streams may reconnect")
        print("ROUTING_CHANGE_IS_RUNTIME_ONLY=YES (reboot may reset)")
        token="SWITCH "+str(doc["node"])+" "+to.upper()
        if input("Type '"+token+"' to confirm: ").strip()!=token:
            print("CANCELLED_NO_CHANGES")
            return
        changed=False
        try:
            # First enable tested replacement, then drain old backend.
            sockcmd("set server dual_egress/"+active["backend"]+" state ready")
            changed=True
            sockcmd("set server dual_egress/"+old["backend"]+" state drain")
            now=rows()
            required(destination_current(doc,now)==to,"Unexpected post-switch HAProxy state")
            for _ in range(2):
                test_endpoint(18080,active["egress_ip"])
            persist_event(doc,before,to)
            print("SUCCESS=MANUAL_STANDBY_SWITCH")
            print("NEW_CONNECTIONS_USE",to)
            print("XUI_TUNNEL_SERVICES_RESTARTED=NO")
            print("EXISTING_TCP_SESSIONS_MAY_NEED_RECONNECT")
        except Exception:
            if changed:
                try:
                    sockcmd("set server dual_egress/"+old["backend"]+" state ready")
                    sockcmd("set server dual_egress/"+active["backend"]+" state drain")
                    print("ROLLBACK=OLD_GATEWAY_BACKEND_RESTORED")
                except Exception:
                    print("URGENT=GATEWAY_ROLLBACK_FAILED; check operator console",file=sys.stderr)
            raise

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command",choices=("check","switch"))
    parser.add_argument("destination",choices=("primary","standby"),nargs="?")
    args=parser.parse_args()
    if args.command=="check":
        doc,live=preflight()
        print("CURRENT_GATEWAY_ROUTE",destination_current(doc,live))
        print("NO_CHANGES_PERFORMED=YES")
    else:
        required(bool(args.destination),"Select primary or standby")
        switch(args.destination)

if __name__=="__main__":
    try:
        main()
    except (Stop,OSError,ValueError,KeyError,TypeError,
            subprocess.TimeoutExpired,BlockingIOError) as exc:
        print("MANUAL_SWITCH_STOP",str(exc)[:280],file=sys.stderr)
        sys.exit(2)
