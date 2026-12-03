#!/usr/bin/python3
"""Put the comma into Bluetooth pairing mode for a bounded window.

Launched detached by the "pair bluetooth" button in the
sunnypilot settings section (Erik's placement, 2026-12-01: the
pairing button lives under SunnyPilot, not in the sunnylink
menu). An external device -- the Honda head unit first, other
headsets later -- initiates the pairing from its side while the
comma is discoverable; the comma answers with a NoInputNoOutput
agent (Just Works pairing, the only mode a head unit can
complete against a device with no display or keyboard of its
own in the car).

Safety shape:
- The window is bounded twice: BlueZ's own DiscoverableTimeout
  reverts discoverability even if this process dies, and the
  process explicitly turns discoverable off at the end.
- A lockfile makes concurrent invocations no-ops: a second
  press while a window is open does not extend it.
- Nothing here pairs, trusts, or connects anything itself; it
  only opens the window. The bond is created by the external
  device's request and BlueZ's agent exchange.

Pairing should happen AFTER the Bluetooth-audio setup/apply
has run at least once: the car caches the comma's name and
device class at first pairing, and the apply is what sets the
phone presentation ("Erik's Comma", class 0x5A020C).

Car-first pinning (Erik, 2026-12-03): when the window closes,
if exactly one NEW device was paired during it and no device
pin exists yet, that device is recorded as the pinned Muse
audio device (the gate's device.txt). The first pairing is
the car's hands-free system by design; pinning it means a
later pairing can never silently become Muse's audio path.
An existing pin -- even an invalid one -- is never overwritten
here; re-pinning is the device picker's job in the sunnylink
menu. This records the outcome of a pairing the external
device made; it still pairs, trusts, and connects nothing
itself.
"""

from __future__ import annotations

import fcntl
import os
import re
import subprocess
import sys
import time

WINDOW_S = 120
LOCK_PATH = "/data/musegadget/btaudio/pair-mode.lock"
DEVICE_TXT = "/data/musegadget/btaudio/device.txt"
BLUETOOTHCTL = "/usr/bin/bluetoothctl"

_BDADDR_RE = re.compile(r"^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")


def _paired_devices() -> set | None:
  """Addresses of devices paired with the comma, or None when
  the enumeration itself failed -- a failed enumeration must
  not make long-paired devices look newly paired."""
  try:
    out = subprocess.run([BLUETOOTHCTL, "devices", "Paired"], capture_output=True, text=True, timeout=10)
    if out.returncode != 0:
      return None
    addrs = set()
    for line in out.stdout.splitlines():
      parts = line.split()
      if len(parts) >= 2 and parts[0] == "Device" and _BDADDR_RE.match(parts[1]):
        addrs.add(parts[1].upper())
    return addrs
  except (OSError, subprocess.SubprocessError):
    return None


def _pin_first_pairing(before: set | None) -> None:
  """Write the device pin for a first successful pairing (see
  the module docstring). Best-effort throughout: a pin failure
  leaves the gate in its unpinned mode, never a broken state,
  and the picker in the sunnylink menu can pin manually. The
  write is create-if-absent (a unique tmp file, fsynced, then
  hard-linked into place): if the picker wrote a pin while the
  pairing window was open, that pin wins and this one is
  discarded -- an existing pin is never overwritten here."""
  try:
    if before is None or os.path.exists(DEVICE_TXT):
      return
    after = _paired_devices()
    if after is None:
      return
    new = after - before
    if len(new) != 1:
      return
    tmp = f"{DEVICE_TXT}.tmp-{os.getpid()}"
    try:
      with open(tmp, "w") as f:
        f.write(next(iter(new)) + "\n")
        f.flush()
        os.fsync(f.fileno())
      os.link(tmp, DEVICE_TXT)
    except FileExistsError:
      pass
    finally:
      try:
        os.unlink(tmp)
      except OSError:
        pass
  except OSError:
    pass


def main() -> int:
  window = WINDOW_S
  if len(sys.argv) > 1:
    try:
      window = max(10, min(600, int(sys.argv[1])))
    except ValueError:
      print("bt_pair_mode: bad window argument", file=sys.stderr)
      return 2
  try:
    os.makedirs(os.path.dirname(LOCK_PATH), exist_ok=True)
    lock = open(LOCK_PATH, "w")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
  except OSError:
    # Another window is already open (or the lock is unusable);
    # do not stack windows.
    return 0
  paired_before = _paired_devices()
  proc = subprocess.Popen([BLUETOOTHCTL], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, text=True)
  try:
    def send(cmd: str) -> None:
      proc.stdin.write(cmd + "\n")
      proc.stdin.flush()

    time.sleep(1)  # let bluetoothctl connect to bluetoothd first
    try:
      send("agent NoInputNoOutput")
      send("default-agent")
      send("pairable on")
      send(f"discoverable-timeout {window}")
      send("discoverable on")
    except (BrokenPipeError, OSError):
      # bluetoothctl died on startup; no window was opened.
      return 1
    time.sleep(window)
    try:
      send("discoverable off")
      send("quit")
    except (BrokenPipeError, OSError):
      pass
  finally:
    try:
      proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
      proc.kill()
  _pin_first_pairing(paired_before)
  return 0


if __name__ == "__main__":
  sys.exit(main())
