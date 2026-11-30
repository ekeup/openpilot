#!/usr/bin/env bash
# Installs the Muse Gadgets Linux SDK anchored under /data/musegadget.
#
# Upstream's installer (facebookincubator/muse-gadget-sdk, linux/install.sh)
# targets /opt/musegadget, /var/lib/musegadget and a systemd unit. AGNOS has
# a read-only root filesystem, so none of that survives (or is even writable)
# here. This script mirrors the installer's shape -- a venv built on the
# system interpreter with --system-site-packages (python3-dbus, python3-gi
# and python3-cryptography come from the distribution and have no usable
# wheels), the one PyPI dependency (websockets) taken from the SDK's own
# hash-pinned requirements.lock, the package itself installed with --no-deps
# -- but rooted at /data, with the manager process musegadgetd as the
# supervisor instead of systemd. Like upstream, the venv is built with uv
# (AGNOS ships /usr/bin/uv): the system python has no ensurepip, so
# `python3 -m venv` cannot bootstrap pip here.
#
# Trust store: the SDK refuses to connect while the system store trusts
# a compromised root, and AGNOS's ca-certificates still ships one. Root
# is read-only, so instead this writes a filtered copy of the system
# bundle (filter_ca_bundle.py, using the SDK's own distrust list) and
# the daemon points OpenSSL at it via SSL_CERT_FILE / SSL_CERT_DIR.
#
# Bluetooth MTU: pairing from Android needs BlueZ [GATT] ExchangeMTU =
# 256 -- the Muse app writes (negotiated MTU - 3)-byte GATT writes with
# no cap, Android rejects writes over 512 bytes, and an uncapped BlueZ
# negotiates up to 517, so provisioning fails at the Wi-Fi step (the
# SDK's linux/AGENTS.md documents the symptom). Upstream's installer
# edits /etc/bluetooth/main.conf and restarts bluetooth; /etc is
# read-only here, so when run as root this instead bind-mounts an
# adjusted copy (stock content plus the cap) over the file and restarts
# bluetooth.service the same way. The stock file is never modified. The
# mount lasts until the next reboot: pair in the same boot as setup, or
# re-run this script after a reboot before pairing. Undo with
# `umount /etc/bluetooth/main.conf` and a bluetooth.service restart.
#
# Everything under /data/musegadget is owned by the comma account: /data is
# comma's on this device, and the service's state must stay readable and
# writable whether the manager runs the service as root or as comma. If
# this script is run as root it chowns the tree to comma before finishing.
#
# It does NOT pair, does NOT enable the MuseGadgetEnabled param, and takes
# no token on the command line. If MUSEGADGET_SDK_TOKEN is set in the
# environment it is written to the state dir with mode 0600, the way the
# upstream installer stores it (note: sudo strips the environment, so use
# `sudo --preserve-env=MUSEGADGET_SDK_TOKEN` if you run it that way).
# Otherwise fetch a token from gadgets.muse.ai at install time and place
# it there by hand.
#
# Idempotent: the venv is rebuilt when it is missing or when the recorded
# VERSION differs from the pinned ref; the state dir (identity and
# pairing) is never touched.
set -euo pipefail

SDK_REPO="facebookincubator/muse-gadget-sdk"
SDK_REF="fba3bfc450211e3d5a1726379edff6d5b54c2c1c"
ROOT="/data/musegadget"
VENV="$ROOT/venv"
SRC="$ROOT/src-$SDK_REF"
SETUP_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
TARBALL_URL="https://codeload.github.com/$SDK_REPO/tar.gz/$SDK_REF"
PYTHON="${PYTHON:-/usr/bin/python3}"
UV="${UV:-/usr/bin/uv}"

say() { printf '%s\n' "$*"; }
die() { printf 'setup_musegadget: %s\n' "$*" >&2; exit 1; }

[ -d /data ] || die "/data not found; run this on the comma"
[ -x "$PYTHON" ] || die "no system python3 at $PYTHON"
[ -x "$UV" ] || die "no uv at $UV"
command -v curl >/dev/null || die "curl not found"

# The BLE side needs the system's dbus and gi bindings, and the Noise
# crypto needs the distribution's cryptography; all three must be
# importable by the interpreter the venv is built on.
"$PYTHON" -c 'import dbus, gi, cryptography' 2>/dev/null || \
  die "system python cannot import dbus, gi and cryptography; the SDK cannot run on this interpreter"

install -d -m 0755 "$ROOT"
install -d -m 0700 "$ROOT/state"
install -d -m 0755 "$ROOT/commands.d"

# --- SDK source at the pinned ref ---
if [ ! -d "$SRC/linux/src/musegadget" ]; then
  tmp="$(mktemp -d "$ROOT/.src.XXXXXX")"
  trap 'rm -rf "$tmp"' EXIT
  say "downloading $SDK_REPO@$SDK_REF"
  curl -fsSL "$TARBALL_URL" -o "$tmp/sdk.tar.gz"
  tar -xzf "$tmp/sdk.tar.gz" -C "$tmp" --strip-components=1 "muse-gadget-sdk-$SDK_REF/linux"
  rm -f "$tmp/sdk.tar.gz"
  rm -rf "$SRC"
  mv "$tmp" "$SRC"
  trap - EXIT
fi
# Prune sources from older pins.
for old in "$ROOT"/src-*; do
  [ "$old" != "$SRC" ] && rm -rf "$old"
done

# --- venv on the system interpreter, system site packages for dbus/gi ---
installed_ref="$(cat "$ROOT/VERSION" 2>/dev/null || true)"
if [ ! -x "$VENV/bin/musegadget" ] || [ "$installed_ref" != "$SDK_REF" ]; then
  rm -rf "$VENV"
  "$UV" venv --python "$PYTHON" --system-site-packages "$VENV" || die "uv venv failed"
  # Binary-only, so a missing aarch64 wheel fails fast instead of
  # falling back to a source build the device cannot afford.
  "$UV" pip install --python "$VENV/bin/python" --only-binary=:all: \
    -r "$SRC/linux/src/musegadget/data/requirements.lock"
  "$UV" pip install --python "$VENV/bin/python" --no-deps "$SRC/linux"
  printf '%s\n' "$SDK_REF" > "$ROOT/VERSION"
fi

# --- filtered CA bundle + empty CA dir for the daemon's SSL_CERT_* ---
"$VENV/bin/python" "$SETUP_DIR/filter_ca_bundle.py" "$ROOT/ca-bundle.crt" || die "CA bundle filtering failed"
mkdir -p "$ROOT/ca-dir"

# --- optional SDK token, from the environment only ---
if [ -n "${MUSEGADGET_SDK_TOKEN:-}" ]; then
  printf '%s\n' "$MUSEGADGET_SDK_TOKEN" | install -m 0600 /dev/stdin "$ROOT/state/sdk_token"
  say "stored SDK token in $ROOT/state/sdk_token (mode 0600)"
fi

# --- one owner for the whole tree ---
if [ "$(id -u)" = 0 ]; then
  chown -R comma:comma "$ROOT"
fi

# --- smoke check: the CLI must run and report the device identity ---
# Runs as comma when setup ran as root, so the identity file it creates
# in the state dir is owned by the account the service reads it as.
SMOKE_ENV="MUSEGADGET_STATE_DIR=$ROOT/state MUSEGADGET_SOCKET=$ROOT/musegadget.sock MUSEGADGET_COMMANDS_DIR=$ROOT/commands.d MUSEGADGET_RUN_AS=comma"
if [ "$(id -u)" = 0 ]; then
  su comma -s /bin/bash -c "$SMOKE_ENV $VENV/bin/musegadget info"
else
  env $SMOKE_ENV "$VENV/bin/musegadget" info
fi

# --- Bluetooth ExchangeMTU cap for Android pairing ---
# See the header: uncapped BlueZ + the Android app's uncapped writes =
# provisioning fails at the Wi-Fi step. When run as root, bind-mount an
# adjusted copy of the stock config over /etc/bluetooth/main.conf and
# restart bluetooth.service (bluetoothd reads the file only at start).
# A capped FILE is not enough -- a previous run may have mounted it and
# then died before the restart -- so the skip below applies only when
# the stock file itself is capped and no bind mount is present. When a
# mount is present the full path always runs: unmount, regenerate,
# remount, restart, verify.
MAIN_CONF="/etc/bluetooth/main.conf"
# Kept outside $ROOT on purpose: the tree under $ROOT is chown'd to
# comma above, and this file must stay root-owned (see below).
MTU_CONF="/data/musegadget-root/bluetooth-main.conf"
MTU_APPLIED=0
mtu_ok() {
  # True when $1 (default: the live config path) caps ExchangeMTU <=256.
  f="${1:-$MAIN_CONF}"
  [ -r "$f" ] || return 1
  v="$(grep -E '^[[:space:]]*ExchangeMTU[[:space:]]*=' "$f" | tail -1 | grep -oE '[0-9]+' | head -1 || true)"
  [ -n "$v" ] && [ "$v" -le 256 ]
}
conf_mounted() { grep -q " $MAIN_CONF " /proc/mounts; }
if ! conf_mounted && mtu_ok; then
  say "bluetooth ExchangeMTU already capped at 256 or lower in the stock config; no change"
  MTU_APPLIED=1
elif [ "$(id -u)" != 0 ]; then
  say "WARNING: setup is not running as root, so the bluetooth ExchangeMTU cap"
  say "could not be verified or applied. If it is not already in place, pairing"
  say "from Android will likely fail at the Wi-Fi step. Re-run as root before pairing."
else
  [ -f "$MAIN_CONF" ] || die "$MAIN_CONF not found; cannot build the adjusted bluetooth config"
  install -d -m 0755 "$(dirname "$MTU_CONF")"
  # Drop any previous run's mounts first (there could be more than
  # one stacked), so the adjusted copy is always generated from the
  # stock file underneath.
  while conf_mounted; do
    umount "$MAIN_CONF" || die "could not unmount the existing bind over $MAIN_CONF"
  done
  # Build the adjusted config from the stock file, the way upstream's
  # configure_bluez does: rewrite an active ExchangeMTU, revive a
  # commented one, insert into an existing [GATT], or append [GATT].
  # Written to a temp file and moved into place, so a partial write is
  # never what gets mounted.
  "$PYTHON" - "$MAIN_CONF" "$MTU_CONF.tmp" <<'PYEOF' || die "could not generate the adjusted bluetooth config"
import re, sys
src, dst = sys.argv[1], sys.argv[2]
try:
    text = open(src).read()
except FileNotFoundError:
    text = ""
line = "ExchangeMTU = 256"
active = re.search(r"^\s*ExchangeMTU\s*=\s*(\d+)\s*$", text, re.M)
if active and int(active.group(1)) <= 256:
    pass
elif active:
    text = text[:active.start()] + line + text[active.end():]
elif re.search(r"^\s*#\s*ExchangeMTU\s*=.*$", text, re.M):
    text = re.sub(r"^\s*#\s*ExchangeMTU\s*=.*$", line, text, count=1, flags=re.M)
else:
    if not re.search(r"^\[GATT\]\s*$", text, re.M):
        text = text.rstrip("\n") + ("\n\n" if text else "") + "[GATT]\n"
    text = re.sub(r"^\[GATT\]\s*$", "[GATT]\n" + line, text, count=1, flags=re.M)
if not text.endswith("\n"):
    text += "\n"
open(dst, "w").write(text)
PYEOF
  mtu_ok "$MTU_CONF.tmp" || die "generated bluetooth config does not cap ExchangeMTU; not mounting it"
  # Root-owned on purpose, and kept outside the comma-owned $ROOT
  # tree: bluetoothd is a root daemon, and the comma account must not
  # be able to alter its config.
  chmod 0644 "$MTU_CONF.tmp"
  chown root:root "$MTU_CONF.tmp"
  mv "$MTU_CONF.tmp" "$MTU_CONF"
  mount --bind "$MTU_CONF" "$MAIN_CONF" || die "bind mount over $MAIN_CONF failed"
  mtu_ok || die "ExchangeMTU still not capped after the bind mount"
  systemctl restart bluetooth.service || die "bluetooth.service restart failed"
  # Mirror the radio service's ready step: it polls power on (the
  # adapter takes a moment to register after bluetoothd starts),
  # verifies UP RUNNING with a real BD address, and runs bluealsa.
  powered=0
  for _ in $(seq 1 30); do
    timeout 10 bluetoothctl power on >/dev/null 2>&1 || true
    if timeout 10 bluetoothctl show 2>/dev/null | grep -qE '^[[:space:]]*Powered:[[:space:]]*yes'; then
      powered=1
      break
    fi
    sleep 0.5
  done
  [ "$powered" = 1 ] || die "bluetooth adapter did not come back powered after the restart"
  bt_info="$(hciconfig -a hci0 2>/dev/null || true)"
  grep -q "UP RUNNING" <<<"$bt_info" || die "hci0 is not UP RUNNING after the bluetooth restart"
  if grep -q "BD Address: 00:00:00:00:00:00" <<<"$bt_info"; then
    die "hci0 has a zero BD address after the bluetooth restart"
  fi
  # Prove the daemon itself reads a capped config -- read the file in
  # bluetoothd's own mount namespace, not just this shell's, and apply
  # the same <=256 test as mtu_ok.
  bt_pid="$(systemctl show -p MainPID --value bluetooth.service)"
  { [ -n "$bt_pid" ] && [ "$bt_pid" != 0 ]; } || die "bluetooth.service has no MainPID after the restart"
  daemon_mtu="$(nsenter -t "$bt_pid" -m cat "$MAIN_CONF" 2>/dev/null \
    | grep -E '^[[:space:]]*ExchangeMTU[[:space:]]*=' | tail -1 | grep -oE '[0-9]+' | head -1 || true)"
  { [ -n "$daemon_mtu" ] && [ "$daemon_mtu" -le 256 ]; } \
    || die "the restarted bluetoothd does not see an ExchangeMTU cap in $MAIN_CONF (got: ${daemon_mtu:-none})"
  if systemctl is-active -q bluealsa.service; then
    systemctl restart bluealsa.service \
      || say "WARNING: bluealsa.service did not restart cleanly (Bluetooth audio only; pairing is unaffected)"
  fi
  MTU_APPLIED=1
  say "bluetooth ExchangeMTU capped at 256 via bind mount (until reboot); adapter powered and verified"
  say "pair in this boot, or re-run setup after a reboot before pairing"
fi

say "installed Muse Gadget SDK $SDK_REF under $ROOT"
say "next steps (install day, parked at home): place the SDK token in $ROOT/state/sdk_token if not done,"
say "set the MuseGadgetEnabled param to start the service, then pair from the Muse app."
if [ "$MTU_APPLIED" != 1 ]; then
  say "WARNING: the Bluetooth ExchangeMTU cap could not be verified or applied (see above)."
  say "Pairing from Android will likely fail at the Wi-Fi step until setup is re-run as root."
fi
