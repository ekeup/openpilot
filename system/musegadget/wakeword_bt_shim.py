#!/usr/bin/env python3
"""Comma-side shim for Bluetooth-mode voice client launches.

Why this exists (Claude's design review, 2026-11-30): the wake
supervisor's lifetime guarantees rest on PR_SET_PDEATHSIG, and the
kernel clears PDEATHSIG when a process execs a setuid binary --
which sudo is. Launching sudo directly from the supervisor would
silently orphan the voice client if the supervisor were SIGKILLed.

So in Bluetooth mode the supervisor launches THIS shim as its
child instead. The shim is an ordinary comma process: PDEATHSIG
survives its exec, set here to SIGTERM so the shim can act on it.
The shim runs the root guard launcher through sudo, feeding it the
child environment (JSON on stdin, passed through untouched), and:

- forwards SIGINT/SIGTERM to the sudo child (the supervisor's stop
  walk also signals the whole process group, which reaches the
  client directly -- forwarding covers the supervisor-death path,
  where only the shim is signalled);
- propagates the child's exit status faithfully, re-raising a
  signal on itself when the child died by one, so the supervisor's
  poll sees the same result a direct launch would give;
- is the process the supervisor's pidfile names in Bluetooth mode.
  The client itself is one level deeper (sudo -> launcher, which
  execs into the client); its pid is in bt-client.pid, written by
  the launcher.

A second, independent lifeline lives in the client itself: the
trampoline watches the supervisor's pid/starttime and exits if the
supervisor vanishes, so even a shim failure cannot leave a
listener running unsupervised.
"""
import os
import signal
import subprocess
import sys
import time

GUARD_LAUNCHER = "/data/musegadget-root/snd_guard_launch.py"
MAX_ENV_BYTES = 65536


def main() -> int:
  payload = sys.stdin.buffer.read(MAX_ENV_BYTES + 1)
  if len(payload) > MAX_ENV_BYTES:
    print("wakeword_bt_shim: environment payload too large", file=sys.stderr)
    return 70

  child = subprocess.Popen(["sudo", "-n", GUARD_LAUNCHER], stdin=subprocess.PIPE)

  def _forward(signum, frame):
    try:
      child.send_signal(signum)
    except (ProcessLookupError, OSError):
      pass

  signal.signal(signal.SIGTERM, _forward)
  signal.signal(signal.SIGINT, _forward)

  try:
    child.stdin.write(payload)
    child.stdin.close()
  except (BrokenPipeError, OSError):
    pass
  rc = child.wait()
  if rc is not None and rc < 0:
    # The child died by a signal; die the same way so the
    # supervisor's poll reports it identically.
    sig = -rc
    signal.signal(sig, signal.SIG_DFL)
    os.kill(os.getpid(), sig)
    time.sleep(1)
    return 128 + sig
  return rc if rc is not None else 1


if __name__ == "__main__":
  sys.exit(main())
