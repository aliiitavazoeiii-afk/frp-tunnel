#!/usr/bin/env python3
"""Read-only tunnel inventory and non-disruptive cleanup for Maya Iran nodes.

This is NOT a generic server optimizer. Never modifies kernel TCP settings,
routing, x-ui/Xray, firewall, Backhaul transport, service units or credentials.
"""
from __future__ import annotations
import argparse
import datetime
import ipaddress
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

KNOWN_IRAN = {
    "94.184.4.38": "maya1",
    "185.215.230.221": "maya3",
    "5.10.249.206": "maya4",
}
BUNDLE = Path("/etc/dual-ha/backhaul-bundle.env")
SERVICES = (
    "x-ui.service",
    "dual-ha-v2-gateway.service",
    "dual-ha-v2-health.service",
    "dual-ha-backhaul.service",
    "dual-ha-backhaul-tls.service",
    "dual-ha-backhaul-router.service",
    "maya1-next-bh1-backhaul.service",
    "maya1-next-bh1-router.service",
    "maya1-next-bh1-tls.service",
    "maya1-next-bh2-backhaul.service",
    "maya1-next-bh2-router.service",
    "maya1-next-bh2-tls.service",
)

class Stop(RuntimeError):
    pass

def call(*args, timeout=12):
    try:
        return subprocess.run(list(args), stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Stop("command unavailable: "+args[0]) from exc

def identity():
    if os.geteuid() != 0:
        raise Stop("Run with sudo on an Iran tunnel host")
    if BUNDLE.is_symlink() or not BUNDLE.is_file():
        raise Stop("Original Backhaul identity missing; no operation authorized")
    try:
        stat=BUNDLE.stat()
        if stat.st_mode & 0o077:
            raise Stop("Backhaul bundle must not be readable by group/others")
        result={}
        for line in BUNDLE.read_text(encoding="utf-8").splitlines():
            if line.startswith(("BH_IRAN_IP=", "BH_FOREIGN_IP=")):
                key,value=line.split("=",1)
                result[key]=value.strip("'\"")
        iran=result.get("BH_IRAN_IP")
        foreign=result.get("BH_FOREIGN_IP")
        if iran not in KNOWN_IRAN:
            raise Stop("Unknown Iran host identity in bundle")
        if foreign and (ipaddress.ip_address(foreign).version!=4 or
                        not ipaddress.ip_address(foreign).is_global):
            raise Stop("Invalid recorded foreign IP")
        # Must be the live machine, not a copied config on a different VPS.
        iface=call("ip","-j","-4","address","show",timeout=8)
        if iface.returncode:
            raise Stop("Cannot establish local IPv4 identity")
        addresses={
            record.get("local")
            for nic in json.loads(iface.stdout)
            for record in nic.get("addr_info",[])
            if record.get("family")=="inet"
        }
        if iran not in addresses:
            raise Stop("Bundle Iran IP does not exist on this host; check NAT or wrong node")
        return KNOWN_IRAN[iran],iran,foreign or "unrecorded"
    except (ValueError,TypeError,KeyError,UnicodeError) as exc:
        raise Stop("Cannot inspect original Backhaul identity") from exc

def state(unit):
    result=call("systemctl","is-active",unit,timeout=5)
    return result.stdout.strip() or "unknown"

def active_snapshot():
    relevant={s:state(s) for s in SERVICES}
    if relevant["x-ui.service"]!="active":
        raise Stop("x-ui is not running; optimizer refuses any change")
    if not any(relevant[s]=="active" for s in SERVICES[1:]
               if ("backhaul" in s or "gateway" in s)):
        raise Stop("No known Backhaul/gateway service active; stop")
    return relevant

def overview():
    name,ip,foreign=identity()
    print("=== SOLO OPS / SAFE TUNNEL STATUS ===")
    print("IRAN_NODE",name,"IRAN_IP",ip,"FOREIGN_RECORDED_IP",foreign)
    up=call("uptime","-p")
    print("UPTIME",up.stdout.strip() if up.returncode==0 else "unknown")
    disk=shutil.disk_usage("/")
    print("DISK_FREE_GB",round(disk.free/1e9,2),"DISK_TOTAL_GB",round(disk.total/1e9,2))
    print("MEM_AVAILABLE_KB",next((x.split()[1] for x in
          Path("/proc/meminfo").read_text().splitlines()
          if x.startswith("MemAvailable:")),"unknown"))
    for unit in SERVICES:
        current=state(unit)
        if current == "active":
            print("SERVICE",unit,"ACTIVE")
        elif current not in ("inactive","unknown"):
            print("SERVICE",unit,current.upper())
    for item in ("/proc/pressure/memory","/proc/pressure/io"):
        path=Path(item)
        if path.is_file():
            line=path.read_text().splitlines()[0]
            print("PSI",path.name,line[:155])
    print("XUI_OR_TRANSPORT_CHANGED=NO")

def size_tree(path,max_entries=3000):
    total=0
    count=0
    for root,dirs,files in os.walk(path,followlinks=False):
        dirs[:]=[d for d in dirs if not Path(root,d).is_symlink()]
        for file in files:
            try:
                entry=Path(root,file)
                if entry.is_symlink() or not entry.is_file():
                    continue
                total+=entry.stat().st_size
                count+=1
                if count>max_entries:
                    return total,count,True
            except OSError:
                continue
    return total,count,False

def audit():
    overview()
    print("=== NON-DESTRUCTIVE CLEANUP AUDIT ===")
    for path in ("/root","/tmp","/var/tmp","/var/cache/apt/archives",
                 "/var/log/journal","/opt/dual-ha","/etc/dual-ha"):
        root=Path(path)
        if not root.is_dir():
            continue
        sz,n,cut=size_tree(root)
        print("DIRECTORY",path,"sample_GB",round(sz/1e9,3),
              "sample_files",n,"partial" if cut else "complete")
    check=call("dpkg","--audit")
    print("DPKG_AUDIT","OK" if check.returncode==0 and not check.stdout.strip()
          else "REVIEW")
    units=call("systemctl","list-unit-files","--type=service","--no-pager","--no-legend")
    if units.returncode==0:
        unusual=[x.split()[0] for x in units.stdout.splitlines()
                 if any(k in x.lower() for k in ("dual-","maya","backhaul","mieru",
                                                 "naive","trust","frp"))]
        print("TUNNEL_NAMED_UNIT_FILES", ",".join(unusual[:65]) or "none")
    print("CLEANUP_CONCLUSION=NO_FILE_DELETED; no inactive unit deemed safe without live dependency graph")
    print("KEEP_ALL=/etc/dual-ha,/opt/dual-ha,x-ui,iptables/ufw configs,SSH keys,SSL,systemd units,backup snapshots")

def health():
    overview()
    print("=== HTTPS / SOCKS HEALTH (READ ONLY) ===")
    candidates=(18080,21001,21101,21002,21102)
    active=0
    for port in candidates:
        try:
            response=call("curl","-q","-4","--noproxy","",
                "--socks5-hostname","127.0.0.1:"+str(port),
                "--connect-timeout","4","--max-time","9",
                "-fsS","https://www.cloudflare.com/cdn-cgi/trace",timeout=12)
        except Stop:
            print("SOCKS",port,"CURL_UNAVAILABLE")
            continue
        if response.returncode:
            print("SOCKS",port,"NOT_VERIFIED")
            continue
        found=next((x[3:] for x in response.stdout.splitlines()
                    if x.startswith("ip=")),None)
        if found:
            try:
                ip=ipaddress.ip_address(found)
                if ip.version==4 and ip.is_global:
                    print("SOCKS",port,"HTTPS_PASS_EGRESS",found)
                    active+=1
                else:
                    print("SOCKS",port,"INVALID_PUBLIC_EGRESS")
            except ValueError:
                print("SOCKS",port,"INVALID_PUBLIC_EGRESS")
        else:
            print("SOCKS",port,"NO_IP_TRACE")
    print("VERIFIED_SOCKS_PATHS",active)
    print("NOTE=HTTPS validation alone cannot prove filtering resistance or video quality")

def optimizer():
    identity()
    prior=active_snapshot()
    before=shutil.disk_usage("/").free
    print("OPTIMIZER_PREFLIGHT=PASS; ONLY APT DOWNLOAD CACHE")
    # apt-get clean removes downloaded package archives only. No package
    # installation, upgrade, autoremove, service restart or transport edit.
    process=call("apt-get","clean",timeout=45)
    if process.returncode:
        raise Stop("apt cache clean failed; no network settings changed")
    after=active_snapshot()
    if any(v=="active" and after.get(k)!="active" for k,v in prior.items()):
        raise Stop("An existing service stopped unexpectedly after optimizer")
    free=shutil.disk_usage("/").free
    print("OPTIMIZER_SUCCESS=APT_CACHE_ONLY")
    print("FREE_DISK_CHANGE_MB",round((free-before)/1e6,1))
    print("NETWORK_SYSCTL_FIREWALL_XUI_TUNNEL_RESTARTS=NONE")
    print("NO_ZERO_LATENCY_OR_PERMANENT_SPEED_BOOST_CLAIM=TRUE")

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command",choices=("status","health","audit","optimize"))
    args=parser.parse_args()
    if args.command=="status":
        overview()
    elif args.command=="health":
        health()
    elif args.command=="audit":
        audit()
    elif args.command=="optimize":
        optimizer()

if __name__=="__main__":
    try:
        main()
    except (Stop,OSError,ValueError,json.JSONDecodeError) as exc:
        print("SOLO_OPS_STOP",str(exc)[:280],file=sys.stderr)
        sys.exit(2)
