#!/usr/bin/env python3
"""Entry point for the wake-word voice client.

Run by musegadgetwakewordd under the wake-word venv's python (the
one with the musegadget package and sounddevice installed). The
supervisor passes the leased VM's ID and the wake sensitivity in
the environment rather than on the command line: openpilot's
proclogd records every process's cmdline into the device logs,
and the VM ID should not ride along there. This file's own path
is all that appears.

Everything else is the SDK's own CLI: main() here is the same
entry the `musegadget` console script runs, with the same
arguments the supervisor would have put on the command line.

Two guards run before the SDK is imported:

- Supervisor lifeline. In Bluetooth mode the client is launched
  through sudo, and the kernel clears PR_SET_PDEATHSIG across a
  setuid exec, so the supervisor's death would otherwise orphan
  the listener. The supervisor passes its pid and /proc starttime
  in the environment (both launch modes); a thread here exits the
  process if that supervisor vanishes or the pid is recycled.
- Bluetooth assertions. With MUSEGADGET_BT_AUDIO set, the ALSA
  config the supervisor generated must be the one in the
  environment and must exist, and /dev/snd must be empty (the
  guard launcher bind-mounted an empty directory over it). Any
  surprise refuses the launch: in Bluetooth mode the gadget gets
  Bluetooth audio or silence, never the comma's hardware.
"""
import os
import sys
import threading
import time


def _proc_starttime(pid: int) -> int | None:
  try:
    with open(f"/proc/{pid}/stat", "rb") as f:
      data = f.read()
  except OSError:
    return None
  rparen = data.rfind(b")")
  if rparen < 0:
    return None
  fields = data[rparen + 2:].split()
  try:
    # fields[0] is state (field 3 overall); starttime is field 22.
    return int(fields[19])
  except (IndexError, ValueError):
    return None


def _lifeline() -> None:
  pid_raw = os.environ.get("MUSEGADGET_SUPERVISOR_PID", "")
  start_raw = os.environ.get("MUSEGADGET_SUPERVISOR_STARTTIME", "")
  bt = os.environ.get("MUSEGADGET_BT_AUDIO") == "1"
  if not pid_raw.isdigit() or not start_raw.isdigit():
    if bt:
      # In Bluetooth mode PDEATHSIG died at the setuid sudo exec,
      # so this lifeline is a load-bearing guarantee, not a
      # nicety: a client that cannot watch its supervisor must
      # not run at all.
      print("wakeword_voice_call: refusing to start: no supervisor lifeline values in the environment",
            file=sys.stderr)
      sys.exit(71)
    return
  pid, starttime = int(pid_raw), int(start_raw)
  if _proc_starttime(pid) != starttime:
    if bt:
      print("wakeword_voice_call: refusing to start: the supervisor is already gone or recycled",
            file=sys.stderr)
      sys.exit(71)
    return  # non-Bluetooth: PDEATHSIG still guards this launch;
    # do not exit a healthy one over a stale env value.

  def _watch() -> None:
    while True:
      time.sleep(2)
      if _proc_starttime(pid) != starttime:
        os._exit(71)

  threading.Thread(target=_watch, daemon=True, name="supervisor-lifeline").start()


def _bt_audio_problem() -> str | None:
  if os.environ.get("MUSEGADGET_BT_AUDIO") != "1":
    return None
  config = os.environ.get("ALSA_CONFIG_PATH", "")
  if not config or not os.path.isfile(config):
    return f"ALSA_CONFIG_PATH does not name the generated Bluetooth config ({config!r})"
  try:
    entries = os.listdir("/dev/snd")
  except OSError as e:
    return f"/dev/snd is not listable inside the guard: {e}"
  if entries:
    return f"/dev/snd is not empty inside the guard: {entries}"
  if os.geteuid() == 0:
    return "running as root inside the guard; the privilege drop did not happen"
  try:
    with open("/proc/self/status") as f:
      for line in f:
        if line.startswith("NoNewPrivs:") and line.split()[1] != "1":
          return "NoNewPrivs is not set inside the guard"
  except OSError as e:
    return f"cannot verify NoNewPrivs inside the guard: {e}"
  return None


if __name__ == "__main__":
  problem = _bt_audio_problem()
  if problem is not None:
    print(f"wakeword_voice_call: refusing to start: {problem}", file=sys.stderr)
    sys.exit(3)
  _lifeline()

  from musegadget.cli import main

  argv = ["voice-call",
          "--vm-id", os.environ["MUSEGADGET_VM_ID"],
          "--live", "--wake-word",
          "--wake-sensitivity", os.environ.get("MUSEGADGET_WAKE_SENSITIVITY", "default")]
  sys.exit(main(argv))
