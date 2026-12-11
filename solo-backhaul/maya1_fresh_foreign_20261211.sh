#!/usr/bin/env bash
# FRESH foreign VPS ONLY. Builds exact Custom Backhaul V2+PoolGuard and joins a
# pre-staged Maya1 independent WSSMux lane; refuses existing services/configs.
set -Eeuo pipefail
umask 077
if [[ "$EUID" != 0 || ( $# != 2 && $# != 3 ) || ! "$1" =~ ^[0-9a-f]{40}$ ]];then
 echo "Usage: sudo bash maya1-foreign-fresh-poolguard.sh PINNED_COMMIT /root/dual-ha-backhaul-bundle.env [--resume-dante]";exit 2
fi
REF="$1"
BUNDLE="$2"
RESUME=0
if (( $# == 3 ));then
 [[ "$3" == "--resume-dante" ]] || { echo "STOP: unsupported resume flag";exit 2; }
 RESUME=1
fi
[[ "$BUNDLE" == /root/dual-ha-backhaul-bundle.env && -f "$BUNDLE" &&
   ! -L "$BUNDLE" && "$(stat -c '%u' "$BUNDLE")" == 0 ]] || {
 echo "STOP: root-only private bundle missing/wrong path";exit 3;
}
[[ "$(uname -m)" == "x86_64" ]] || { echo "STOP: amd64 required";exit 3; }
python3 - "$BUNDLE" <<'PY'
import ipaddress,os,re,sys
p=sys.argv[1]
values={}
for line in open(p):
 m=re.fullmatch(r"([A-Z_]+)='([^']*)'\n?",line)
 if m:values[m.group(1)]=m.group(2)
required={"BH_DOMAIN","BH_IRAN_IP","BH_FOREIGN_IP","BH_TOKEN",
          "BH_CONTROL_PATH","BH_TUNNEL_PATH","BH_TLS_PORT"}
assert required <= values.keys(),"Incomplete bundle"
assert values["BH_DOMAIN"]=="bh-new.biya2film.top","Wrong domain"
assert values["BH_IRAN_IP"]=="5.10.248.238","Wrong Iran"
assert (values["BH_FOREIGN_IP"],values["BH_TLS_PORT"]) in (
    ("192.109.10.96","18447"),),"Wrong foreign/lane"
assert re.fullmatch("[a-f0-9]{64}",values["BH_TOKEN"]),"Invalid token"
assert re.fullmatch("/assets/[a-f0-9]{32}",values["BH_CONTROL_PATH"])
assert re.fullmatch("/socket/[a-f0-9]{32}",values["BH_TUNNEL_PATH"])
assert os.stat(p).st_mode & 0o077==0,"Bundle permissions must be 0600"
PY
# Refuse any existing related service or config, even if inactive.
for service in dual-ha-backhaul-client dual-ha-mita danted; do
 if [[ "$service" == "danted" && "$RESUME" == 1 ]];then continue;fi
 if [[ -e "/etc/systemd/system/$service.service" ]] ||
    systemctl is-active --quiet "$service" 2>/dev/null;then
   echo "STOP: $service already installed. Fresh VPS required.";exit 3
 fi
done
for f in /etc/danted.conf /etc/dual-ha/backhaul-foreign.toml \
         /etc/dual-ha/mita.json /opt/dual-ha/bin/backhaul; do
 if [[ "$f" == "/etc/danted.conf" && "$RESUME" == 1 ]];then continue;fi
 [[ ! -e "$f" ]] || { echo "STOP: existing file $f";exit 3; }
done
for p in 11080 28443; do
 if [[ "$p" == 11080 && "$RESUME" == 1 ]];then continue;fi
 if ss -Hlnpt "( sport = :$p )" | grep -q LISTEN;then
   echo "STOP: port $p occupied";exit 3
 fi
done
source "$BUNDLE"
PUBLIC="$(curl -q -4 -fsS --noproxy '*' --connect-timeout 5 --max-time 8 https://api.ipify.org 2>/dev/null || true)"
if [[ -n "$PUBLIC" && "$PUBLIC" != "$BH_FOREIGN_IP" ]];then
 echo "STOP: outgoing public IP differs: $PUBLIC expected $BH_FOREIGN_IP";exit 3
fi
echo "FRESH_FOREIGN_MATCH: $BH_FOREIGN_IP -> $BH_DOMAIN:$BH_TLS_PORT"

# On a prior partial install, prove ownership of the exact Dante configuration
# before restarting it; do not overwrite or touch an unknown SOCKS service.
if (( RESUME ));then
 echo "PARTIAL_FOREIGN_RESUME: verifying previously generated local-only Dante"
 [[ -f /etc/danted.conf && ! -L /etc/danted.conf ]] || {
   echo "STOP: prior danted.conf missing or symlink";exit 3;
 }
 EXTDEV="$(ip -4 route get 1.1.1.1 | awk '{for(i=1;i<=NF;i++)if($i=="dev"){print $(i+1);exit}}')"
 [[ "$EXTDEV" =~ ^[A-Za-z0-9_.:-]+$ ]] || { echo "STOP: unknown external interface";exit 3; }
 # Validate all policy-critical rules, with complete file equality below.
 EXPECTED_CONF="$(cat <<EOF
logoutput: syslog
internal: 127.0.0.1 port = 11080
external: $EXTDEV
socksmethod: none
clientmethod: none
user.privileged: root
user.unprivileged: nobody
client pass {
  from: 127.0.0.1/32 to: 0.0.0.0/0
  log: error
}
socks pass {
  from: 127.0.0.1/32 to: 0.0.0.0/0
  command: connect
  protocol: tcp
  log: error
}
EOF
)"
 [[ "$(cat /etc/danted.conf)" == "$EXPECTED_CONF" ]] || {
   echo "STOP: previous Dante config differs. Refusing to replace it.";exit 3;
 }
 command -v danted >/dev/null || { echo "STOP: Dante binary missing";exit 3; }
 systemctl reset-failed danted.service >/dev/null 2>&1 || true
 systemctl restart danted.service || true
 echo "Checking local SOCKS readiness BEFORE rebuilding Backhaul ..."
 READY=0
 for attempt in $(seq 1 20);do
   if systemctl is-active --quiet danted.service &&
      curl -q -4 --noproxy "" --socks5-hostname 127.0.0.1:11080 \
        --connect-timeout 2 --max-time 6 -fsS \
        https://www.cloudflare.com/cdn-cgi/trace 2>/dev/null |
        grep -Fxq "ip=$BH_FOREIGN_IP";then
     READY=1;break
   fi
   sleep 1
 done
 if [[ "$READY" != 1 ]];then
   echo "STOP: Dante SOCKS still not serving verified egress."
   systemctl status danted.service -l --no-pager || true
   journalctl -u danted.service -n 25 --no-pager -o short-iso || true
   echo "SOCKS_LISTENERS:"
   ss -Hlnpt '( sport = :11080 )' || true
   echo "No Backhaul client binary/config/service installed; old VPN untouched."
   exit 4
 fi
 echo "DANTE_PARTIAL_INSTALL_RECOVERED: local SOCKS and foreign IP verified"
else
 echo "Preparing packages for foreign-only Dante and pinned Go build..."
 export DEBIAN_FRONTEND=noninteractive
 apt-get update
 apt-get install -y ca-certificates curl python3 tar openssl git \
                   dante-server iproute2
 # Package postinstall might start a default Dante: stop ONLY the new service.
 systemctl stop danted.service 2>/dev/null || true
fi
TMP="$(mktemp -d /root/.maya1-foreign.XXXXXXXX)"
trap 'rm -rf "$TMP"' EXIT
PREBUILT=/root/maya1-fresh/bin/backhaul
EXPECTED=aedf21b7e998c5a19bc5bff497764beb15d75f50171fd41ef759d3723b8b1bdb
[[ -f "$PREBUILT" && ! -L "$PREBUILT" && "$(stat -c '%u' "$PREBUILT")" == 0 ]] || { echo STOP_VERIFIED_BUILD_MISSING;exit 4; }
echo "$EXPECTED  $PREBUILT" | sha256sum -c
install -m 0755 "$PREBUILT" "$TMP/backhaul"
echo "EXACT_MAYA3_POOLGUARD_SHA256_VERIFIED"
cd /root
# Make Dante serve only local traffic; never expose a public SOCKS port.
EXTDEV="$(ip -4 route get 1.1.1.1 |
 awk '{for(i=1;i<=NF;i++)if($i=="dev"){print $(i+1);exit}}')"
[[ "$EXTDEV" =~ ^[A-Za-z0-9_.:-]+$ ]] || {
 echo "STOP: network interface missing";exit 4;
}
if (( ! RESUME ));then
cat >/etc/danted.conf <<EOF
logoutput: syslog
internal: 127.0.0.1 port = 11080
external: $EXTDEV
socksmethod: none
clientmethod: none
user.privileged: root
user.unprivileged: nobody
client pass {
  from: 127.0.0.1/32 to: 0.0.0.0/0
  log: error
}
socks pass {
  from: 127.0.0.1/32 to: 0.0.0.0/0
  command: connect
  protocol: tcp
  log: error
}
EOF
chmod 0640 /etc/danted.conf
systemctl enable --now danted.service
fi
# systemctl may report active before the SOCKS listener is initialized.
READY=0
for attempt in $(seq 1 20);do
 if systemctl is-active --quiet danted.service &&
    curl -q -4 --noproxy "" --socks5-hostname 127.0.0.1:11080 \
       --connect-timeout 2 --max-time 6 -fsS \
       https://www.cloudflare.com/cdn-cgi/trace 2>/dev/null |
       grep -Fxq "ip=$BH_FOREIGN_IP";then
   READY=1;break
 fi
 sleep 1
done
if [[ "$READY" != 1 ]];then
 echo "STOP: Dante SOCKS did not egress from expected IP after readiness wait"
 systemctl status danted.service -l --no-pager || true
 journalctl -u danted.service -n 25 --no-pager -o short-iso || true
 ss -Hlnpt '( sport = :11080 )' || true
 exit 4
fi
echo "DANTE_SOCKS_READY: 127.0.0.1:11080"
# Verify actual public Maya1 TLS+WS endpoint BEFORE starting reverse transport.
curl -q -4 --noproxy '*' --connect-timeout 5 --max-time 12 -fsS \
 "https://$BH_DOMAIN:$BH_TLS_PORT/" >/dev/null || {
 echo "STOP: Iran staging TLS endpoint unreachable; check provider firewall port";
 exit 4;
}
mkdir -p -m 0700 /etc/dual-ha
mkdir -p -m 0755 /opt/dual-ha/bin
install -m 0755 "$TMP/backhaul" /opt/dual-ha/bin/backhaul
cat >/etc/dual-ha/backhaul-foreign.toml <<EOF
[client]
remote_addr = "$BH_DOMAIN:$BH_TLS_PORT"
edge_ip = ""
transport = "wssmux"
token = "$BH_TOKEN"
ws_control_path = "$BH_CONTROL_PATH"
ws_tunnel_path = "$BH_TUNNEL_PATH"
tls_skip_verify = false
tls_server_name = "$BH_DOMAIN"
connection_pool = 16
aggressive_pool = false
keepalive_period = 75
dial_timeout = 10
retry_interval = 3
nodelay = true
mux_version = 1
mux_framesize = 32768
mux_recievebuffer = 4194304
mux_streambuffer = 65536
sniffer = false
web_port = 0
log_level = "info"
EOF
chmod 0600 /etc/dual-ha/backhaul-foreign.toml
cat >/etc/systemd/system/dual-ha-backhaul-client.service <<'UNIT'
[Unit]
Description=Maya1 Custom Backhaul WSSMux PoolGuard foreign client
Wants=network-online.target
After=network-online.target danted.service
Requires=danted.service
[Service]
Type=simple
ExecStart=/opt/dual-ha/bin/backhaul -c /etc/dual-ha/backhaul-foreign.toml
Restart=on-failure
RestartSec=3
LimitNOFILE=65536
[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now dual-ha-backhaul-client
systemctl is-active --quiet dual-ha-backhaul-client
echo "FOREIGN_MAYA1_POOLGUARD_ACTIVE=$BH_FOREIGN_IP"
echo "SERVER_DOMAIN=$BH_DOMAIN"
echo "POOL_BASE=16 PHYSICAL_SOCKETS_CAP=64"
echo "CUSTOM_TLS_ALPN_WS_PROFILES_MATCH_MAYA3=TRUE"
echo "NOW TEST STAGED SOCKS EGRESS FROM IRAN MAYA1."
