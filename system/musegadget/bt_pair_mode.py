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
"""

from __future__ import annotations

import fcntl
import os
import subprocess
import sys
import time

WINDOW_S = 120
LOCK_PATH = "/data/musegadget/btaudio/pair-mode.lock"
BLUETOOTHCTL = "/usr/bin/bluetoothctl"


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
  return 0


if __name__ == "__main__":
  sys.exit(main())
