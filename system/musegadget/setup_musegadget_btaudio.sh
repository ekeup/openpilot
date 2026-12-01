#!/usr/bin/env bash
# Installs the Muse Gadget Bluetooth audio routing (Erik's audio
# architecture, 2026-11-30): the comma's mic and speaker belong
# exclusively to comma processes, and the gadget may use ONLY
# Bluetooth audio devices -- required, not preferred; with no
# Bluetooth device connected the gadget gets no audio at all.
#
# Run AFTER setup_musegadget.sh and setup_musegadget_wakeword.sh.
# What it does:
# - Installs root-owned copies of btaudio.py, snd_guard_launch.py,
#   det_guard_launch.py and apply_bt_audio.sh under
#   /data/musegadget-root, plus an empty directory the client guard
#   launcher bind-mounts over /dev/snd for Bluetooth-mode voice
#   clients, and a capture-snd staging directory (placeholder
#   files only) the detector guard launcher binds the real
#   capture/control nodes onto before mounting it over /dev/snd
#   for the capture-only wake-word detector. Root-owned copies
#   mean a branch checkout cannot change what runs as root; a
#   STAMP file records their hashes and the wake supervisor
#   refuses to use stale copies after a branch update (re-run
#   this script).
# - Runs the apply: /etc/bluetooth/main.conf gains a generated
#   bind-mounted superset presenting the adapter as a phone
#   (Class 0x5A020C, name "Erik's Comma") next to the base
#   install's ExchangeMTU cap, and bluealsa gains its hfp-ag
#   profile next to a2dp-source. Idempotent and read-back
#   verified (see btaudio.py --apply).
# - Verifies: the guard launcher's selftest (with /dev/snd
#   non-empty in this namespace, so the test is not vacuous) and
#   bluealsa's running hfp-ag registration.
#
# NOTE: running this script changes the live Bluetooth
# presentation (adapter class + hfp-ag) until the next reboot,
# even while MuseGadgetBtAudioEnabled is off -- the bind mount
# and the /run drop-in are per-boot, so a reboot restores stock.
# --revert undoes it without a reboot.
#
# It does NOT pair anything and does NOT set any param. Pairing
# the car is a separate in-car step with Erik present. Listening
# with Bluetooth routing starts when the manager runs
# musegadgetwakewordd with MuseGadgetEnabled,
# MuseGadgetWakeWordEnabled and MuseGadgetBtAudioEnabled set.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="/data/musegadget"
BT_DIR="$ROOT/btaudio"
RROOT="/data/musegadget-root"
PYTHON="/usr/bin/python3"

say() { printf '%s\n' "$*"; }
die() { printf 'setup_musegadget_btaudio: %s\n' "$*" >&2; exit 1; }

if [ "${1:-}" = "--revert" ]; then
  [ "$(id -u)" = "0" ] || die "--revert must run as root"
  if [ "$(cat /data/params/d/MuseGadgetBtAudioEnabled 2>/dev/null || true)" = "1" ]; then
    die "MuseGadgetBtAudioEnabled is on; the supervisor's gate would re-apply within seconds -- set it to 0 first"
  fi
  say "reverting the bluetooth audio system changes (root copies and params are untouched)"
  # btaudio's revert restores the BASE install's state exactly:
  # drop-in removed, and main.conf bound once to the base-style
  # config (stock + ExchangeMTU cap) the base setup leaves.
  revert_py="$RROOT/btaudio.py"
  [ -f "$revert_py" ] || revert_py="$HERE/btaudio.py"
  "$PYTHON" -I -B "$revert_py" --revert || die "revert failed; see the messages above (a reboot also restores stock)"
  say "reverted: base bluetooth presentation restored"
  exit 0
fi

[ "$(id -u)" = "0" ] || die "must run as root (the apply and the root-owned copies need it)"
[ -d /data ] || die "/data not found; run this on the comma"
[ -x "$ROOT/venv/bin/musegadget" ] || die "no base Muse Gadget install at $ROOT; run setup_musegadget.sh first"
[ -x "$ROOT/venv-wakeword/bin/musegadget" ] || die "no wake-word install at $ROOT; run setup_musegadget_wakeword.sh first"

# Reinstalling replaces the root copies under a running guarded
# client; make the operator stop it first.
if [ "$(cat /data/params/d/MuseGadgetBtAudioEnabled 2>/dev/null || true)" = "1" ]; then
  die "MuseGadgetBtAudioEnabled is on; set it to 0 and let the voice client stop before reinstalling"
fi

COMMA_GROUP="$(id -gn comma)"

# --- root-owned artifacts (atomic replace, root:root) ---
install -d -m 0755 -o root -g root "$RROOT" "$RROOT/empty-snd" "$RROOT/capture-snd"
# Placeholder files the detector guard launcher bind-mounts the
# real capture/control nodes onto (inside its private namespace;
# the placeholders themselves are never device nodes).
for n in controlC0 pcmC0D0c; do
  [ -e "$RROOT/capture-snd/$n" ] || install -m 0644 -o root -g root /dev/null "$RROOT/capture-snd/$n"
done
for f in btaudio.py snd_guard_launch.py det_guard_launch.py apply_bt_audio.sh; do
  install -m 0755 -o root -g root "$HERE/$f" "$RROOT/.$f.tmp"
  mv "$RROOT/.$f.tmp" "$RROOT/$f"
done

# Freshness stamp: hashes of the tree sources installed above.
# The wake supervisor compares the tree, the stamp and the root
# copies before trusting the Bluetooth path.
"$PYTHON" - "$HERE" "$RROOT" <<'PYEOF'
import hashlib, json, os, sys
here, rroot = sys.argv[1], sys.argv[2]
stamp = {}
for name in ("btaudio.py", "snd_guard_launch.py", "det_guard_launch.py"):
    with open(os.path.join(here, name), "rb") as f:
        stamp[name] = hashlib.sha256(f.read()).hexdigest()
tmp = os.path.join(rroot, ".STAMP.tmp")
with open(tmp, "w") as f:
    json.dump(stamp, f)
os.chmod(tmp, 0o644)
os.replace(tmp, os.path.join(rroot, "STAMP"))
PYEOF

# The supervisor's per-launch config directory (comma-owned; the
# apply never writes here, but be explicit after any root run).
install -d -m 0755 -o comma -g "$COMMA_GROUP" "$BT_DIR"
install -d -m 0755 -o comma -g "$COMMA_GROUP" "$ROOT/wakeword"

# --- system apply (phone class + hfp-ag), idempotent ---
say "applying the bluetooth audio system configuration"
"$RROOT/apply_bt_audio.sh" || die "the apply failed; see the messages above"

# --- verification ---
# The guard selftest is only meaningful if this namespace can see
# the real sound devices.
[ -n "$(ls /dev/snd 2>/dev/null)" ] || die "cannot verify the guard: /dev/snd is empty in this namespace"
"$PYTHON" -I -B "$RROOT/snd_guard_launch.py" --selftest </dev/null || die "guard launcher selftest failed"
"$PYTHON" -I -B "$RROOT/det_guard_launch.py" --selftest </dev/null || die "detector guard launcher selftest failed"

verify_out="$("$PYTHON" -I -B "$RROOT/btaudio.py" --verify || true)"
say "$verify_out"
case "$verify_out" in
  *"bluealsa profiles: applied"*) ;;
  *) die "bluealsa does not report hfp-ag applied after setup" ;;
esac

say "bluetooth audio routing installed."
say "next steps, in order: pair the car (in-car step, Erik present), then set MuseGadgetBtAudioEnabled to 1."
