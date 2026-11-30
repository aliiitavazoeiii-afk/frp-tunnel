#!/usr/bin/env python3
"""Maya4 permanent single-primary rotation. No connection to old foreign required."""
import contextlib
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import signal
import stat
import subprocess
import tempfile
import time
import tomllib

IRAN="5.10.249.206"
DOMAIN="bh4-dual.biya2film.top"
ETC=Path("/etc/dual-ha")
BUNDLE=ETC/"backhaul-bundle.env"
TOML=ETC/"backhaul-iran.toml"
ROUTER=ETC/"backhaul-router.cfg"
TLS=ETC/"backhaul-stunnel.conf"
STATIC=Path("/usr/local/sbin/bh4-backhaul-guard.sh")
DYNAMIC=Path("/usr/local/sbin/dual-ha-v3-guard.sh")
BASE=Path("/root/solo-backhaul-snapshots/transport-fingerprint-maya4.json")
STATE=Path("/etc/solo-backhaul/maya4-current-ssh")
JOURNAL=Path("/etc/solo-backhaul/maya4-rotation.json")
REF="57b9079f609bf0ce2fa797b4a544aff1e33066dd"
INSTALL_BLOB="affd2f709e98dca74cc2b0090ecd7dc43f5fe00e"
BINARY_SHA="aedf21b7e998c5a19bc5bff497764beb15d75f50171fd41ef759d3723b8b1bdb"
URL="https://raw.githubusercontent.com/aliiitavazoeiii-afk/frp-tunnel/"+REF+"/dual-backhaul-mieru-ha/v2/maya1-foreign-fresh-poolguard.sh"
BH=("dual-ha-backhaul.service","dual-ha-backhaul-router.service","dual-ha-backhaul-tls.service")
STAGE_PORT=18444
STAGE_SOCKS=21101
STAGE_CHAIN="MAYA4_ROTATION_STAGE"
CUT_CHAIN="MAYA4_ROTATION_CUT"
GUARD_CHAIN="DUAL_V3_BH"
FORBIDDEN={"94.184.4.38","185.215.230.221",IRAN,"82.152.132.159","152.237.230.140","82.152.132.112","185.190.52.164"}

def need(ok,msg):
    if not ok:raise RuntimeError(msg)

def out(msg):print(msg,flush=True)

def cmd(*args,timeout=45,data=None,check=True,env=None):
    p=subprocess.run(args,input=data,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=timeout,env=env)
    if check and p.returncode:raise RuntimeError("Command failed: "+" ".join(args[:2]))
    return p

def text(*args,**kw):return cmd(*args,**kw).stdout.decode().strip()

def atomic(p,data,mode=None):
    p=Path(p);p.parent.mkdir(parents=True,exist_ok=True)
    if mode is None:mode=stat.S_IMODE(p.stat().st_mode) if p.exists() else 0o600
    fd,tmp=tempfile.mkstemp(prefix=".maya4-",dir=p.parent)
    try:
        with os.fdopen(fd,"wb") as f:f.write(data);f.flush();os.fsync(f.fileno())
        os.chmod(tmp,mode);os.replace(tmp,p)
    finally:
        if os.path.exists(tmp):os.unlink(tmp)

def parse_bundle(raw):
    vals={}
    for line in raw.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):continue
        m=re.fullmatch(r"([A-Z_]+)='([^']*)'",line)
        need(m and m[1] not in vals,"Unexpected bundle format")
        vals[m[1]]=m[2]
    need(set(("BH_DOMAIN","BH_IRAN_IP","BH_FOREIGN_IP","BH_TOKEN","BH_CONTROL_PATH","BH_TUNNEL_PATH","BH_TLS_PORT"))<=set(vals),"Incomplete bundle")
    need(vals["BH_DOMAIN"]==DOMAIN and vals["BH_IRAN_IP"]==IRAN and vals["BH_TLS_PORT"]=="18443","Unexpected carrier identity")
    need(ipaddress.IPv4Address(vals["BH_FOREIGN_IP"]).is_global,"Invalid current egress")
    return vals

def current_ip():return parse_bundle(BUNDLE.read_text())["BH_FOREIGN_IP"]

def transport_fingerprint(migration):
    # The original guard also requires a reverse-registered SOCKS listener.
    # Verify the same exact protected bytes/processes without depending on old egress.
    migration.identity()
    need(all(migration.active(u) for u in migration.IPGUARDS),"Primary source guard inactive")
    out={str(p):migration.digest(p.read_bytes()) for p in migration.FILES}
    for u,pid in migration.protected_pids().items():
        out[u+":definition"]=migration.digest(migration.cmd("systemctl","cat",u))
        out[u+":exe"]=migration.digest(Path(f"/proc/{pid}/exe").read_bytes())
        out[u+":cmdline"]=migration.digest(Path(f"/proc/{pid}/cmdline").read_bytes())
    for u in migration.IPGUARDS:out[u+":definition"]=migration.digest(migration.cmd("systemctl","cat",u))
    return out

def verify_baseline(migration):
    need(BASE.is_file() and not BASE.is_symlink(),"Missing transport baseline")
    found=transport_fingerprint(migration)
    need(found==json.loads(BASE.read_text()),"Protected transport fingerprint mismatch")
    return found

def once(s,old,new):
    need(bool(old) and s.count(old)==1,"Exact template anchor missing or ambiguous")
    return s.replace(old,new,1)

def new_configs(bundle,server,router,tls,new_ip):
    old=parse_bundle(bundle)
    need(new_ip!=old["BH_FOREIGN_IP"],"Candidate equals current foreign")
    vals=dict(old,BH_FOREIGN_IP=new_ip,BH_TOKEN=secrets.token_hex(32),
              BH_CONTROL_PATH="/assets/"+secrets.token_hex(16),BH_TUNNEL_PATH="/socket/"+secrets.token_hex(16))
    parsed=tomllib.loads(server)["server"]
    need(parsed.get("transport")=="wsmux" and parsed.get("bind_addr")=="127.0.0.1:19081","Unexpected server transport")
    need(parsed.get("ports")==["127.0.0.1:21001=127.0.0.1:11080"],"Unexpected SOCKS mapping")
    for field,key in (("token","BH_TOKEN"),("ws_control_path","BH_CONTROL_PATH"),("ws_tunnel_path","BH_TUNNEL_PATH")):
        need(parsed.get(field)==old[key],"Server and bundle mismatch")
        server=once(server,old[key],vals[key])
        if key!="BH_TOKEN":router=once(router,old[key],vals[key])
    expected=dict(parsed,token=vals["BH_TOKEN"],ws_control_path=vals["BH_CONTROL_PATH"],ws_tunnel_path=vals["BH_TUNNEL_PATH"])
    need(tomllib.loads(server)["server"]==expected,"Unexpected server changes")
    prod_bundle="".join(k+"='"+v+"'\n" for k,v in vals.items())
    stage_bundle=once(prod_bundle,"BH_TLS_PORT='18443'","BH_TLS_PORT='18444'")
    stage_server=once(once(server,"127.0.0.1:19081","127.0.0.1:19083"),"127.0.0.1:21001=127.0.0.1:11080","127.0.0.1:21101=127.0.0.1:11080")
    stage_router=once(once(router,"127.0.0.1:19080","127.0.0.1:19082"),"127.0.0.1:19081","127.0.0.1:19083")
    need(not re.search(r"(?m)^\s*pid\s*=",tls),"Unexpected shared stunnel PID file")
    stage_tls=once(once(tls,"0.0.0.0:18443","0.0.0.0:18444"),"127.0.0.1:19080","127.0.0.1:19082")
    return {"bundle":prod_bundle,"server":server,"router":router,"stage_bundle":stage_bundle,"stage_server":stage_server,"stage_router":stage_router,"stage_tls":stage_tls}

def fixed_guard(source,old,new):
    # Existing static guard uses IP variable. Preserve every other script byte.
    match=re.findall(r"(?m)^\s*IP\s*=\s*['\"]?"+re.escape(old)+r"['\"]?\s*$",source)
    if len(match)==1:return once(source,old,new)
    # A dynamic guard needs no rewrite; it must read the live bundle.
    need(old not in source and "BH_FOREIGN_IP" in source and str(BUNDLE) in source,"Unknown static IP guard layout")
    return source

def ipt(*args,check=True):return cmd("iptables","-w","10",*args,timeout=20,check=check)
def chain(name):
    p=ipt("-S",name,check=False)
    return p.returncode==0
def rules(name):return [shlex.split(x) for x in text("iptables","-w","10","-S",name).splitlines() if x.startswith("-A ")]
def direct_rules(ip):
    # Exact canonical legacy guard rules shown by live inventory.
    return [
        ["-A","INPUT","!","-s",ip+"/32","-d",IRAN+"/32","-p","tcp","-m","tcp","--dport","18443","-j","REJECT","--reject-with","tcp-reset"],
        ["-A","INPUT","-s",ip+"/32","-d",IRAN+"/32","-p","tcp","-m","tcp","--dport","18443","-j","ACCEPT"]]
def jump(port,name):return ["-d",IRAN,"-p","tcp","--dport",str(port),"-j",name]
def add_guard(name,port,ip):
    need(not chain(name),"Previous temporary guard exists; review required")
    ipt("-N",name)
    try:
        ipt("-A",name,"-s",ip,"-j","ACCEPT")
        ipt("-A",name,"-p","tcp","-j","REJECT","--reject-with","tcp-reset")
        ipt("-I","INPUT","1",*jump(port,name))
    except BaseException:
        ipt("-D","INPUT",*jump(port,name),check=False)
        ipt("-F",name,check=False);ipt("-X",name,check=False);raise

def remove_guard(name,port):
    if not chain(name):return
    ipt("-D","INPUT",*jump(port,name),check=False)
    ipt("-F",name);ipt("-X",name)
    need(not chain(name),"Temporary firewall chain remains")

def verify_guard(ip):
    ins=rules("INPUT")
    direct=direct_rules(ip)
    need(all(ins.count(r)==1 for r in direct),"Expected fixed source rules missing or duplicated")
    need(ins.count(["-A","INPUT","-d",IRAN+"/32","-p","tcp","-m","tcp","--dport","18443","-j",GUARD_CHAIN])==1,"Unexpected persistent guard jump")
    expected=[["-A",GUARD_CHAIN,"-s",ip+"/32","-j","ACCEPT"],["-A",GUARD_CHAIN,"-p","tcp","-j","REJECT","--reject-with","tcp-reset"]]
    need(rules(GUARD_CHAIN)==expected,"Persistent source guard differs")
    relevant=[r for r in ins if "--dport" in r and r[r.index("--dport")+1]=="18443"]
    allowed=direct+[["-A","INPUT","-d",IRAN+"/32","-p","tcp","-m","tcp","--dport","18443","-j",GUARD_CHAIN],
                    ["-A","INPUT","-i","lo","-p","tcp","-m","tcp","--dport","18443","-j","ACCEPT"]]
    for r in relevant:
        need(r in allowed or (r[-2:]==["-j",CUT_CHAIN]),"Unrecognized production firewall rule")
    need(not chain(STAGE_CHAIN),"Previous staging chain present")

def delete_direct(ip):
    for rule in direct_rules(ip):
        count=rules("INPUT").count(rule)
        need(count<=1,"Duplicate source guard rule")
        if count:ipt("-D",*rule[1:])

def probe(port,ip,attempts=16):
    for _ in range(attempts):
        try:
            trace=text("curl","-q","-4","--noproxy","","--socks5-hostname","127.0.0.1:"+str(port),"--connect-timeout","4","--max-time","8","-fsS","https://www.cloudflare.com/cdn-cgi/trace",timeout=10)
            if [x[3:] for x in trace.splitlines() if x.startswith("ip=")]==[ip]:
                return True
        except (RuntimeError,OSError,subprocess.SubprocessError):pass
        time.sleep(2)
    return False

def fingerprint_key(line):
    parts=line.split()
    if len(parts)!=3 or parts[1]!="ssh-ed25519":return None
    import base64
    raw=base64.b64decode(parts[2],validate=True)
    return "SHA256:"+base64.b64encode(hashlib.sha256(raw).digest()).decode().rstrip("=")

def pin_host(target,fingerprint,work):
    # First-use trust for explicitly selected new VPS; pin for all later SSH.
    # An independently verified fingerprint remains optional for older clients.
    def scan_once():
        scan=text("ssh-keyscan","-T","8","-t","ed25519",target,timeout=12)
        lines={line for line in scan.splitlines() if line.split()[:1]==[target] and fingerprint_key(line)}
        need(len(lines)==1,"New SSH host key unavailable or inconsistent")
        return lines.pop()
    line=scan_once()
    if fingerprint:
        need(re.fullmatch(r"SHA256:[A-Za-z0-9+/]{43}",fingerprint) and fingerprint_key(line)==fingerprint,"New SSH host key does not match verified fingerprint")
    else:
        need(scan_once()==line,"New SSH host key changed during enrollment")
    known=work/"known_hosts";known.write_text(line+"\n")
    out("REPLACE_STEP SSH_HOST_KEY_PINNED")
    return known

def ssh_options(known):
    return ["-F","/dev/null","-T","-o","StrictHostKeyChecking=yes","-o","UserKnownHostsFile="+str(known),
            "-o","GlobalKnownHostsFile=/dev/null","-o","HostKeyAlgorithms=ssh-ed25519","-o","ConnectTimeout=8",
            "-o","ServerAliveInterval=8","-o","ServerAliveCountMax=2","-o","IdentitiesOnly=yes"]

def ssh_key(target,known,key):
    return ["ssh",*ssh_options(known),"-i",str(key),"-o","BatchMode=yes","root@"+target]

def enroll(target,known,key,password,work):
    need(isinstance(password,str) and 0<len(password)<=512 and "\x00" not in password and "\n" not in password and "\r" not in password,"Invalid root password")
    cmd("ssh-keygen","-q","-t","ed25519","-N","","-f",str(key),"-C","maya4-managed")
    public=" ".join(Path(str(key)+".pub").read_text().split()[:2])
    line='from="'+IRAN+'",restrict '+public+" maya4-managed"
    script=r'''import json,os,sys,fcntl
from pathlib import Path
p=Path("/root/.ssh");p.mkdir(mode=0o700,exist_ok=True)
assert not p.is_symlink()
assert os.geteuid()==0
f=p/"authorized_keys"
fd=os.open(f,os.O_NOFOLLOW|os.O_CREAT|os.O_RDWR,0o600)
line=json.load(sys.stdin)["line"]
with os.fdopen(fd,"r+") as x:
 fcntl.flock(x,fcntl.LOCK_EX)
 s=x.read()
 assert line not in s.splitlines()
 x.seek(0,2);x.write(("" if not s or s.endswith("\n") else "\n")+line+"\n")
 x.flush();os.fsync(x.fileno())
'''
    # /run can be noexec. Only the password is placed there; the executable
    # contains no secret and lives in the root-owned operator directory.
    passfile=work/"password"
    ask=None
    try:
        askdir=Path(__file__).resolve().parent
        need(askdir.stat().st_uid==0 and askdir.stat().st_mode&0o022==0,"Unsafe AskPass directory")
        fd,name=tempfile.mkstemp(prefix=".maya4-askpass-",dir=askdir)
        ask=Path(name)
        with os.fdopen(fd,"w") as f:f.write('#!/bin/sh\nexec /bin/cat "$MAYA4_ASKPASS_FILE"\n')
        ask.chmod(0o700)
        env=dict(os.environ,SSH_ASKPASS=str(ask),SSH_ASKPASS_REQUIRE="force",DISPLAY=":0",MAYA4_ASKPASS_FILE=str(passfile))
        passfile.write_text(password);passfile.chmod(0o600)
        # Test executable permissions with an empty file, never print the password.
        try:
            cmd(str(ask),timeout=5,env=dict(env,MAYA4_ASKPASS_FILE="/dev/null"))
        except (OSError,RuntimeError,subprocess.SubprocessError):
            raise RuntimeError("AskPass executable unavailable")
        p=cmd("ssh",*ssh_options(known),"-o","BatchMode=no","-o","PubkeyAuthentication=no","-o","PreferredAuthentications=password","-o","NumberOfPasswordPrompts=1","root@"+target,"python3 -c "+shlex.quote(script),data=json.dumps({"line":line}).encode(),timeout=30,env=env,check=False)
        if p.returncode:
            err=p.stderr.decode(errors="replace").lower()
            reason=("password rejected or disabled" if "permission denied" in err else "host key verification failed" if "host key verification failed" in err else "connection unavailable" if any(x in err for x in ("timed out","connection refused","no route to host")) else "remote key enrollment failed")
            raise RuntimeError("Root SSH enrollment: "+reason)
    finally:
        passfile.unlink(missing_ok=True)
        if ask is not None:ask.unlink(missing_ok=True)
    ssh=ssh_key(target,known,key)
    need(text(*ssh,"id -u",timeout=20)=="0","Dedicated SSH key login failed")
    return ssh

def remote(ssh,script,data=None,timeout=60):
    return cmd(*ssh,"python3 -c "+shlex.quote(script),data=data,timeout=timeout)

def send_file(ssh,path,data,mode=0o600):
    script="import os,sys;from pathlib import Path;p=Path("+repr(path)+");assert not p.exists() and not p.is_symlink();fd=os.open(p,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,"+str(mode)+");f=os.fdopen(fd,'wb');f.write(sys.stdin.buffer.read());f.close()"
    remote(ssh,script,data=data)

def installer_for(ip):
    raw=cmd("curl","-q","-fsSL",URL,timeout=60).stdout
    need(hashlib.sha1(("blob "+str(len(raw))+"\0").encode()+raw).hexdigest()==INSTALL_BLOB,"Pinned foreign installer mismatch")
    s=raw.decode()
    s=once(s,'values["BH_DOMAIN"]=="bh-new.biya2film.top"','values["BH_DOMAIN"]=="'+DOMAIN+'"')
    s=once(s,'values["BH_IRAN_IP"]=="94.184.4.38"','values["BH_IRAN_IP"]=="'+IRAN+'"')
    s=once(s,'("152.237.230.77","18448")','("'+ip+'","18444")')
    # Other valid pair is unreachable because BH_DOMAIN and BH_IRAN_IP must match.
    return s.encode()

def fresh(ssh):
    script=r'''import os,subprocess
from pathlib import Path
assert os.uname().machine=="x86_64"
for p in ("/root/solo-candidate-install.sh","/root/dual-ha-backhaul-bundle.env","/etc/dual-ha/backhaul-foreign.toml","/etc/danted.conf","/opt/dual-ha/bin/backhaul","/etc/systemd/system/dual-ha-backhaul-client.service","/etc/dual-ha/maya4-managed.json"):
 assert not Path(p).exists() and not Path(p).is_symlink(),"Fresh VPS required"
'''
    remote(ssh,script,timeout=20)

def start_stage(cfg,work):
    for name in ("stage_server","stage_router","stage_tls"):(work/name).write_text(cfg[name])
    cmd("/usr/sbin/haproxy","-c","-f",str(work/"stage_router"))
    procs=[]
    try:
        for argv in (["/opt/dual-ha/bin/backhaul","-c",str(work/"stage_server")],
                     ["/usr/sbin/haproxy","-W","-db","-f",str(work/"stage_router")],
                     ["/usr/bin/stunnel",str(work/"stage_tls")]):
            p=subprocess.Popen(argv,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)
            procs.append(p);time.sleep(1);need(p.poll() is None,"Candidate transport component failed")
        need(bool(text("ss","-Hlnpt","( sport = :18444 )")),"Candidate TLS port not listening")
        return procs
    except BaseException:
        stop_stage(procs);raise

def stop_stage(procs):
    for p in reversed(procs):
        if p.poll() is None:
            p.terminate()
            try:p.wait(5)
            except subprocess.TimeoutExpired:p.kill();p.wait(5)
    procs.clear()

def foreign_live(ssh):
    script=r'''from pathlib import Path
import os,subprocess,re,hashlib
p=Path("/etc/dual-ha/backhaul-foreign.toml")
s=p.read_text()
old='remote_addr = "bh4-dual.biya2film.top:18444"'
assert s.count(old)==1
p.write_text(s.replace(old,'remote_addr = "bh4-dual.biya2film.top:18443"',1))
assert hashlib.sha256(Path("/opt/dual-ha/bin/backhaul").read_bytes()).hexdigest()=="aedf21b7e998c5a19bc5bff497764beb15d75f50171fd41ef759d3723b8b1bdb"
subprocess.run(["systemctl","restart","dual-ha-backhaul-client.service"],check=True,timeout=30)
'''
    remote(ssh,script,timeout=40)

def retire_managed(old,oldstate):
    # Best-effort only on an owned prior foreign, not an arbitrary machine.
    if not oldstate.is_dir():return False
    try:
        d=json.loads((oldstate/"identity.json").read_text())
        need(d=={"foreign_ip":old},"Old managed identity differs")
        ssh=ssh_key(old,oldstate/"known_hosts",oldstate/"id_ed25519")
        script=r'''import json,os,hashlib,subprocess,fcntl
from pathlib import Path
p=Path("/etc/dual-ha/maya4-managed.json")
d=json.loads(p.read_text())
assert d["role"]=="maya4" and d["foreign_ip"]==''' + repr(old) + r'''
for path,sha in d["files"].items():
 assert path in ("/etc/dual-ha/backhaul-foreign.toml","/etc/danted.conf","/opt/dual-ha/bin/backhaul","/etc/systemd/system/dual-ha-backhaul-client.service")
 assert hashlib.sha256(Path(path).read_bytes()).hexdigest()==sha
subprocess.run(["systemctl","disable","--now","dual-ha-backhaul-client.service","danted.service"],check=True,timeout=30)
for path in d["files"]:Path(path).unlink()
p.unlink()
subprocess.run(["systemctl","daemon-reload"],check=True,timeout=20)
f=Path("/root/.ssh/authorized_keys")
with f.open("r+") as x:
 fcntl.flock(x,fcntl.LOCK_EX)
 rows=x.read().splitlines();x.seek(0)
 x.write("".join(row+"\n" for row in rows if row!=d["authorized_key"]));x.truncate()
'''
        remote(ssh,script,timeout=70)
        return True
    except Exception:return False

def mark_owned(ssh,target,key):
    public=" ".join(Path(str(key)+".pub").read_text().split()[:2])
    line='from="'+IRAN+'",restrict '+public+" maya4-managed"
    script=r'''import json,hashlib,sys
from pathlib import Path
d=json.load(sys.stdin)
paths=("/etc/dual-ha/backhaul-foreign.toml","/etc/danted.conf","/opt/dual-ha/bin/backhaul","/etc/systemd/system/dual-ha-backhaul-client.service")
d["files"]={p:hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in paths}
p=Path("/etc/dual-ha/maya4-managed.json");assert not p.exists();p.write_text(json.dumps(d));p.chmod(0o600)
for name in ("/root/solo-candidate-install.sh","/root/dual-ha-backhaul-bundle.env"):Path(name).unlink(missing_ok=True)
'''
    remote(ssh,script,json.dumps({"role":"maya4","foreign_ip":target,"authorized_key":line}).encode(),timeout=30)

def purge_legacy_known_host(old):
    p=Path("/root/.ssh/known_hosts")
    if not p.is_file() or p.is_symlink():return
    with tempfile.TemporaryDirectory(prefix="maya4-known-",dir="/root/.ssh") as d:
        q=Path(d)/"known_hosts";shutil.copy2(p,q)
        cmd("ssh-keygen","-R",old,"-f",str(q),check=False)
        atomic(p,q.read_bytes())

def purge_migration_copies(oldvals):
    # Remove only old transport copies created by our previous migration.
    root=BASE.parent;removed=0
    for folder in root.glob("maya4-solo-cutover-*"):
        p=folder/"protected"
        if folder.is_symlink() or p.is_symlink() or not p.is_dir():continue
        for name in ("backhaul-bundle.env","backhaul-iran.toml","backhaul-router.cfg"):
            f=p/name
            if f.is_file() and not f.is_symlink():
                data=f.read_bytes()
                if any(oldvals[k].encode() in data for k in ("BH_TOKEN","BH_CONTROL_PATH","BH_TUNNEL_PATH")):
                    f.unlink();removed+=1
    return removed

def journal(phase,work):
    atomic(JOURNAL,json.dumps({"phase":phase,"work":str(work)}).encode(),0o600)

def rotate(target,password,fingerprint,migration):
    os.umask(0o077);migration.identity()
    need(os.geteuid()==0,"Root required")
    target=str(ipaddress.IPv4Address(target));need(ipaddress.ip_address(target).is_global and target not in FORBIDDEN,"New foreign IP not allowed")
    old=current_ip();need(target!=old,"Already current foreign")
    need(not JOURNAL.exists(),"Previous rotation requires review")
    before=verify_baseline(migration)
    _,_,_,port=migration.configs();need(port==21001,"Unexpected production Xray route")
    for u in ("dual-ha-v2-gateway.service","dual-ha-v2-health.service","dual-ha-mieru.service"):
        need(not migration.active(u),"Legacy service active")
    need(not migration.active("dual-ha-v2-health.timer"),"Legacy timer active")
    need(not chain(CUT_CHAIN) and not chain(STAGE_CHAIN),"Temporary firewall guard already exists")
    verify_guard(old)
    for port in (18444,19082,19083,21101):
        need(not text("ss","-Hln","( sport = :"+str(port)+" )"),"Candidate port already occupied")
    for p in (BUNDLE,TOML,ROUTER,TLS,STATIC,DYNAMIC,BASE):
        need(p.is_file() and not p.is_symlink() and p.stat().st_uid==0,"Unexpected protected file")
    oldvals=parse_bundle(BUNDLE.read_text())
    original={p:p.read_bytes() for p in (BUNDLE,TOML,ROUTER,STATIC,BASE)}
    cfg=new_configs(BUNDLE.read_text(),TOML.read_text(),ROUTER.read_text(),TLS.read_text(),target)
    next_guard=fixed_guard(STATIC.read_text(),old,target)
    before_pids=migration.protected_pids()
    # Do not require old data-plane or SSH to be healthy to replace it.
    STATE.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    need(STATE.parent.stat().st_uid==0 and not STATE.parent.is_symlink() and STATE.parent.stat().st_mode&0o077==0,"Private managed directory required")
    if STATE.exists():
        need(STATE.is_dir() and not STATE.is_symlink() and json.loads((STATE/"identity.json").read_text())=={"foreign_ip":old},"Current managed key identity mismatch")
    work=Path(tempfile.mkdtemp(prefix="maya4-rotation-",dir=STATE.parent))
    # Password and candidate credentials are never written to persistent request files.
    runtime=Path(tempfile.mkdtemp(prefix="maya4-rotation-",dir="/run"))
    procs=[];ssh=None;cut=False;committed=False;preserve=False;install_started=False;prior_moved=False;state_installed=False
    try:
        for p,data in original.items():atomic(work/(p.name+".prior"),data)
        journal("preparing",work)
        (work/"new-static-guard").write_text(next_guard)
        cmd("bash","-n",str(work/"new-static-guard"))
        known=pin_host(target,fingerprint,runtime);key=runtime/"id_ed25519"
        out("REPLACE_STEP SSH_AUTHENTICATING")
        ssh=enroll(target,known,key,password,runtime);password=None
        fresh(ssh)
        script=installer_for(target)
        send_file(ssh,"/root/solo-candidate-install.sh",script)
        send_file(ssh,"/root/dual-ha-backhaul-bundle.env",cfg["stage_bundle"].encode())
        add_guard(STAGE_CHAIN,STAGE_PORT,target)
        procs=start_stage(cfg,work)
        out("REPLACE_STEP INSTALLING_PINNED_POOLGUARD")
        journal("staging",work)
        install_started=True
        cmd(*ssh,"bash /root/solo-candidate-install.sh "+REF+" /root/dual-ha-backhaul-bundle.env",timeout=1800)
        need(probe(STAGE_SOCKS,target),"New route did not pass HTTPS egress check")
        out("REPLACE_STEP CANDIDATE_HTTPS_VERIFIED")
        need(transport_fingerprint(migration)==before and migration.protected_pids()==before_pids,"Original tunnel changed during preparation")
        # Save exact candidate source identity before restarting production.
        managed=work/"new-managed";managed.mkdir(mode=0o700)
        for p in (known,key,Path(str(key)+".pub")):shutil.copy2(p,managed/p.name)
        (managed/"identity.json").write_text(json.dumps({"foreign_ip":target}))
        # Only the existing single route is replaced. Xray and its users are untouched.
        journal("cutover",work);cut=True
        add_guard(CUT_CHAIN,18443,target)
        atomic(BUNDLE,cfg["bundle"].encode());atomic(TOML,cfg["server"].encode());atomic(ROUTER,cfg["router"].encode())
        atomic(STATIC,next_guard.encode())
        cmd("bash",str(STATIC));cmd("bash",str(DYNAMIC))
        delete_direct(old)
        cmd("systemctl","restart",BH[0],BH[1],timeout=45)
        foreign_live(ssh)
        need(probe(21001,target),"New production route failed HTTPS egress")
        stop_stage(procs);remove_guard(STAGE_CHAIN,STAGE_PORT);remove_guard(CUT_CHAIN,18443)
        verify_guard(target)
        need(probe(21001,target,attempts=4),"Production route failed after guard finalization")
        now=migration.fingerprint()
        changed={k for k in set(now)|set(before) if now.get(k)!=before.get(k)}
        need(changed=={str(BUNDLE),str(TOML),str(ROUTER)},"Unexpected transport fingerprint changes")
        need(migration.configs()[3]==21001,"Xray route changed unexpectedly")
        atomic(BASE,json.dumps(now,indent=2).encode(),0o600);migration.guard()
        mark_owned(ssh,target,key)
        journal("verified",work)
        prior=work/"old-managed"
        if STATE.exists():
            STATE.rename(prior);prior_moved=True
        managed.rename(STATE);state_installed=True
        committed=True
        out("REPLACE_STEP PRODUCTION_VERIFIED")
        # Never roll back working production because retirement is unavailable.
        retired=retire_managed(old,prior)
        out("OLD_REMOTE_CLEANUP="+("COMPLETE" if retired else "NOT_VERIFIED_PROVIDER_DELETE_REQUIRED"))
        purge_legacy_known_host(old)
        out("OLD_MIGRATION_SECRET_COPIES_REMOVED="+str(purge_migration_copies(oldvals)))
        shutil.rmtree(work);JOURNAL.unlink()
        out("REPLACE_COMPLETE "+target)
        out("NO_SPEED_GATE=TRUE")
    except BaseException as error:
        if isinstance(error,RuntimeError):out("REPLACE_ERROR "+str(error)[:200])
        else:out("REPLACE_ERROR "+type(error).__name__)
        if committed:
            preserve=True
            out("ROTATION_REQUIRES_MANUAL_REVIEW")
            raise
        if cut:
            try:
                if state_installed and STATE.exists():STATE.rename(work/"failed-new-managed")
                if prior_moved:(work/"old-managed").rename(STATE)
                # Restore old local config only; never require old foreign SSH.
                if chain(CUT_CHAIN):remove_guard(CUT_CHAIN,18443)
                add_guard(CUT_CHAIN,18443,old)
                for p,data in original.items():atomic(p,data)
                delete_direct(target)
                cmd("bash",str(STATIC));cmd("bash",str(DYNAMIC))
                cmd("systemctl","restart",BH[0],BH[1],timeout=45)
                remove_guard(CUT_CHAIN,18443)
                # Stage guard still exists until final cleanup; verify afterward.
                verify_baseline(migration)
                out("ROLLBACK_CONFIG_RESTORED")
                if not probe(21001,old,attempts=3):out("OLD_ROUTE_NOT_VERIFIED")
            except BaseException:
                preserve=True;out("ROLLBACK_REQUIRES_MANUAL_REVIEW")
        if ssh is not None and install_started:
            # Do not stop pre-existing services if freshness was rejected.
            with contextlib.suppress(Exception):cmd(*ssh,"systemctl stop dual-ha-backhaul-client.service",timeout=15,check=False)
        if ssh is not None:
            # Revoke only the candidate enrollment key; never modify other keys.
            with contextlib.suppress(Exception):
                pub=" ".join(Path(str(runtime/"id_ed25519")+".pub").read_text().split()[:2])
                line='from="'+IRAN+'",restrict '+pub+" maya4-managed"
                cleanup='import sys,fcntl;from pathlib import Path;p=Path("/root/.ssh/authorized_keys");f=p.open("r+");fcntl.flock(f,fcntl.LOCK_EX);s=f.read().splitlines();line=sys.stdin.read();f.seek(0);f.write("".join(x+"\\n" for x in s if x!=line));f.truncate();f.close()'
                remote(ssh,cleanup,line.encode(),timeout=20)
        raise
    finally:
        try:
            stop_stage(procs)
            if chain(STAGE_CHAIN):remove_guard(STAGE_CHAIN,STAGE_PORT)
        except Exception:
            preserve=True;out("ROLLBACK_REQUIRES_MANUAL_REVIEW")
        shutil.rmtree(runtime,ignore_errors=True)
        if not committed and not preserve:
            shutil.rmtree(work,ignore_errors=True);JOURNAL.unlink(missing_ok=True)

def validate_local(migration):
    old=current_ip()
    verify_baseline(migration)
    need(migration.configs()[3]==21001,"Unexpected production route")
    verify_guard(old)
    need(not chain(CUT_CHAIN),"Previous cutover guard remains")
    need(not JOURNAL.exists(),"Previous rotation requires review")
    # Prove exact clone anchors before enabling the UI; do not persist generated secrets.
    other="152.237.230.77" if old!="152.237.230.77" else "88.216.190.31"
    new_configs(BUNDLE.read_text(),TOML.read_text(),ROUTER.read_text(),TLS.read_text(),other)
    fixed_guard(STATIC.read_text(),old,other)
    for port in (18444,19082,19083,21101):
        need(not text("ss","-Hln","( sport = :"+str(port)+" )"),"Candidate port already occupied")
    out("MAYA4_LOCAL_ROTATION_PREFLIGHT=PASS")

def self_test():
    b=("\n".join(("BH_DOMAIN='"+DOMAIN+"'","BH_IRAN_IP='"+IRAN+"'","BH_FOREIGN_IP='185.190.52.166'",
         "BH_TOKEN='old-token'","BH_CONTROL_PATH='/old-control'","BH_TUNNEL_PATH='/old-tunnel'","BH_TLS_PORT='18443'"))+"\n")
    server='[server]\ntransport="wsmux"\nbind_addr="127.0.0.1:19081"\nports=["127.0.0.1:21001=127.0.0.1:11080"]\ntoken="old-token"\nws_control_path="/old-control"\nws_tunnel_path="/old-tunnel"\nheartbeat=40\n'
    router="bind 127.0.0.1:19080\nacl /old-control\nacl /old-tunnel\nserver local 127.0.0.1:19081\n"
    tls="accept = 0.0.0.0:18443\nconnect = 127.0.0.1:19080\n"
    c=new_configs(b,server,router,tls,"152.237.230.77")
    assert parse_bundle(c["bundle"])["BH_FOREIGN_IP"]=="152.237.230.77"
    assert tomllib.loads(c["server"])["server"]["heartbeat"]==40
    assert "21101=127.0.0.1:11080" in c["stage_server"] and "18444" in c["stage_tls"]
    assert "old-token" not in c["server"] and "/old-control" not in c["router"]
    assert fixed_guard('IP="185.190.52.166"\n',"185.190.52.166","152.237.230.77")=='IP="152.237.230.77"\n'
    assert direct_rules("185.190.52.166")[0][2:5]==["!","-s","185.190.52.166/32"]
    try:new_configs(b,server,router,tls,"185.190.52.166")
    except RuntimeError:pass
    else:raise AssertionError("Current foreign accepted")
    out("ROTATION_SELF_TEST=PASS")
