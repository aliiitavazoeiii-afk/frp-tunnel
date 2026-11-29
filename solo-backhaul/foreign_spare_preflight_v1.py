#!/usr/bin/env python3
"""Read-only preflight for a foreign VPS intended as shared Backhaul standby.

Never provisions services, reads private tokens, moves files, or modifies
existing original Backhaul/VPN. The sole purpose is to detect whether a
single foreign machine can be staged for 3 independent Iran reverse clients.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

IRAN={"94.184.4.38":"maya1",
      "185.215.230.221":"maya3",
      "5.10.249.206":"maya4"}

def run(*argv,timeout=12):
    return subprocess.run(argv,stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
        text=True,timeout=timeout,check=False)

def preflight():
    if os.geteuid()!=0:
        raise RuntimeError("Run as root on the FOREIGN standby VPS only")
    addresses=run("ip","-j","-4","address","show")
    if addresses.returncode:
        raise RuntimeError("Cannot identify foreign host interfaces")
    own={
       x.get("local")
       for nic in json.loads(addresses.stdout)
       for x in nic.get("addr_info",[])
       if x.get("family")=="inet"
    }
    if own & IRAN.keys():
        raise RuntimeError("This is an IRAN node; DO NOT run foreign standby preflight here")
    print("FOREIGN_NODE_INSPECTION_ONLY=YES")
    print("CPU_CORES",os.cpu_count() or "?")
    mem=next((x for x in Path("/proc/meminfo").read_text().splitlines()
              if x.startswith("MemAvailable:")),"unknown")
    print("MEMORY",mem)
    print("DISK_FREE_GB",round(shutil.disk_usage("/").free/1e9,2))
    binary=Path("/opt/dual-ha/bin/backhaul")
    print("BACKHAUL_BINARY_EXISTS",binary.is_file() and not binary.is_symlink())
    print("EXISTING_BACKHAUL_UNITS")
    units=run("systemctl","list-unit-files","--type=service","--no-pager","--no-legend")
    candidates=[
        line.split()[0] for line in units.stdout.splitlines()
        if "backhaul" in line.lower() and
           (".service" in line.split()[0])
    ]
    for name in candidates[:50]:
        active=run("systemctl","is-active",name)
        print("UNIT",name,(active.stdout.strip() or "unknown"))
    print("KNOWN_IRAN_TARGETS",",".join(IRAN.values()))
    print("REQUIRED_DISTINCT_CLIENTS=3")
    print("REQUIRED_PER_IRAN=unique_credentials+config+systemd_service+healthy_WSS_reverse_path")
    print("SHARED_LOCAL_SOCKS=possible_after_load_test_and_policy_review")
    print("EXISTING_BACKHAUL_SERVICE_MODIFIED=NO")
    print("NO_NEW_FOREIGN_PROVISIONING=YES")
    print("NEVER_COPY_SECRET_TOKENS_TO_CHAT_OR_GITHUB")

if __name__=="__main__":
    try:
        preflight()
    except (OSError,ValueError,TypeError,RuntimeError,subprocess.TimeoutExpired) as exc:
        print("FOREIGN_STANDBY_STOP",str(exc)[:280],file=sys.stderr)
        sys.exit(2)
