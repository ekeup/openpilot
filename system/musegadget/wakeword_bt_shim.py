#!/usr/bin/env python3
"""Comma-side shim for Bluetooth-mode voice client launches.

Why this exists (Claude's design review, 2026-11-30): the wake
supervisor's lifetime guarantees rest on PR_SET_PDEATHSIG, and the
kernel clears PDEATHSIG when a process execs a setuid binary --
which sudo is. Launching sudo directly from the supervisor would
silently orphan the voice client if the supervisor were SIGKILLed.

So in Bluetooth mode the supervisor launches THIS shim as its
child instead. The shim is an ordinary comma process: PDEATHSIG
survives its exec, set to SIGTERM so the shim can act on it. The
shim runs the root guard launcher through sudo (explicit
interpreter: /usr/bin/python3 -I -B), feeding it the child
environment (JSON on stdin, passed through untouched).

Signal design, after the diff review found the first draft's
forwarding was a no-op (comma cannot signal the root-owned sudo
process -- EPERM -- so "forward to sudo" silently did nothing):

- The supervisor's stop walk signals the whole process group,
  which reaches the client directly. The shim forwards nothing
  on that path (a relayed SIGINT would double-deliver).
- On SIGTERM -- which is what PDEATHSIG delivers when the
  supervisor dies -- the shim kills the CLIENT directly: the
  client is comma-owned after the guard launcher's privilege
  drop, so the signal is permitted. It reads the client pid from
  bt-client.pid (cmdline-verified), sends SIGTERM, escalates to
  SIGKILL after 3 s, and exits without waiting on sudo (the root
  launcher phase is bounded by its own alarm; sudo exits when
  its command dies).
- Exit statuses otherwise propagate faithfully: the shim returns
  sudo's exit code, and re-raises a signal on itself when the
  child died by one, so the supervisor's poll sees what a direct
  launch would have produced.

A second, independent lifeline lives in the client itself: the
trampoline watches the supervisor's pid/starttime and exits if
the supervisor vanishes.
"""
import os
import signal
import subprocess
import sys
import time

GUARD_LAUNCHER = "/data/musegadget-root/snd_guard_launch.py"
CLIENT_PIDFILE = "/data/musegadget/wakeword/bt-client.pid"
MAX_ENV_BYTES = 65536


def _client_pid() -> int | None:
  try:
    with open(CLIENT_PIDFILE) as f:
      pid = int(f.read().strip())
    with open(f"/proc/{pid}/cmdline", "rb") as f:
      if "wakeword_voice_call" not in f.read().decode("utf-8", "replace"):
        return None
    return pid
  except (OSError, ValueError):
    return None


def _kill_client() -> None:
  pid = _client_pid()
  if pid is None:
    return
  try:
    os.kill(pid, signal.SIGTERM)
  except (ProcessLookupError, PermissionError):
    return
  deadline = time.monotonic() + 3
  while time.monotonic() < deadline:
    try:
      os.kill(pid, 0)
    except (ProcessLookupError, PermissionError):
      return
    time.sleep(0.1)
  try:
    os.kill(pid, signal.SIGKILL)
  except (ProcessLookupError, PermissionError):
    pass


def main() -> int:
  payload = sys.stdin.buffer.read(MAX_ENV_BYTES + 1)
  if len(payload) > MAX_ENV_BYTES:
    print("wakeword_bt_shim: environment payload too large", file=sys.stderr)
    return 70

  child = subprocess.Popen(["sudo", "-n", "/usr/bin/python3", "-I", "-B", GUARD_LAUNCHER],
                           stdin=subprocess.PIPE)

  def _on_sigterm(signum, frame):
    _kill_client()
    os._exit(1)

  signal.signal(signal.SIGTERM, _on_sigterm)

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
