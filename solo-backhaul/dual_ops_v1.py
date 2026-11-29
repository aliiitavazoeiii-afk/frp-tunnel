#!/usr/bin/env python3
"""Conservative operational menu for an existing Maya Backhaul (sudo dual).

The original dual executable is preserved by the installer. This menu never
changes 443, REALITY, XUI, Backhaul transport, or baseline performance tuning.
"""
from __future__ import annotations
import argparse
import hashlib
import ipaddress
import os
from pathlib import Path
import subprocess
import sys

import ops_inventory_v1 as inventory
import manual_standby_v1 as standby

LEGACY = Path("/opt/dual-ha/helper")
OLD_AUTO = LEGACY / "dual_auto.py"
OLD_ENGINE = LEGACY / "dual.py"
OLD_SWAP = LEGACY / "dual_swap_v3.py"
PINNED_GIT_BLOBS = {
    "dual_auto.py": "a863a1e92590c94c4b458ad9882d164c964375be",
    "dual_swap_v3.py": "6c22af1f2e3c08feba2a49668976975530f0ca69",
}

def git_blob_sha(path):
    raw=path.read_bytes()
    return hashlib.sha1(("blob "+str(len(raw))+"\0").encode()+raw).hexdigest()

def require(ok,why):
    if not ok:
        raise inventory.Stop(why)

def replacement_preflight(ip):
    # The validated legacy V3 one-password rotation ONLY supports this exact
    # two-role gateway layout. Do not invoke it on SOLO direct Backhaul, the
    # Maya1 staged ports 21101/21102 or arbitrary standby topologies.
    candidate=ipaddress.ip_address(ip)
    require(candidate.version==4 and candidate.is_global,
            "New foreign must be a public IPv4")
    node,iran,old=inventory.identity()
    require(str(candidate)!=old and str(candidate)!=iran,
            "New foreign must differ from current endpoints")
    for p in (OLD_AUTO,OLD_ENGINE,OLD_SWAP):
        require(p.is_file() and not p.is_symlink(),
                "Verified legacy V3 replacement code unavailable: "+p.name)
    for p in (OLD_AUTO,OLD_SWAP):
        require(git_blob_sha(p)==PINNED_GIT_BLOBS[p.name],
                "Installed legacy replacement engine does not match reviewed source: "+p.name)
    auto=OLD_AUTO.read_text(encoding="utf-8")
    swap=OLD_SWAP.read_text(encoding="utf-8")
    require("def authorize_new(" in auto and
            "def rotate_backhaul(" in auto and
            "StrictHostKeyChecking=yes" in OLD_ENGINE.read_text(encoding="utf-8") and
            "def rotate(role, new_ip):" in swap,
            "Existing V3 helper differs from reviewed source; no replacement")
    require(inventory.state("dual-ha-mieru.service")=="active",
            "Legacy V3 foreign installer requires actual Mieru survivor, not replacement Backhaul2")
    require(inventory.state("dual-ha-v2-health.service")=="active"
            and inventory.state("dual-ha-v2-gateway.service")=="active",
            "Legacy V3 needs healthy two-carrier gateway; SOLO direct mode unsupported")
    # Require xray still points to this exact HAProxy gateway.
    standby.xray_routes_gateway()
    live=standby.rows()
    expected={"backhaul":"127.0.0.1:21001",
              "mieru":"127.0.0.1:21002"}
    for backend,addr in expected.items():
        row=live[backend]
        require(row.get("addr")==addr and
                row.get("status","").startswith("UP"),
                "V3 primary/secondary port or health mismatch: "+backend)
    require(str(candidate)!=old,
            "New foreign matches old active Backhaul")
    print("V3_TWO_ROLE_REPLACEMENT_PREFLIGHT=PASS")
    print("IRAN",node,iran,"OLD_BACKHAUL",old,"NEW_FOREIGN",candidate)
    print("APPROVED_V3_ONE_PASSWORD_INSTALLER_WILL_REQUIRE_SSH_FINGERPRINT")
    print("SURVIVOR_HEALTH_AND_FINAL_CUTOVER_ARE_CHECKED_BY_ORIGINAL_V3_ENGINE")
    return str(candidate)

def replace(new_ip=None):
    if not sys.stdin.isatty():
        raise inventory.Stop("Foreign replacement requires an interactive TTY")
    ip=new_ip or input("NEW foreign PUBLIC IPv4: ").strip()
    ip=replacement_preflight(ip)
    print("Original Backhaul remains until candidate testing and explicit cutover.")
    print("No changes to XUI/REALITY; candidate SSH password entered privately.")
    confirmation="STAGE REPLACE "+ip
    if input("Type '"+confirmation+"' to begin: ").strip()!=confirmation:
        print("CANCELLED_NO_CHANGES")
        return
    # Reviewed dual_auto.py performs password-based key setup, stage tests,
    # guarded foreign replacement and best-effort rollback. It asks for the
    # host-key fingerprint to be independently verified in the VPS console.
    result=subprocess.run(["/usr/bin/python3",str(OLD_AUTO),"backhaul",ip],
                          check=False)
    if result.returncode:
        raise inventory.Stop("Existing V3 installer returned nonzero; inspect rollback journal")
    print("FOREIGN_REPLACEMENT_SCRIPT_EXITED_SUCCESS")
    inventory.overview()

def logs():
    inventory.identity()
    print("=== Last operational warnings (redacted) ===")
    for name in ("dual-ha-v2-gateway.service",
                 "dual-ha-backhaul.service",
                 "dual-ha-v2-health.service"):
        result=inventory.call("journalctl","-u",name,
                              "-n","15","--no-pager","-o","short-iso")
        if result.returncode:
            continue
        print("SERVICE",name)
        for line in result.stdout.splitlines():
            if any(k in line.lower() for k in (
                "token","private","secret","password","uuid",
                "ws_control_path","ws_tunnel_path","reality")):
                continue
            print(line[:200])

def menu():
    options=(
        "\n================== DUAL / SOLO OPS ==================",
        "[1] Status & public IPs (read only)",
        "[7] HTTPS tunnel health probes (read only)",
        "[2] Optimizer (safe apt-cache cleanup + health)",
        "[3] Replace foreign Backhaul (V3-compatible topology ONLY)",
        "[4] Switch primary / standby (pre-provisioned gateway ONLY)",
        "[5] Cleanup audit (NO deletion of unknown files)",
        "[6] Last tunnel service warnings",
        "[0] Exit",
        "====================================================="
    )
    while True:
        inventory.overview()
        print("\n".join(options))
        choice=input("dual > ").strip()
        try:
            if choice=="0":
                return
            if choice=="1":
                inventory.overview()
            elif choice=="2":
                inventory.optimizer()
            elif choice=="3":
                replace()
            elif choice=="4":
                destination=input("Route for NEW sessions (primary/standby): ").strip()
                require(destination in ("primary","standby"),
                        "Enter primary or standby")
                standby.switch(destination)
            elif choice=="5":
                inventory.audit()
            elif choice=="6":
                logs()
            elif choice=="7":
                inventory.health()
            else:
                print("Choose 0-7")
        except (inventory.Stop,OSError,ValueError,TypeError,
                subprocess.TimeoutExpired) as exc:
            print("STOP",str(exc)[:280],file=sys.stderr)

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    subs=parser.add_subparsers(dest="command")
    for cmd in ("status","health","audit","optimizer","standby-check","logs"):
        subs.add_parser(cmd)
    rotation=subs.add_parser("replace")
    rotation.add_argument("ip",nargs="?")
    sw=subs.add_parser("switch")
    sw.add_argument("destination",choices=("primary","standby"))
    args=parser.parse_args()
    require(os.geteuid()==0,"Run sudo dual on the Iran host")
    if args.command=="status":
        inventory.overview()
    elif args.command=="health":
        inventory.health()
    elif args.command=="audit":
        inventory.audit()
    elif args.command=="optimizer":
        inventory.optimizer()
    elif args.command=="standby-check":
        standby.preflight()
    elif args.command=="replace":
        replace(args.ip)
    elif args.command=="switch":
        standby.switch(args.destination)
    elif args.command=="logs":
        logs()
    else:
        require(sys.stdin.isatty(),"Non-interactive usage: sudo dual status")
        menu()

if __name__=="__main__":
    try:
        main()
    except (inventory.Stop,OSError,ValueError,TypeError,
            subprocess.TimeoutExpired) as exc:
        print("DUAL_SOLO_OPS_STOP",str(exc)[:300],file=sys.stderr)
        sys.exit(2)
