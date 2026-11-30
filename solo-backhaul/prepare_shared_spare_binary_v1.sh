#!/usr/bin/env bash
# Prepare the shared spare binary only. No live service or route changes.
set -Eeuo pipefail
umask 077
REF="57b9079f609bf0ce2fa797b4a544aff1e33066dd"
TARGET=/opt/dual-ha-shared-spare/bin/backhaul
EXPECTED_IP=88.216.190.31
[[ "$EUID" == 0 && "$(uname -m)" == x86_64 ]] || { echo STOP_ROOT_AMD64_REQUIRED; exit 2; }
[[ "$(curl -q -4fsS --noproxy '*' --connect-timeout 5 --max-time 10 https://api.ipify.org)" == "$EXPECTED_IP" ]] || { echo STOP_WRONG_HOST;exit 3; }
EXPECTED=aedf21b7e998c5a19bc5bff497764beb15d75f50171fd41ef759d3723b8b1bdb
if [[ -e "$TARGET" || -L "$TARGET" ]]; then
 [[ -f "$TARGET" && ! -L "$TARGET" && "$(sha256sum "$TARGET" | awk '{print $1}')" == "$EXPECTED" ]] || { echo STOP_EXISTING_BINARY_DIFFERS;exit 3; }
 echo SUCCESS=SHARED_SPARE_BINARY_ALREADY_PREPARED
 exit 0
fi
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y ca-certificates curl python3 tar git
TMP="$(mktemp -d /root/.shared-spare-build.XXXXXXXX)"
trap 'rm -rf "$TMP"' EXIT
GOBIN=""
if [[ -x /usr/lib/go-1.23/bin/go ]] &&
   /usr/lib/go-1.23/bin/go version | grep -q ' go1[.]23[.]1 ';then
 GOBIN=/usr/lib/go-1.23/bin/go
else
 if apt-cache show golang-1.23-go >/dev/null 2>&1;then
   apt-get install -y golang-1.23-go || true
 fi
 if [[ -x /usr/lib/go-1.23/bin/go ]] &&
    /usr/lib/go-1.23/bin/go version | grep -q ' go1[.]23[.]1 ';then
   GOBIN=/usr/lib/go-1.23/bin/go
 else
   echo "Fetching checksum-verified standalone Go 1.23.1"
   GOSHA=49bbb517cfa9eee677e1e7897f7cf9cfdbcf49e05f61984a2789136de359f9bd
   curl -fLSs --retry 2 --max-time 180 \
     https://go.dev/dl/go1.23.1.linux-amd64.tar.gz -o "$TMP/go.tar.gz"
   echo "$GOSHA  $TMP/go.tar.gz" | sha256sum -c --status || {
      echo "STOP: Go checksum mismatch";exit 4;
   }
   mkdir "$TMP/gotool"
   tar -xzf "$TMP/go.tar.gz" -C "$TMP/gotool"
   GOBIN="$TMP/gotool/go/bin/go"
 fi
fi
"$GOBIN" version | grep -q ' go1[.]23[.]1 ' || {
 echo "STOP: exact Go 1.23.1 required";exit 4;
}
UPSTREAM=df7966f8f725837a680ea7b90bd37ea52666c277
CUSTOM=e9111c6d78a922972482e3de720d1f82dca062d8
RAW="https://raw.githubusercontent.com/aliiitavazoeiii-afk/backhaul-ha-installer/$CUSTOM/custom-backhaul"
ROOT="https://raw.githubusercontent.com/aliiitavazoeiii-afk/frp-tunnel/$REF/dual-backhaul-mieru-ha/v2"
mkdir "$TMP/src"
curl -fLSs --retry 2 --max-time 180 \
 "https://codeload.github.com/Musixal/Backhaul/tar.gz/$UPSTREAM" -o "$TMP/source.tar.gz"
tar -xzf "$TMP/source.tar.gz" -C "$TMP/src" --strip-components=1
for patch in apply_patch.py fix_wsmux_config.py fix_wss_alpn.py;do
 curl -fsSLo "$TMP/$patch" "$RAW/$patch"
 python3 "$TMP/$patch" "$TMP/src"
done
curl -fsSLo "$TMP/client-pool-guard.py" "$ROOT/client-pool-guard.py"
python3 "$TMP/client-pool-guard.py" "$TMP/src"
export GOTOOLCHAIN=local GOPROXY=https://proxy.golang.org,direct GOSUMDB=sum.golang.org
cd "$TMP/src"
"$GOBIN" get github.com/refraction-networking/utls@v1.6.7
"$(dirname "$GOBIN")/gofmt" -w internal/client/transport/wsmux.go
"$GOBIN" test ./...
CGO_ENABLED=0 GOOS=linux GOARCH=amd64 "$GOBIN" \
 build -trimpath -ldflags='-s -w' -o "$TMP/backhaul" .
# Exact binary from Maya3's first verified candidate build.
EXPECTED=aedf21b7e998c5a19bc5bff497764beb15d75f50171fd41ef759d3723b8b1bdb
ACTUAL="$(sha256sum "$TMP/backhaul" | awk '{print $1}')"
if [[ "$ACTUAL" != "$EXPECTED" ]];then
 echo "STOP: build differs from working Maya3 Pool Guard binary"
 echo "Expected $EXPECTED"
 echo "Actual   $ACTUAL"
 echo "No active foreign tunnel service has been created.";exit 4
fi
echo "EXACT_MAYA3_POOLGUARD_SHA256_VERIFIED"
cd /root
install -d -m 0755 /opt/dual-ha-shared-spare/bin
test ! -e "$TARGET"
install -m 0755 "$TMP/backhaul" "$TARGET"
sha256sum "$TARGET"
echo SUCCESS=SHARED_SPARE_PINNED_BINARY_PREPARED
echo NO_TUNNEL_SERVICE_OR_ROUTING_CHANGES=TRUE
echo NOT_YET_PROVISIONED_FOR_MAYA1_MAYA3_MAYA4=TRUE
