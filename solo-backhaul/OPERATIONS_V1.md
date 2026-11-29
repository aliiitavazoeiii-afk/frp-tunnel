# عملیات و پاک‌سازی ایمن تونل — Solo Ops V1

Base: \`solo-backhaul\` (2026-11-29). Dedicated branch:
\`feat/solo-operations-clean-helper-v1\`.

**Purpose:** keep the existing REALITY :443, XUI client identities, WSS/TLS
Backhaul signature, running transport binaries and routing untouched while
adding a safe operator dashboard and staged development of manual standby.

## Exact production constraints

- Three Iran hosts:
  - Maya1 = 94.184.4.38
  - Maya3 = 185.215.230.221
  - Maya4 = 5.10.249.206
- Each Iran keeps its *own* foreign Backhaul primary.
- A shared spare foreign server may accept standby traffic for **two or three
  Iran hosts simultaneously**, but ONLY after provisioning THREE distinct
  reverse Backhaul clients, separate per-Iran tokens/config/service units.
  A single reverse connection or a reused service on the foreign VPS cannot
  serve three Iran endpoints independently.
- If the spare is shared, confirm sufficient CPU, RAM, outbound bandwidth,
  conntrack/file descriptors, egress IP and hosting quota under combined load.
- Do NOT change incoming REALITY :443 or XUI client config in this phase.
- Original HAProxy WSS HTTP router service is part of the Backhaul carrier
  fingerprint and must NEVER be blanket-disabled or replaced.
- Do NOT remove an old foreign, backup/SSH/certificates or any Docker/XUI
  data just because the folder looks old. Do NOT run apt autoremove, broad
  systemd cleanup, sysctl tweaks, iptables flush or kernel tuning.
- A live TCP connection cannot migrate unchanged between two IP egresses.
  New sessions can move; established sessions may reconnect.

## What this version actually supports

1. \`sudo dual status\` — public Iran IP, currently recorded primary foreign IP,
   uptime, disk free, memory and active tunnel/XUI unit summary. No secrets.
2. \`sudo dual health\` — read-only HTTPS/curl checks via local SOCKS ports.
3. \`sudo dual optimizer\` — pre/post service check and \`apt-get clean\` ONLY.
   No claimed TCP speed boost, no service restart.
4. \`sudo dual audit\` — inventory of occupied space and tunnel-named systemd
   units. The output is NOT a removal list. It deletes NOTHING. Decide
   actual removal only after comparing live dependency graphs and private
   backups. Preserve everything initially.
5. \`sudo dual replace <NEW_IP>\` — calls the **EXACT reviewed and pinned**
   legacy \`dual_auto.py\` one-password foreign installer ONLY if the machine
   still uses its supported genuine dual Backhaul+Mieru topology, health
   controller, HAProxy 21001+21002, and active Mieru survivor. Otherwise
   it FAILS CLOSED without a remote install. Current SOLO/direct
   Backhaul and Backhaul+Backhaul2 layouts are **not yet provisioned** for
   this replacement function; reusing V3 there risks running the wrong ports.
   Password is entered interactively inside the previously reviewed
   one-password setup; no password is committed to repo.
6. \`sudo dual standby-check\` — validates a root-only explicit standby map,
   two distinct already-live Backhaul SOCKS lanes, verified public egress
   through both, HAProxy backend addresses and Xray routing via HAProxy.
   This is a technical check, not installation of the standby.
7. \`sudo dual switch standby\` / \`sudo dual switch primary\` — operator-confirmed
   HAProxy admin-socket state change ONLY IF the above preflight passed,
   current route is uniquely identified, and the health-controller/timer
   cannot override it. Uses verify-after-cutover and runtime rollback on
   failure. **Runtime only:** if HAProxy restarts/reboots, state reverts to
   the persisted base config; not yet a durable HA mode.

If Xray now uses a direct single-SOCKS port rather than :18080 (Solo
migration), the HAProxy switch is rejected: changing HAProxy would not
change real user traffic. A dedicated XUI outbound cutover adapter would
require separately verified live config and backup, not a guessed patch.

## Step 1: non-destructive preflight on EACH Iran host

Do NOT run these on foreign VPS. Get a fresh source copy:

    REF=REPLACE_WITH_EXACT_VERIFIED_SHA
    SRC="$(mktemp -d /root/solo-ops-source.XXXXXX)"
    git clone --depth 1 --branch feat/solo-operations-clean-helper-v1 \
      https://github.com/aliiitavazoeiii-afk/frp-tunnel.git "$SRC"
    test "$(git -C "$SRC" rev-parse HEAD)" = "$REF"
    python3 -m unittest discover -s "$SRC/solo-backhaul" \
      -p 'test_operator_v1.py' -v
    sudo bash "$SRC/solo-backhaul/install_solo_ops_v1.sh" --check

If the helper symlink and identity are approved, use \`--apply\`. The
installer verifies the old symlink target, records its exact location,
installs three Python modules in \`/opt/solo-backhaul/operator-v1\`, then
atomically switches **only** \`/usr/local/bin/dual\` to the new menu.
It preserves the legacy helper and produces a private rollback script under
\`/root/solo-backhaul-operator-backups/<timestamp>/rollback.sh\`.
No service, Xray, HAProxy, firewall, SSH or tunnel files are changed.

If \`/usr/local/bin/dual\` isn't the known symlink, the installer refuses;
do not replace it forcibly.

**Do not install standby mode** by creating a manifest until the reverse
Backhaul setup on foreign spare has been independently tested per Iran.

## Future standby manifest (NEVER create blindly)

Location on EACH Iran: \`/etc/solo-backhaul/manual-standby-v1.json\`,
owned by root, mode 0600. The backend names refer to HAProxy runtime IDs,
not transport names; some deployments reuse \`mieru\` for Backhaul2.

**Illustrative only, NOT real tested values:**

    {
      "format": "SOLO_MANUAL_STANDBY_V1",
      "node": "maya1",
      "iran_ip": "94.184.4.38",
      "foreign_standby_instance": "standby_maya1",
      "foreign_provisioning_ack": "INDEPENDENT_REVERSE_CLIENT_FOR_THIS_IRAN",
      "primary": {
        "backend": "backhaul",
        "port": 21001,
        "egress_ip": "REPLACE_WITH_MEASURED_PRIMARY_EGRESS_IP"
      },
      "standby": {
        "backend": "mieru",
        "port": 21002,
        "egress_ip": "REPLACE_WITH_MEASURED_SPARE_EGRESS_IP"
      }
    }

The IP placeholders MUST come from separate real egress probes, never
infer an actual public IP from the VPS login IP if provider NAT is involved.

## Proper shared foreign spare: staged architecture (not deployed)

Foreign spare:
- independent service + config + credential for Maya1 -> Maya1's own reverse
  Backhaul TLS/WSS endpoint,
- independent service + config + credential for Maya3 -> Maya3's own endpoint,
- independent service + config + credential for Maya4 -> Maya4's own endpoint.
- one adequately provisioned local SOCKS egress service may be shared if
  isolation/capacity is validated. Do not have the 3 separate Backhaul
  instances overwrite one canonical \`dual-ha-backhaul-client.service\`.
- preserve the existing WSS/TLS fingerprint for each Iran path and its
  separately verified server-side install bundle.

Future VPN management panel automation must not have direct root delete/SSH
powers without explicit approval, independent test clients, rollback and
multi-signal health gating. Manual cutover should be proven first.

## Actual server cleanup policy

- This V1 automatically removes only APT *download cache* when explicitly
  selecting Optimizer. It never removes installed packages or backup records.
- \`sudo dual audit\` is read-only and lists categories of occupied disk and
  named services without exposing credentials. It does NOT identify a file
  as safe to remove solely because it is old or inactive.
- After the actual audit on EACH node, produce a per-node allowlist of
  unused paths, compare open file handles/process refs, configs and unit
  dependencies, take an independent snapshot, and **quarantine** approved
  candidates first rather than running arbitrary \`rm -rf\`.
- Never remove the active Backhaul binary/config, WSS TLS/router units,
  /etc/x-ui, /usr/local/x-ui, SSH/certificates, firewall rules, and private
  recovery snapshots.
