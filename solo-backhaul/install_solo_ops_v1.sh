#!/usr/bin/env bash
# SOLO_OPS_V1_INSTALLER: ONLY updates /usr/local/bin/dual symlink after
# verifying the existing helper and takes a restorable backup. Does NOT
# restart, stop, clean, replace or reroute ANY tunnel or XUI service.
set -Eeuo pipefail
umask 077
[[ "$(id -u)" == 0 ]] || { echo "STOP=ROOT_REQUIRED";exit 2; }
[[ $# == 1 && ( "$1" == "--check" || "$1" == "--apply" ) ]] || {
 echo "Usage: sudo bash install_solo_ops_v1.sh --check|--apply";exit 2;
}
MODE="$1"
SOURCE="$(cd "$(dirname "$0")" && pwd)"
TARGET="/opt/solo-backhaul/operator-v1"
CMD="/usr/local/bin/dual"
for name in ops_inventory_v1.py manual_standby_v1.py dual_ops_v1.py;do
  [[ -s "$SOURCE/$name" ]] || { echo "STOP=SOURCE_MISSING_$name";exit 3; }
done
python3 -m py_compile "$SOURCE/ops_inventory_v1.py" \
  "$SOURCE/manual_standby_v1.py" "$SOURCE/dual_ops_v1.py"
[[ -L "$CMD" ]] || { echo "STOP=DUAL_ENTRYPOINT_NOT_EXPECTED_SYMLINK";exit 3; }
OLD="$(readlink "$CMD")"
[[ "$OLD" = /* && -f "$OLD" && -r "$OLD" ]] || {
 echo "STOP=EXISTING_DUAL_TARGET_NOT_ROOTED_OR_READABLE";exit 3;
}
[[ "$(stat -Lc '%u' "$OLD")" == 0 ]] || {
 echo "STOP=EXISTING_DUAL_NOT_ROOT_OWNED";exit 3;
}
case "$OLD" in
  /opt/dual-ha/helper/*|/opt/solo-backhaul/operator-v1/dual_ops_v1.py) ;;
  *) echo "STOP=UNKNOWN_ORIGINAL_DUAL_TARGET=$OLD";exit 3 ;;
esac
[[ -e /etc/dual-ha/backhaul-bundle.env ]] || {
 echo "STOP=BACKHAUL_IDENTITY_ABSENT";exit 3;
}
python3 "$SOURCE/ops_inventory_v1.py" status
if [[ "$OLD" == "$TARGET/dual_ops_v1.py" ]];then
  echo "ALREADY_INSTALLED=YES"
  python3 "$OLD" status
  exit 0
fi
printf 'PLAN_COMMAND=%s\nPLAN_CURRENT_TARGET=%s\nPLAN_NEW_TARGET=%s\n' \
  "$CMD" "$OLD" "$TARGET/dual_ops_v1.py"
echo "NO_SERVICES_OR_TUNNEL_CONFIG_CHANGED_BY_INSTALLER=TRUE"
if [[ "$MODE" == "--check" ]];then
  echo "DRY_RUN=PASS_NO_CHANGES"
  exit 0
fi
[[ ! -e "$TARGET" && ! -L "$TARGET" ]] || {
 echo "STOP=DESTINATION_ALREADY_EXISTS_INSPECT_FIRST";exit 3;
}
BACKUP="/root/solo-backhaul-operator-backups/$(date -u +%Y%m%dT%H%M%SZ)-$$"
mkdir -p -m 0700 "$BACKUP"
printf '%s\n' "$OLD" >"$BACKUP/dual.original-symlink-target"
chmod 0600 "$BACKUP/dual.original-symlink-target"
cp -a "$OLD" "$BACKUP/dual.previous-source"
mkdir -p -m 0755 "$TARGET"
CHANGED=0
restore(){
 rc=$?
 trap - EXIT
 if ((rc!=0 && CHANGED));then
   echo "ROLLBACK=RESTORE_ORIGINAL_SUDO_DUAL_SYMLINK"
   ln -s "$OLD" "$CMD.rollback-$$"
   mv -Tf "$CMD.rollback-$$" "$CMD" || true
 fi
 exit "$rc"
}
trap restore EXIT
for name in ops_inventory_v1.py manual_standby_v1.py dual_ops_v1.py;do
  install -m 0700 -o root -g root "$SOURCE/$name" "$TARGET/$name"
done
PYTHONDONTWRITEBYTECODE=1 NO_COLOR=1 /usr/bin/python3 "$TARGET/dual_ops_v1.py" status
ln -s "$TARGET/dual_ops_v1.py" "$CMD.next-$$"
CHANGED=1
mv -Tf "$CMD.next-$$" "$CMD"
PYTHONDONTWRITEBYTECODE=1 NO_COLOR=1 "$CMD" status
cat >"$BACKUP/rollback.sh" <<EOF
#!/usr/bin/env bash
set -Eeuo pipefail
[[ "\$(id -u)" == 0 ]] || exit 2
[[ "\$(readlink '$CMD')" == '$TARGET/dual_ops_v1.py' ]] || {
 echo "STOP=HELPER_HAS_CHANGED";exit 3;
}
ln -s '$OLD' '$CMD.rollback-\$\$'
mv -Tf '$CMD.rollback-\$\$' '$CMD'
echo "RESTORED=ORIGINAL_DUAL_HELPER"
EOF
chmod 0700 "$BACKUP/rollback.sh"
trap - EXIT
echo "SUCCESS=SOLO_SAFE_DUAL_OPERATOR_V1_INSTALLED"
echo "BACKUP=$BACKUP"
echo "NO_XUI_HAPROXY_BACKHAUL_FIREWALL_SERVICES_MODIFIED=TRUE"
echo "AVAILABLE=sudo dual [status|audit|optimizer|standby-check|switch|replace]"
echo "STANDBY_AND_REPLACE_FAIL_CLOSED_IF_TOPOLOGY_NOT_READY=YES"
