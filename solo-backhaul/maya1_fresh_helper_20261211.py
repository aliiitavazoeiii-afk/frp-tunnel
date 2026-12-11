#!/usr/bin/env python3
"""Fresh Maya1 single-primary status and health; no changes to live routing."""
import argparse,json,sqlite3,subprocess,sys,os
from pathlib import Path
IP="82.152.132.94"
PORTS={"primary":21101}
UNITS=["maya1-next-bh1-"+x+".service" for x in ("backhaul","router","tls")]
def run(*a,timeout=30):
    return subprocess.check_output(a,text=True,timeout=timeout).strip()
def need(x,msg):
    if not x:raise RuntimeError(msg)
def meta(role):
    need(role=="primary","No standby configured")
    d=json.loads(Path("/etc/dual-ha/maya1-next/bh1/state.json").read_text())
    need(d["iran_ip"]=="5.10.248.238" and d["foreign_ip"]==IP and d["staging_socks"]==21101,"Unexpected lane identity")
    return d
def route_info(cfg,tags):
    outs=[]
    for o in cfg.get("outbounds",[]):
        servers=o.get("settings",{}).get("servers",[])
        if o.get("protocol")=="socks" and len(servers)==1:
            a=servers[0]
            if a.get("address")=="127.0.0.1" and str(a.get("port"))=="21101" and not a.get("users"):
                outs.append(o)
    need(len(outs)==1,"Expected primary SOCKS outbound absent")
    tag=outs[0]["tag"]
    protected={o["tag"] for o in cfg["outbounds"] if o.get("protocol")=="blackhole"}|{"api"}
    for r in cfg.get("routing",{}).get("rules",[]):
        if r.get("outboundTag") in protected:continue
        if r.get("inboundTag") and not tags.intersection(r["inboundTag"]):continue
        need(r.get("outboundTag")==tag and set(r.get("inboundTag",[]))==tags
             and str(r.get("network","")).lower()=="tcp"
             and not (set(r)-{"type","network","inboundTag","outboundTag","ruleTag"}),
             "Unexpected preceding or conditional VPN rule")
        return tag
    raise RuntimeError("VPN routing rule missing")
def configs():
    meta("primary")
    with sqlite3.connect("file:/etc/x-ui/x-ui.db?mode=ro",uri=True) as db:
        rows=db.execute("SELECT value FROM settings WHERE key='xrayTemplateConfig'").fetchall()
        tags_db={str(tag) for tag, in db.execute("SELECT tag FROM inbounds WHERE enable=1 AND port=443")}
    need(len(rows)==1,"Template unavailable")
    raw=rows[0][0];t=json.loads(raw)
    for _ in range(5):
        if isinstance(t,dict) and "xraySetting" in t:
            t=t["xraySetting"]
            if isinstance(t,str):t=json.loads(t)
        else:break
    l=json.loads(Path("/usr/local/x-ui/bin/config.json").read_text())
    tags={i["tag"] for i in l.get("inbounds",[]) if str(i.get("port"))=="443" and i.get("protocol") in ("vless","vmess","trojan","shadowsocks")}
    need(len(tags)==1 and tags==tags_db,"VPN inbound mismatch")
    need(route_info(t,tags)==route_info(l,tags),"Live/template route mismatch")
    return raw,t,l,"primary"

def status():
    configs()
    print("IRAN_NODE maya1 IRAN_IP 5.10.248.238")
    print("MODE SOLO_DIRECT")
    print("ACTIVE_BACKHAUL BH1")
    print("XRAY_ACTIVE_SOCKS_PORT 21101")
    print("FOREIGN_CONFIGURED_IP "+IP)
    print("SOLO_PRIMARY "+IP)
    print("SOLO_STANDBY UNCONFIGURED")
    print("LOAD_BALANCER NOT_CONFIGURED")
    print("HEALTH_CONTROLLER NOT_CONFIGURED")
    print("SOLO_ACTIVE primary")
    print("REPLACEMENT_SLOT NOT_CONFIGURED")
    for u in UNITS+["x-ui.service"]:
        p=subprocess.run(["systemctl","is-active",u],capture_output=True,text=True)
        print("SERVICE",u,p.stdout.strip())
def health():
    configs()
    need("xray" in run("ss","-Hlnpt","( sport = :443 )").lower(),"VPN listener absent")
    for u in UNITS:need(run("systemctl","is-active",u)=="active","Transport service inactive")
    base=["curl","-q","-4fsS","--noproxy","","--socks5-hostname","127.0.0.1:21101","--connect-timeout","5","--max-time","20"]
    need(run(*base,"https://api.ipify.org")==IP,"Unexpected egress")
    print("EGRESS_VERIFIED primary "+IP)
    print("Health: HEALTHY")
def main():
    p=argparse.ArgumentParser()
    p.add_argument("action",nargs="?",default="status",choices=["status","health","audit","standby-check","logs","optimizer"])
    a=p.parse_args()
    if a.action=="health":health()
    elif a.action=="logs":
        for u in UNITS+["x-ui.service"]:
            x=run("journalctl","-u",u,"-p","warning","--since","24 hours ago","-n","50","-o","json","--no-pager")
            print("WARNINGS",u,"last_24h_count_up_to_50="+str(sum(y.startswith("{") for y in x.splitlines())))
    elif a.action=="optimizer":
        import shutil
        before=shutil.disk_usage("/").free
        run("apt-get","clean",timeout=60)
        print("OPTIMIZER_SUCCESS")
        print("FREE_DISK_CHANGE_MB",round((shutil.disk_usage("/").free-before)/1e6,2))
    else:status()
if __name__=="__main__":
    try:main()
    except Exception as e:
        print("MAYA1_CHECK_FAILED:",str(e)[:160],file=sys.stderr);sys.exit(2)
