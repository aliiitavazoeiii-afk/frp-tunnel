#!/usr/bin/env python3
"""Capture Maya4's current exact foreign executable and non-secret transport template.
Preparation only: no services, routes, firewall, SSH authorization or foreign files changed.
"""
import base64
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile
import tomllib

IRAN="5.10.249.206"
GUARD=Path("/root/maya4-solo-v1/maya4_solo_migration_v1.py")
BUNDLE=Path("/etc/dual-ha/backhaul-bundle.env")
PROFILE=Path("/etc/solo-backhaul/maya4-transport-profile")
GUARDS=("bh4-backhaul-guard.service","dual-ha-v3-guard.service")
FIELDS={"token":"__NEW_TOKEN__","ws_control_path":"__NEW_CONTROL_PATH__","ws_tunnel_path":"__NEW_TUNNEL_PATH__"}
REMOTE=r'''
import base64,hashlib,json,os,subprocess
from pathlib import Path
def run(*a):return subprocess.check_output(a,timeout=10).decode().strip()
unit="dual-ha-backhaul-client.service"
assert run("systemctl","is-active",unit)=="active","Backhaul client not running"
assert run("systemctl","is-active","danted.service")=="active","Dante not running"
pid=int(run("systemctl","show",unit,"-p","MainPID","--value"))
assert pid>0
exe=Path("/proc")/str(pid)/"exe"
args=(Path("/proc")/str(pid)/"cmdline").read_bytes().split(b"\0")
assert b"-c" in args and args[args.index(b"-c")+1]==b"/etc/dual-ha/backhaul-foreign.toml","Unexpected live client config"
data=exe.read_bytes()
assert data==Path("/opt/dual-ha/bin/backhaul").read_bytes(),"Installed and running binary differ"
assert 0<len(data)<=40000000 and data[:4]==b"\x7fELF","Invalid binary"
cfg=Path("/etc/dual-ha/backhaul-foreign.toml").read_text()
dante=Path("/etc/danted.conf").read_text()
print(json.dumps({"binary":base64.b64encode(data).decode(),"sha256":hashlib.sha256(data).hexdigest(),
                  "client":cfg,"dante":dante,"architecture":run("uname","-m")}))
'''

def need(ok,message):
    if not ok:raise RuntimeError(message)

def run(*a,timeout=30):
    return subprocess.check_output(a,timeout=timeout).decode().strip()

def parse_bundle(raw):
    result={}
    for line in raw.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):continue
        match=re.fullmatch(r"([A-Z_]+)='([^']*)'",line)
        need(match is not None and match[1] not in result,"Unexpected bundle format")
        result[match[1]]=match[2]
    required={"BH_DOMAIN","BH_IRAN_IP","BH_FOREIGN_IP","BH_TLS_PORT","BH_TOKEN","BH_CONTROL_PATH","BH_TUNNEL_PATH"}
    need(required<=result.keys(),"Missing bundle fields")
    return result

def replace_once(text,old,new):
    need(bool(old) and text.count(old)==1,"Exact client config match required")
    return text.replace(old,new,1)

def sanitize(client,dante,bundle):
    cfg=tomllib.loads(client)["client"]
    need(cfg.get("transport")=="wssmux" and cfg.get("tls_skip_verify") is False,"Unexpected client transport")
    need(cfg.get("remote_addr")==bundle["BH_DOMAIN"]+":"+bundle["BH_TLS_PORT"],"Client target differs from live bundle")
    need(cfg.get("tls_server_name")==bundle["BH_DOMAIN"],"Client TLS identity differs from live bundle")
    for field,key in (("token","BH_TOKEN"),("ws_control_path","BH_CONTROL_PATH"),("ws_tunnel_path","BH_TUNNEL_PATH")):
        need(cfg[field]==bundle[key],"Client and Iran credentials differ")
        client=replace_once(client,bundle[key],FIELDS[field])
    parsed=tomllib.loads(client)["client"]
    expected=dict(cfg);expected.update(FIELDS)
    need(parsed==expected,"Client template changed more than credential values")
    internals=re.findall(r"(?m)^\s*internal:\s*(.*?)\s*$",dante)
    need(internals==["127.0.0.1 port = 11080"],"Dante is not the expected local-only endpoint")
    ext=re.findall(r"(?m)^\s*external:\s*([A-Za-z0-9_.:-]+)\s*$",dante)
    need(len(ext)==1,"Unexpected Dante external interface")
    dante,n=re.subn(r"(?m)^(\s*external:\s*)[A-Za-z0-9_.:-]+(\s*)$",r"\g<1>__NEW_EXTERNAL_INTERFACE__\g<2>",dante)
    need(n==1,"Unexpected Dante template")
    for value in (bundle["BH_FOREIGN_IP"],bundle["BH_TOKEN"],bundle["BH_CONTROL_PATH"],bundle["BH_TUNNEL_PATH"]):
        need(value not in client and value not in dante,"Old foreign secret/identity remains in template")
    return client,dante

def guard_inventory():
    print("========== ROTATION GUARD INVENTORY ==========",flush=True)
    for unit in GUARDS:
        print("GUARD",unit,flush=True)
        for k in ("FragmentPath","ExecStart","ExecStop","ActiveState","UnitFileState"):
            print(k,run("systemctl","show",unit,"-p",k,"--value"),flush=True)
        # Read only exact root-owned local guard script when identifiable.
        args=run("systemctl","show",unit,"-p","ExecStart","--value")
        paths=re.findall(r"(?<![\w/])(/(?:usr/local/sbin|etc/dual-ha|root)/[A-Za-z0-9_./-]+\.sh)(?=[ ;}]|$)",args)
        for name in sorted(set(paths)):
            p=Path(name)
            if p.is_file() and p.stat().st_uid==0 and p.stat().st_size<16000:
                print("GUARD_SCRIPT_PATH",name,flush=True)
                for line in p.read_text().splitlines():
                    # Only firewall-related lines; do not dump arbitrary config or credentials.
                    if re.search(r"\b(?:iptables|ip6tables|nft|ufw)\b|18443|BH_FOREIGN_IP",line):
                        if not re.search(r"(?i)password|BH_TOKEN|private_key|secret",line):
                            print(line,flush=True)
    rules=run("iptables","-w","-S")
    for line in rules.splitlines():
        if "18443" in line or "DUAL_V3_BH" in line or "185.190.52.166" in line:
            print("FIREWALL",line,flush=True)

def self_test():
    b={"BH_DOMAIN":"example.net","BH_TLS_PORT":"18443","BH_FOREIGN_IP":"192.0.2.1",
       "BH_TOKEN":"abc-token","BH_CONTROL_PATH":"/old-ctrl","BH_TUNNEL_PATH":"/old-tunnel"}
    client='[client]\ntransport="wssmux"\ntls_skip_verify=false\nremote_addr="example.net:18443"\ntls_server_name="example.net"\ntoken="abc-token"\nws_control_path="/old-ctrl"\nws_tunnel_path="/old-tunnel"\nconnection_pool=16\n'
    dante="internal: 127.0.0.1 port = 11080\nexternal: eth0\n"
    a,d=sanitize(client,dante,b)
    assert tomllib.loads(a)["client"]["connection_pool"]==16
    assert "__NEW_TOKEN__" in a and "abc-token" not in a and "__NEW_EXTERNAL_INTERFACE__" in d
    try:sanitize(client,dante.replace("127.0.0.1","0.0.0.0"),b)
    except RuntimeError:pass
    else:raise AssertionError("Public Dante accepted")
    print("PROFILE_SELF_TEST=PASS",flush=True)

def main():
    os.umask(0o077)
    need(os.geteuid()==0,"Root required")
    self_test()
    ips=json.loads(run("ip","-j","-4","address","show"))
    need(any(x.get("local")==IRAN for i in ips for x in i.get("addr_info",[])),"Wrong Iran host")
    print(run("python3",str(GUARD),"verify"),flush=True)
    guard_inventory()
    bundle=parse_bundle(BUNDLE.read_text())
    need(bundle["BH_IRAN_IP"]==IRAN and bundle["BH_TLS_PORT"]=="18443","Unexpected production identity")
    old=str(ipaddress.IPv4Address(bundle["BH_FOREIGN_IP"]))
    need(ipaddress.ip_address(old).is_global,"Invalid existing foreign")
    if PROFILE.exists():
        need(PROFILE.is_dir() and not PROFILE.is_symlink() and PROFILE.stat().st_uid==0 and PROFILE.stat().st_mode&0o077==0,"Unexpected profile path")
        manifest=json.loads((PROFILE/"manifest.json").read_text())
        for name,expected in manifest["files"].items():
            need(name in ("backhaul","client.template.toml","dante.template.conf"),"Unknown profile file")
            need(hashlib.sha256((PROFILE/name).read_bytes()).hexdigest()==expected,"Profile integrity failed")
        need(set(manifest["files"])=={"backhaul","client.template.toml","dante.template.conf"},"Incomplete profile")
        print("EXACT_FOREIGN_PROFILE_ALREADY_PREPARED",flush=True)
        return
    print("CAPTURING_CURRENT_FOREIGN_PROFILE",flush=True)
    # Strict host authentication. Existing SSH identity is preferred. If SSH
    # requires a password, OpenSSH prompts on the interactive terminal only.
    opts=["ssh","-T","-o","StrictHostKeyChecking=yes","-o","ConnectTimeout=8",
          "-o","NumberOfPasswordPrompts=1","-o","ServerAliveInterval=5","-o","ServerAliveCountMax=2"]
    remote="python3 -c "+shlex.quote(REMOTE)
    result=subprocess.run(opts+["-o","BatchMode=yes","root@"+old,remote],stdout=subprocess.PIPE,timeout=90)
    if result.returncode:
        print("Existing SSH key unavailable; enter old foreign root password if requested (not stored).",flush=True)
        result=subprocess.run(opts+["-o","BatchMode=no","root@"+old,remote],stdout=subprocess.PIPE,timeout=120)
    need(result.returncode==0,"Cannot read current foreign profile with verified SSH")
    doc=json.loads(result.stdout)
    need(doc["architecture"]=="x86_64","Unexpected foreign architecture")
    binary=base64.b64decode(doc["binary"],validate=True)
    need(0<len(binary)<=40000000 and binary[:4]==b"\x7fELF" and hashlib.sha256(binary).hexdigest()==doc["sha256"],"Foreign binary integrity failed")
    client,dante=sanitize(doc["client"],doc["dante"],bundle)
    need(parse_bundle(BUNDLE.read_text())==bundle,"Current route changed while reading profile")
    print(run("python3",str(GUARD),"verify"),flush=True)
    PROFILE.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    need(not PROFILE.parent.is_symlink() and PROFILE.parent.stat().st_uid==0 and PROFILE.parent.stat().st_mode&0o077==0,"Private profile directory required")
    tmp=Path(tempfile.mkdtemp(prefix=".maya4-profile-",dir=PROFILE.parent))
    try:
        files={"backhaul":binary,"client.template.toml":client.encode(),"dante.template.conf":dante.encode()}
        for name,data in files.items():(tmp/name).write_bytes(data)
        (tmp/"backhaul").chmod(0o700)
        manifest={"schema":1,"architecture":"amd64","files":{name:hashlib.sha256(data).hexdigest() for name,data in files.items()}}
        (tmp/"manifest.json").write_text(json.dumps(manifest,indent=2))
        need(not PROFILE.exists(),"Profile appeared concurrently")
        tmp.rename(PROFILE)
    finally:
        if tmp.exists():shutil.rmtree(tmp)
    print("EXACT_FOREIGN_BINARY_SHA256="+doc["sha256"],flush=True)
    print("EXACT_FOREIGN_PROFILE_READY=TRUE",flush=True)
    print("OLD_FOREIGN_CREDENTIALS_NOT_STORED=TRUE",flush=True)
    print("NO_PRODUCTION_CHANGES=TRUE",flush=True)

if __name__=="__main__":
    try:main()
    except (RuntimeError,ValueError,OSError,subprocess.SubprocessError,KeyError) as e:
        print("PREPARATION_STOP:",str(e)[:250],flush=True)
        raise SystemExit(2)
