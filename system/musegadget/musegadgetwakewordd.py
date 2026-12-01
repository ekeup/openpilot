#!/usr/bin/env python3
"""Supervisor for the Muse Gadget SDK's optional "Hey Muse" wake word.

The SDK (facebookincubator/muse-gadget-sdk) ships wake-word listening
as a mode of its voice client, not of the always-on service: the
normal `musegadget run` service never opens the microphone. Listening
means running

  musegadget voice-call --vm-id <leased VM> --live --wake-word

from the separate wake-word venv (installed once by
system/musegadget/setup_musegadget_wakeword.sh under
/data/musegadget/venv-wakeword, with the native detector library
libmuse_wakeword.so built from the ESP32 firmware's runner and model).
Audio waiting for the wake word stays on the device; a detection
admits the SDK's realtime voice call, and when the call ends the
client goes back to listening. A wake-started call replaces any other
active call on the VM, the phone's included -- that is the SDK's
one-call-per-VM rule, not something this supervisor can soften.

Scope: process_config runs this process whenever the two params
below are set, offroad and onroad alike. It was offroad-only at
first: the car has exactly one capture and one playback device,
micd and soundd hold them while driving, and whether the wake
client's streams can share them is still untested. Erik directed
onroad listening anyway (2026-11-30): the car also shows a visual
alert, which he considers sufficient cover for the audio-sharing
risk.

This process is gated on MuseGadgetEnabled and
MuseGadgetWakeWordEnabled, so the microphone stays closed unless
both are set. It reuses musegadgetd's environment and startup gates
(the base install and the filtered trust store; the bundle is
written atomically by filter_ca_bundle.py and only regenerated when
the system bundle is newer, so a second caller is safe), and adds
its own: the wake-word venv and detector library must be installed,
and the device must be paired. The leased VM's ID is resolved with
the SDK's own API, the way its service picks one (the default VM,
else the first), because voice-call requires an exact ID and the
pairing does not store one. Only the run service ever refreshes the
device token (service.py is the SDK's only refresh caller), so a
stale token just makes the lookup fail until the service rotates
it; the supervisor waits and retries.

Unlike musegadgetd this does not exec: a voice-call child is expected
to exit (audio device trouble, an unreachable VM at startup), so the
child runs under a small supervise loop. Three details keep a
listener from outliving its supervisor:

- The child starts in its own process group with PR_SET_PDEATHSIG,
  so it dies with the supervisor even if the supervisor is SIGKILLed.
- A stop request (the manager stops processes with SIGINT and a
  roughly 5 s budget) is forwarded to the child's group as SIGINT --
  the SDK client's graceful hangup path -- escalating to SIGTERM
  after 2 s and SIGKILL after 1 s more.
- The child's pid is written to a pidfile; a supervisor that starts
  and finds one verifies the pid is really a leftover voice client
  and kills its group before doing anything else.

The child is launched through wakeword_voice_call.py, which reads
the VM ID and sensitivity from the environment: proclogd records
every process's cmdline into the device logs, and the VM ID should
not ride along there. The child's output goes to a per-launch log
file (voice-call.log next to the pidfile), truncated each launch --
that is where a PortAudio open failure shows up. The sensitivity
param is read at each launch, so changing it takes effect at the
next relaunch, not mid-listen.

This module is imported by the manager at every start, so imports
stay minimal with no side effects; all work happens in main().
"""
import ctypes
import json
import os
import re
import signal
import subprocess
import sys
import time

from openpilot.common.params import Params
from openpilot.common.swaglog import cloudlog
from openpilot.system.musegadget.musegadgetd import MUSEGADGET_ROOT, gadget_env, startup_problem

WW_VENV = os.path.join(MUSEGADGET_ROOT, "venv-wakeword")
WW_CLI = os.path.join(WW_VENV, "bin", "musegadget")
WW_PYTHON = os.path.join(WW_VENV, "bin", "python")
WW_LIBRARY = os.path.join(WW_VENV, "lib", "musegadget", "libmuse_wakeword.so")
PAIRING_FILE = os.path.join(MUSEGADGET_ROOT, "state", "pairing.json")
WW_DIR = os.path.join(MUSEGADGET_ROOT, "wakeword")
PIDFILE = os.path.join(WW_DIR, "child.pid")
CHILD_LOG = os.path.join(WW_DIR, "voice-call.log")
TRAMPOLINE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "wakeword_voice_call.py")

POLL_S = 30
FAST_EXIT_S = 120
MAX_BACKOFF_S = 300
SENSITIVITIES = ("low", "default", "high")
VM_ID_RE = re.compile(r"^[\w.-]+$")

# Resolve the leased VM the way the SDK's own service does
# (service.py: the default VM, else the first). Prints only the VM
# ID; the VM's auth token never leaves the SDK's fetch helper.
# Exit codes: 3 = token rejected (the run service will rotate it),
# 4 = no leased VM, anything else = lookup failure.
FETCH_VM_SNIPPET = """
from musegadget import config, muse_api
pairing = config.load_json(config.PAIRING_FILE)
vms, status = muse_api.fetch_vms_with_status(pairing["access_token"], muse_api.api_root(pairing.get("api_url_v2", "")))
if status in (401, 403):
    raise SystemExit(3)
if status != 200:
    raise SystemExit(1)
if not vms:
    raise SystemExit(4)
vm = next((v for v in vms if v.get("is_default")), vms[0])
print(vm["vm_id"])
"""


def _set_pdeathsig() -> None:
  # PR_SET_PDEATHSIG: the child gets SIGKILL when this supervisor
  # dies, however it dies. Runs in the forked child (preexec_fn);
  # this process is single-threaded at launch, which is what makes
  # preexec_fn safe here. The getppid check closes the race where
  # the supervisor died before the prctl landed: a reparented child
  # (ppid 1) kills itself instead of listening on, orphaned.
  ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGKILL)
  if os.getppid() == 1:
    os.kill(os.getpid(), signal.SIGKILL)


def sleep_or_stop(seconds: float, stop: dict) -> None:
  """Sleep in short slices so a stop request is honored promptly;
  a plain time.sleep would resume after the signal handler (PEP 475)
  and outlast the manager's stop budget."""
  end = time.monotonic() + seconds
  while not stop["requested"]:
    remaining = end - time.monotonic()
    if remaining <= 0:
      return
    time.sleep(min(0.25, remaining))


def wakeword_problem(env: dict) -> str | None:
  """First unmet startup gate, or None when listening can start."""
  problem = startup_problem(env)
  if problem is not None:
    return problem
  if not (os.access(WW_CLI, os.X_OK) and os.path.isfile(WW_LIBRARY)):
    return f"no wake-word install under {MUSEGADGET_ROOT} yet; run system/musegadget/setup_musegadget_wakeword.sh"
  try:
    with open(PAIRING_FILE) as f:
      pairing = json.load(f)
  except (OSError, ValueError):
    pairing = None
  if not isinstance(pairing, dict) or not pairing.get("access_token"):
    return "device is not paired yet; pair from the Muse app before enabling the wake word"
  return None


def resolve_vm_id(env: dict) -> str | None:
  """The leased VM's ID via the SDK's API, or None to retry later."""
  try:
    out = subprocess.run([WW_PYTHON, "-c", FETCH_VM_SNIPPET], env=env, capture_output=True, text=True, timeout=60)
  except (OSError, subprocess.TimeoutExpired) as e:
    cloudlog.warning("musegadgetwakewordd: VM lookup could not run: %s", e)
    return None
  if out.returncode != 0:
    # Log the code only; the snippet's stderr can carry request
    # detail that does not belong in the log.
    cloudlog.warning("musegadgetwakewordd: VM lookup failed rc=%s (3 = token not yet rotated, 4 = no leased VM)", out.returncode)
    return None
  lines = out.stdout.strip().splitlines()
  vm_id = lines[-1].strip() if lines else ""
  if not VM_ID_RE.match(vm_id):
    cloudlog.warning("musegadgetwakewordd: VM lookup returned an unusable VM ID")
    return None
  return vm_id


def sensitivity() -> str:
  raw = Params().get("MuseGadgetWakeSensitivity")
  if isinstance(raw, bytes):
    raw = raw.decode("utf-8", "replace")
  value = raw.strip().lower() if isinstance(raw, str) else "default"
  if value not in SENSITIVITIES:
    cloudlog.warning("musegadgetwakewordd: ignoring unknown MuseGadgetWakeSensitivity %r; using default", value)
    return "default"
  return value


def reap_stale_child() -> None:
  """Kill a voice client left behind by a previous supervisor
  (its pid is in the pidfile) before it can hold the microphone
  against the new child. The pid is verified against /proc first:
  a recycled pid is not ours to kill."""
  try:
    with open(PIDFILE) as f:
      pid = int(f.read().strip())
  except (OSError, ValueError):
    return
  try:
    with open(f"/proc/{pid}/cmdline", "rb") as f:
      cmdline = f.read().decode("utf-8", "replace")
    if "wakeword_voice_call" in cmdline:
      os.killpg(pid, signal.SIGKILL)
      cloudlog.warning("musegadgetwakewordd: killed stale voice client (pid %d) from a previous run", pid)
  except (OSError, ProcessLookupError):
    pass
  try:
    os.unlink(PIDFILE)
  except OSError:
    pass


def _signal_group(pid: int, sig: signal.Signals) -> None:
  try:
    os.killpg(pid, sig)
  except (ProcessLookupError, PermissionError):
    pass


def run_child(env: dict, stop: dict) -> int:
  """Run one voice client in its own process group and supervise
  it. On a stop request, walk the group down (SIGINT, SIGTERM,
  SIGKILL) inside the manager's stop budget."""
  os.makedirs(WW_DIR, exist_ok=True)
  with open(CHILD_LOG, "wb") as log:
    child = subprocess.Popen([WW_PYTHON, TRAMPOLINE], env=env, stdout=log, stderr=subprocess.STDOUT,
                             start_new_session=True, preexec_fn=_set_pdeathsig)
    try:
      with open(PIDFILE, "w") as f:
        f.write(str(child.pid))
    except OSError:
      pass
    try:
      while child.poll() is None:
        if stop["requested"]:
          for sig, grace in ((signal.SIGINT, 2), (signal.SIGTERM, 1)):
            if child.poll() is not None:
              break
            _signal_group(child.pid, sig)
            try:
              child.wait(timeout=grace)
            except subprocess.TimeoutExpired:
              pass
          if child.poll() is None:
            _signal_group(child.pid, signal.SIGKILL)
            child.wait()
          break
        time.sleep(0.25)
    finally:
      # Sweep any stray member of the child's group (a helper the
      # client spawned), then drop the pidfile.
      _signal_group(child.pid, signal.SIGKILL)
      try:
        os.unlink(PIDFILE)
      except OSError:
        pass
  return child.returncode


def main() -> None:
  env = gadget_env()
  env["MUSE_WAKEWORD_LIBRARY"] = WW_LIBRARY

  stop = {"requested": False}

  def _request_stop(signum, frame):
    stop["requested"] = True

  signal.signal(signal.SIGTERM, _request_stop)
  signal.signal(signal.SIGINT, _request_stop)

  reap_stale_child()

  last_problem = None
  fast_exits = 0
  resolve_fails = 0
  while not stop["requested"]:
    try:
      problem = wakeword_problem(env)
      if problem is not None:
        if problem != last_problem:
          cloudlog.warning("musegadgetwakewordd: waiting: %s", problem)
          last_problem = problem
        sleep_or_stop(POLL_S, stop)
        continue
      last_problem = None

      vm_id = resolve_vm_id(env)
      if vm_id is None:
        resolve_fails += 1
        sleep_or_stop(min(MAX_BACKOFF_S, POLL_S * 2 ** resolve_fails), stop)
        continue
      resolve_fails = 0
      if stop["requested"]:
        break

      child_env = dict(env)
      child_env["MUSEGADGET_VM_ID"] = vm_id
      child_env["MUSEGADGET_WAKE_SENSITIVITY"] = sensitivity()
      cloudlog.info("musegadgetwakewordd: starting wake-word listening (sensitivity %s); client log at %s",
                    child_env["MUSEGADGET_WAKE_SENSITIVITY"], CHILD_LOG)
      started = time.monotonic()
      rc = run_child(child_env, stop)
      if stop["requested"]:
        break
      ran = time.monotonic() - started
      cloudlog.warning("musegadgetwakewordd: voice client exited rc=%s after %.0fs; see %s", rc, ran, CHILD_LOG)
      if ran < FAST_EXIT_S:
        fast_exits += 1
        backoff = min(MAX_BACKOFF_S, POLL_S * 2 ** fast_exits)
        cloudlog.warning("musegadgetwakewordd: backing off %ds before relaunch", backoff)
        sleep_or_stop(backoff, stop)
      else:
        fast_exits = 0
    except Exception:
      # Nothing in the loop may kill the process: with
      # restart_if_crash the manager would respawn it at full speed.
      # Treat any surprise as a fast exit and back off instead.
      cloudlog.exception("musegadgetwakewordd: supervisor error; backing off")
      fast_exits += 1
      sleep_or_stop(min(MAX_BACKOFF_S, POLL_S * 2 ** fast_exits), stop)

  sys.exit(0)


if __name__ == "__main__":
  main()
