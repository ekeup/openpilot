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

# Pairing over BLE needs BlueZ [GATT] ExchangeMTU = 256 (Android writes
# uncapped frames). /etc is read-only on AGNOS, so report, don't fix.
if [ -r /etc/bluetooth/main.conf ]; then
  mtu="$(grep -E '^\s*ExchangeMTU' /etc/bluetooth/main.conf || true)"
  say "bluetooth main.conf ExchangeMTU: ${mtu:-not set (pairing from Android may fail at the Wi-Fi step)}"
else
  say "bluetooth main.conf: not present"
fi

say "installed Muse Gadget SDK $SDK_REF under $ROOT"
say "next steps (install day, parked at home): place the SDK token in $ROOT/state/sdk_token if not done,"
say "set the MuseGadgetEnabled param to start the service, then pair from the Muse app."
