#!/usr/bin/env bash
# Installs the Muse Gadget SDK's optional "Hey Muse" wake word next
# to the base install from setup_musegadget.sh, which must have run
# first (same pinned SDK ref; this script dies without it).
#
# Upstream's helper (linux/wakeword/setup.sh in the SDK) builds the
# native detector library and a separate venv with the SDK's voice
# extra, and this mirrors it, adapted to AGNOS the same way the base
# setup adapts the upstream installer:
# - The venv is built with uv on the system interpreter with
#   --system-site-packages (the system python has no ensurepip), the
#   SDK's hash-pinned requirements.lock plus sounddevice (the voice
#   extra's only package; PortAudio itself is a system library on
#   AGNOS, the same one openpilot's micd/soundd use), and the package
#   itself with --no-deps.
# - The library build (linux/wakeword/build.sh) compiles the ESP32
#   firmware's wake-word runner and model into libmuse_wakeword.so.
#   It needs the esp32/ tree next to linux/, which the base setup did
#   not extract, so this downloads the pinned tarball again into its
#   own anchor. It also needs unzip, which AGNOS does not ship; when
#   unzip is missing this script puts a small python-zipfile shim on
#   PATH for the build only (the archives are SHA-256-verified by
#   build.sh before anything unpacks them).
# - The built library is installed into the venv at
#   lib/musegadget/libmuse_wakeword.so, where the SDK looks for it
#   first (the supervisor also points MUSE_WAKEWORD_LIBRARY at it).
#
# The SDK's own check (musegadget.wakeword_check --check-audio) runs
# at the end: it loads the library, runs the detector on synthetic
# audio and confirms sounddevice/PortAudio are present. It does not
# open the microphone.
#
# Everything new lives under /data/musegadget (wakeword-src-<ref>,
# wakeword/, venv-wakeword) and is owned by comma, like the base
# install. The base install is not modified.
#
# It does NOT set any param and does NOT start listening. Listening
# starts when the manager runs musegadgetwakewordd, which needs both
# MuseGadgetEnabled and MuseGadgetWakeWordEnabled set to 1.
set -euo pipefail

SDK_REPO="facebookincubator/muse-gadget-sdk"
SDK_REF="fba3bfc450211e3d5a1726379edff6d5b54c2c1c"
ROOT="${MUSEGADGET_ROOT:-/data/musegadget}"
VENV="$ROOT/venv-wakeword"
SRC="$ROOT/wakeword-src-$SDK_REF"
WW_DIR="$ROOT/wakeword"
BUILD_OUT="$WW_DIR/build"
LIBRARY_DST="$VENV/lib/musegadget/libmuse_wakeword.so"
TARBALL_URL="https://codeload.github.com/$SDK_REPO/tar.gz/$SDK_REF"
PYTHON="${PYTHON:-/usr/bin/python3}"
UV="${UV:-/usr/bin/uv}"
# Root's default uv cache is on the read-only root fs; keep it under
# /data with everything else (the base install hit this on AGNOS).
export UV_CACHE_DIR="${UV_CACHE_DIR:-$WW_DIR/uv-cache}"

say() { printf '%s\n' "$*"; }
die() { printf 'setup_musegadget_wakeword: %s\n' "$*" >&2; exit 1; }

[ -d /data ] || die "/data not found; run this on the comma"
[ -x "$PYTHON" ] || die "no system python3 at $PYTHON"
[ -x "$UV" ] || die "no uv at $UV"
command -v curl >/dev/null || die "curl not found"
for tool in cc c++ sha256sum; do
  command -v "$tool" >/dev/null || die "$tool is required to build the wake-word library"
done

# The base install must already be here, at the same pinned ref: the
# wake-word venv installs the same package the service runs.
[ -x "$ROOT/venv/bin/musegadget" ] || die "no base Muse Gadget install at $ROOT; run setup_musegadget.sh first"
installed_ref="$(cat "$ROOT/VERSION" 2>/dev/null || true)"
[ "$installed_ref" = "$SDK_REF" ] || die "base install is SDK ref '${installed_ref:-none}', this script pins $SDK_REF; re-run setup_musegadget.sh"

# Reinstalling replaces the venv and the library under a running
# listener; make the operator stop it first.
if [ "$(cat /data/params/d/MuseGadgetWakeWordEnabled 2>/dev/null || true)" = "1" ]; then
  die "MuseGadgetWakeWordEnabled is on; set it to 0 and let the listener stop before reinstalling"
fi

install -d -m 0755 "$WW_DIR"

# --- full SDK source (linux + esp32) at the pinned ref ---
if [ ! -f "$SRC/linux/wakeword/build.sh" ] || [ ! -f "$SRC/esp32/components/muse_wakeword/models/hey_muse.pte" ]; then
  tmp="$(mktemp -d "$ROOT/.wwsrc.XXXXXX")"
  trap 'rm -rf "$tmp"' EXIT
  say "downloading $SDK_REPO@$SDK_REF"
  curl -fsSL "$TARBALL_URL" -o "$tmp/sdk.tar.gz"
  tar -xzf "$tmp/sdk.tar.gz" -C "$tmp" --strip-components=1 \
    "muse-gadget-sdk-$SDK_REF/linux" "muse-gadget-sdk-$SDK_REF/esp32"
  rm -f "$tmp/sdk.tar.gz"
  rm -rf "$SRC"
  mv "$tmp" "$SRC"
  trap - EXIT
fi
# Prune sources from older pins.
for old in "$ROOT"/wakeword-src-*; do
  if [ "$old" != "$SRC" ]; then
    rm -rf "$old"
  fi
done

# --- native detector library ---
# The library has its own marker, written as soon as it builds, so a
# later step failing does not force a slow rebuild on the rerun.
lib_ref="$(cat "$BUILD_OUT/VERSION" 2>/dev/null || true)"
if [ ! -f "$BUILD_OUT/libmuse_wakeword.so" ] || [ "$lib_ref" != "$SDK_REF" ]; then
  # Start the build output clean: a pin change or a half-failed build
  # must not leave stale objects next to the new library. The
  # download cache goes with it; the archives are checksum-pinned
  # and simply download again.
  rm -rf "$BUILD_OUT"
  build_env=()
  if ! command -v unzip >/dev/null; then
    shim="$(mktemp -d "$WW_DIR/.unzip-shim.XXXXXX")"
    trap 'rm -rf "$shim"' EXIT
    # build.sh's only unzip call is `unzip -q -o ARCHIVE -d DIR`.
    # zipfile.extractall alone would drop mode bits and turn symlinks
    # into plain files, so restore both from the archive's metadata.
    cat > "$shim/unzip.py" <<'PYEOF'
import os
import stat
import sys
import zipfile

args = [a for a in sys.argv[1:] if a not in ("-q", "-o")]
dest = "."
if "-d" in args:
    i = args.index("-d")
    dest = args[i + 1]
    del args[i:i + 2]
with zipfile.ZipFile(args[0]) as z:
    for info in z.infolist():
        path = z.extract(info, dest)
        mode = info.external_attr >> 16
        if not mode:
            continue
        if stat.S_ISLNK(mode):
            with open(path) as f:
                target = f.read()
            os.remove(path)
            os.symlink(target, path)
        elif not info.is_dir():
            os.chmod(path, stat.S_IMODE(mode))
PYEOF
    printf '#!/bin/sh\nexec "%s" "%s/unzip.py" "$@"\n' "$PYTHON" "$shim" > "$shim/unzip"
    chmod +x "$shim/unzip"
    build_env=("PATH=$shim:$PATH")
    say "unzip not found; building with a python zipfile shim"
  fi
  env "${build_env[@]}" bash "$SRC/linux/wakeword/build.sh" --out "$BUILD_OUT" || die "wake-word library build failed"
  printf '%s\n' "$SDK_REF" > "$BUILD_OUT/VERSION"
  if [ -n "${shim:-}" ]; then
    rm -rf "$shim"
    trap - EXIT
  fi
fi

# --- venv with the voice extra, same recipe as the base install ---
ww_ref="$(cat "$WW_DIR/VERSION" 2>/dev/null || true)"
if [ ! -x "$VENV/bin/musegadget" ] || [ "$ww_ref" != "$SDK_REF" ]; then
  rm -rf "$VENV"
  "$UV" venv --python "$PYTHON" --system-site-packages "$VENV" || die "uv venv failed"
  # Binary-only, so a missing aarch64 wheel fails fast instead of
  # falling back to a source build the device cannot afford.
  "$UV" pip install --python "$VENV/bin/python" --only-binary=:all: \
    -r "$SRC/linux/src/musegadget/data/requirements.lock"
  # The voice extra (linux/pyproject.toml): sounddevice, which loads
  # the system PortAudio at run time.
  "$UV" pip install --python "$VENV/bin/python" --only-binary=:all: 'sounddevice>=0.5,<1'
  "$UV" pip install --python "$VENV/bin/python" --no-deps "$SRC/linux"
fi
install -D -m 0644 "$BUILD_OUT/libmuse_wakeword.so" "$LIBRARY_DST"
printf '%s\n' "$SDK_REF" > "$WW_DIR/VERSION"

# --- one owner for the new trees ---
if [ "$(id -u)" = 0 ]; then
  chown -R comma:comma "$SRC" "$WW_DIR" "$VENV"
fi

# --- SDK check: library + detector + PortAudio, microphone closed ---
# Runs as comma when setup ran as root, like the base smoke check.
CHECK_ENV="MUSEGADGET_STATE_DIR=$ROOT/state MUSEGADGET_SOCKET=$ROOT/musegadget.sock MUSEGADGET_COMMANDS_DIR=$ROOT/commands.d MUSEGADGET_RUN_AS=comma SSL_CERT_FILE=$ROOT/ca-bundle.crt SSL_CERT_DIR=$ROOT/ca-dir MUSE_WAKEWORD_LIBRARY=$LIBRARY_DST"
if [ "$(id -u)" = 0 ]; then
  su comma -s /bin/bash -c "$CHECK_ENV $VENV/bin/python -m musegadget.wakeword_check --check-audio" || die "wake-word check failed"
else
  env $CHECK_ENV "$VENV/bin/python" -m musegadget.wakeword_check --check-audio || die "wake-word check failed"
fi

say "installed Muse Gadget wake word (SDK $SDK_REF): library at $LIBRARY_DST, venv at $VENV"
say "listening stays OFF. To enable: set MuseGadgetEnabled=1 and MuseGadgetWakeWordEnabled=1;"
say "MuseGadgetWakeSensitivity (low, default, high) picks the detector preset."
say "note: the listener runs offroad and onroad (Erik's call, 2026-11-30) -- micd and"
say "soundd hold the car's single capture/playback devices while driving, and sharing"
say "them is untested; the car's visual alert is Erik's accepted cover for that risk."
