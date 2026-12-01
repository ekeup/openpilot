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

from __future__ import annotations
import os
import signal
import subprocess
import sys
import time

GUARD_LAUNCHER = "/data/musegadget-root/snd_guard_launch.py"
CLIENT_PIDFILE = "/data/musegadget/wakeword/bt-client.pid"
MAX_ENV_BYTES = 65536


def _client_pid() -> tuple:
  """(pid, starttime) of the guarded client from the launcher's
  pidfile, cmdline-verified, or (None, None). The starttime is
  the identity check for later kills: a recycled pid must never
  be signalled."""
  try:
    with open(CLIENT_PIDFILE) as f:
      pid = int(f.read().strip())
    with open(f"/proc/{pid}/cmdline", "rb") as f:
      if "wakeword_voice_call" not in f.read().decode("utf-8", "replace"):
        return None, None
    with open(f"/proc/{pid}/stat", "rb") as f:
      data = f.read()
    starttime = int(data[data.rfind(b")") + 2:].split()[19])
    return pid, starttime
  except (OSError, ValueError, IndexError):
    return None, None


def _pid_is(pid: int, starttime: int) -> bool:
  try:
    with open(f"/proc/{pid}/stat", "rb") as f:
      data = f.read()
    return int(data[data.rfind(b")") + 2:].split()[19]) == starttime
  except (OSError, ValueError, IndexError):
    return False


def _kill_client() -> None:
  pid, starttime = _client_pid()
  if pid is None:
    return
  try:
    os.kill(pid, signal.SIGTERM)
  except (ProcessLookupError, PermissionError):
    return
  deadline = time.monotonic() + 3
  while time.monotonic() < deadline:
    if not _pid_is(pid, starttime):
      return
    time.sleep(0.1)
  if _pid_is(pid, starttime):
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

  def _on_sigint(signum, frame):
    # The supervisor's stop walk signals this shim's process
    # group, which reaches the client directly UNLESS sudo put
    # the client in its own process group (use_pty). Forward the
    # signal ONLY in that case: when the client shares this
    # group it already has the SIGINT, and a second one landing
    # inside its hangup path would raise KeyboardInterrupt again
    # and can skip the clean session teardown.
    pid, _ = _client_pid()
    if pid is not None:
      try:
        if os.getpgid(pid) != os.getpgrp():
          os.kill(pid, signal.SIGINT)
      except (ProcessLookupError, PermissionError, OSError):
        pass

  signal.signal(signal.SIGTERM, _on_sigterm)
  signal.signal(signal.SIGINT, _on_sigint)

  try:
    child.stdin.write(payload)
    child.stdin.close()
  except (BrokenPipeError, OSError):
    pass
  rc = child.wait()
  if rc is not None and rc != 0 and not (3 <= rc <= 79) and rc > 0:
    # Distinguish "sudo itself failed" (or the launcher never
    # ran) from a client exit: if the launcher ran, it wrote
    # bt-client.pid before doing anything else. Without one,
    # this is a launch-chain failure (75), not a client crash --
    # the supervisor must not count it as an SCO flap.
    # Existence is the whole test: the supervisor unlinks the
    # pidfile before every Bluetooth launch, so any pidfile
    # present now was written by THIS launch's launcher. (A
    # wall-clock comparison would add a failure mode -- the
    # comma sets its clock from GPS/NTP right around the first
    # launches -- for no benefit.)
    if not os.path.exists(CLIENT_PIDFILE):
      return 75
  if rc is not None and rc < 0:
    # The child died by a signal; die the same way so the
    # supervisor's poll reports it identically.
    sig = -rc
    if sig in (signal.SIGKILL, signal.SIGSTOP):
      # Uncatchable: there is no disposition to restore
      # (installing one raises); report the conventional code.
      return 128 + sig
    signal.signal(sig, signal.SIG_DFL)
    os.kill(os.getpid(), sig)
    time.sleep(1)
    return 128 + sig
  return rc if rc is not None else 1


if __name__ == "__main__":
  sys.exit(main())
