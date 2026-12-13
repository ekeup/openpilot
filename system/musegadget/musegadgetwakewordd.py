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

Bluetooth audio mode (MuseGadgetBtAudioEnabled) implements Erik's
audio architecture: the comma's mic and speaker belong exclusively
to comma processes, and the gadget may use ONLY Bluetooth audio
devices -- required, not preferred. In this mode the child is
launched through wakeword_bt_shim.py and the root guard launcher
(snd_guard_launch.py), which bind-mounts an empty directory over
/dev/snd in a private mount namespace and sets no-new-privs before
dropping back to comma, so the client cannot reach the comma's
sound hardware at all; its ALSA config (generated per launch by
btaudio.py) names only the Bluetooth hands-free device. PDEATHSIG
does not survive the setuid sudo in that chain, so two substitutes
watch the supervisor instead: the shim (PDEATHSIG set to SIGTERM,
which it forwards) and a lifeline thread in the client itself.
Launches are gated on a Bluetooth hands-free device being
connected with its codec selected; with no device the gadget
simply has no audio and the supervisor waits. A running child is
re-gated the same way, its file descriptors are scanned for sound
hardware (major 116) as a tripwire, and toggling the param in
either direction restarts the child under the new mode.

Mic-trigger mode (Bluetooth mode's listening shape since
sp-honda-muse-mic-trigger): detection does NOT happen in the
voice client. Wake over the hands-free channel is dead (the
offline narrowband test: bandpass alone, zero fires at every
sensitivity), so a separate capture-only detector process
(wakeword_detect.py) listens on the comma's own wideband
microphone, launched through wakeword_det_shim.py and the root
det_guard_launch.py, whose mount namespace exposes ONLY the
capture node -- "capture-only" by construction, PortAudio's
bidirectional enumeration probes included. The detector exits
with a distinct code on a confirmed wake; the supervisor then
launches the guarded call client WITHOUT --wake-word (the
trampoline's MUSEGADGET_CALL_ONLY flag) and relaunches the
detector, after a cooldown, when the call ends. In Bluetooth
mode the two roles are the only launches, and every supervisor
state -- gate problem, flap latch, sound fault latch, device
unready, rate-limit latch -- leaves the feature DISARMED: there
is no fallback to the unguarded parent client while the mode
param is on. micd is gated off while the wake feature is on
(system/manager/process_config.py: the detector holds the
capture device micd would otherwise lose its open to), and
soundd pins alert volume to full while soundPressure is absent.

This module is imported by the manager at every start, so imports
stay minimal with no side effects; all work happens in main().
"""

from __future__ import annotations
import ctypes
import json
import os
import re
import signal
import stat
import subprocess
import sys
import threading
import time

from openpilot.common.params import Params
from openpilot.common.swaglog import cloudlog
from openpilot.system.musegadget.musegadgetd import MUSEGADGET_ROOT, gadget_env, startup_problem

try:
  from openpilot.system.musegadget import btaudio
except Exception:  # noqa: BLE001 -- a broken btaudio must not take
  # the supervisor (or the manager that imports it) down with it:
  # Bluetooth mode reports a gate problem instead, and the
  # non-Bluetooth path behaves exactly like the parent branch.
  btaudio = None

WW_VENV = os.path.join(MUSEGADGET_ROOT, "venv-wakeword")
WW_CLI = os.path.join(WW_VENV, "bin", "musegadget")
WW_PYTHON = os.path.join(WW_VENV, "bin", "python")
WW_LIBRARY = os.path.join(WW_VENV, "lib", "musegadget", "libmuse_wakeword.so")
PAIRING_FILE = os.path.join(MUSEGADGET_ROOT, "state", "pairing.json")
WW_DIR = os.path.join(MUSEGADGET_ROOT, "wakeword")
PIDFILE = os.path.join(WW_DIR, "child.pid")
BT_CLIENT_PIDFILE = os.path.join(WW_DIR, "bt-client.pid")
DET_PIDFILE = os.path.join(WW_DIR, "det-client.pid")
DET_READY_FILE = os.path.join(WW_DIR, "det-ready")
CHILD_LOG = os.path.join(WW_DIR, "voice-call.log")
DET_LOG = os.path.join(WW_DIR, "detector.log")
_HERE = os.path.dirname(os.path.abspath(__file__))
TRAMPOLINE = os.path.join(_HERE, "wakeword_voice_call.py")
BT_SHIM = os.path.join(_HERE, "wakeword_bt_shim.py")
DET_SHIM = os.path.join(_HERE, "wakeword_det_shim.py")

# The detector's distinct exit codes (wakeword_detect.py).
DETECT_WAKE_RC = 42
DETECT_UNCONFIRMED_RC = 43
# Seconds between a call ending and the detector re-arming:
# Muse's last words leave the car speakers and enter the comma
# mic, and an immediate re-arm risks a self-wake loop.
REARM_COOLDOWN_S = 5.0
# False-wake rate limiter, two budgets in one sliding window.
# Unconfirmed detections (the detector fired, the confirmation
# window found no speech after it) cost no call, but a detector
# producing them steadily is hearing phrase-shaped noise and
# cycling the SCO link for nothing. Confirmed wakes are the
# expensive ones -- each opens a real call -- but a real call is
# also legitimate use, so only SUSPECT calls count: a call that
# ends within WAKE_SUSPECT_CALL_S was almost certainly not a
# conversation (the SDK ends a speechless call on its own inside
# that scale; a talking TV that keeps "answering" is the loop
# this budget exists to break). Either budget tripping disarms
# the feature for the flap-latch period or until the mode param
# toggles. Erik's false-wake budget decision sets the finals.
WAKE_RATE_MAX_UNCONFIRMED = 4
WAKE_RATE_MAX_SUSPECT_CALLS = 4
WAKE_SUSPECT_CALL_S = 25.0
WAKE_RATE_WINDOW_S = 600.0
# A single call may run at most this long in Bluetooth mode: a
# wake-admitted call has no human who deliberately started it,
# so nothing may hold the car's hands-free link open forever.
WAKE_CALL_MAX_S = 1800.0

POLL_S = 30
FAST_EXIT_S = 120
MAX_BACKOFF_S = 300
SENSITIVITIES = ("low", "default", "high")
VM_ID_RE = re.compile(r"^[\w.-]+$")

# Bluetooth-mode supervision intervals and latches.
BT_DEVICE_POLL_S = 5
REGATE_S = 5.0
REGATE_FAILS = 3
PARAM_CHECK_S = 2.0
CLIENT_PID_TIMEOUT_S = 10.0
FLAP_EXIT_S = 20.0
DEVICE_LOST_FLAP_S = 60.0
FLAP_MAX = 4
FLAP_LATCH_S = 1800
SCAN_S = 2.0
SND_MAJOR = 116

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


def _set_pdeathsig_term() -> None:
  # Bluetooth mode: the Popen child is the shim, a plain comma
  # process that execs no setuid binary itself, so PDEATHSIG
  # survives -- but set it to SIGTERM, which the shim forwards to
  # the guarded client before exiting, instead of SIGKILL, which
  # would leave the client (one sudo deeper, its own PDEATHSIG
  # cleared by the setuid exec) running unsupervised. The client's
  # own lifeline thread is the second layer.
  ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGTERM)
  if os.getppid() == 1:
    os.kill(os.getpid(), signal.SIGTERM)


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
    return int(fields[19])  # starttime is field 22; fields[0] is field 3
  except (IndexError, ValueError):
    return None


BT_PARAM_FILE = "/data/params/d/MuseGadgetBtAudioEnabled"


def _read_bt_param() -> bool | None:
  """MuseGadgetBtAudioEnabled, or None when it cannot be read.
  Falls back to the param file itself: a params library build
  that predates the key raises on get_bool, and that must not
  wedge the supervisor (or read as "off") when the file is
  sitting right there."""
  try:
    return Params().get_bool("MuseGadgetBtAudioEnabled")
  except Exception:  # noqa: BLE001
    pass
  try:
    with open(BT_PARAM_FILE, "rb") as f:
      return f.read().strip() == b"1"
  except OSError:
    return None


def bt_mode_enabled(fallback: bool = False) -> bool:
  """MuseGadgetBtAudioEnabled, read tolerantly: a read failure
  must not kill a healthy child or the supervisor loop. Callers
  pass the mode they already believe in as the fallback -- in
  the monitor loop that is the launched mode, so a transient
  bad read can never flip a running Bluetooth child back to
  the comma's hardware."""
  val = _read_bt_param()
  return fallback if val is None else val


def read_bt_mode() -> bool | None:
  """Strict read for launch decisions in main(): None when the
  read itself failed. A failed read must produce a wait, never a
  non-Bluetooth launch -- "unreadable" is not "off", and off
  means the comma's hardware."""
  return _read_bt_param()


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


def _cmdline(pid: int) -> str:
  try:
    with open(f"/proc/{pid}/cmdline", "rb") as f:
      return f.read().decode("utf-8", "replace")
  except OSError:
    return ""


def _ancestors(pid: int, limit: int = 8) -> list:
  """The pid's ancestor chain (parent first), best effort."""
  chain = []
  current = pid
  for _ in range(limit):
    try:
      with open(f"/proc/{current}/stat", "rb") as f:
        data = f.read()
      rparen = data.rfind(b")")
      ppid = int(data[rparen + 2:].split()[1])
    except (OSError, IndexError, ValueError):
      break
    if ppid <= 0:
      break
    chain.append(ppid)
    current = ppid
  return chain


def reap_stale_child() -> None:
  """Kill a voice client left behind by a previous supervisor
  (its pid is in the pidfile) before it can hold the microphone
  against the new child. The pid is verified against /proc first:
  a recycled pid is not ours to kill."""
  try:
    with open(PIDFILE) as f:
      pid = int(f.read().strip())
  except (OSError, ValueError):
    pid = None
  if pid is not None and ("wakeword_voice_call" in _cmdline(pid) or "wakeword_bt_shim" in _cmdline(pid)
                          or "wakeword_det_shim" in _cmdline(pid)):
    _signal_group(pid, signal.SIGKILL)
    cloudlog.warning("musegadgetwakewordd: killed stale voice client (pid %d) from a previous run", pid)
  try:
    os.unlink(PIDFILE)
  except OSError:
    pass
  # Bluetooth mode: the guarded client's pid lives in its own
  # pidfile (written by the root launcher). It is not a process
  # group leader (the shim was), so kill it by pid.
  try:
    with open(BT_CLIENT_PIDFILE) as f:
      pid = int(f.read().strip())
  except (OSError, ValueError):
    pid = None
  if pid is not None and "wakeword_voice_call" in _cmdline(pid):
    try:
      os.kill(pid, signal.SIGKILL)
      cloudlog.warning("musegadgetwakewordd: killed stale bluetooth-mode voice client (pid %d)", pid)
    except (ProcessLookupError, PermissionError):
      pass
  try:
    os.unlink(BT_CLIENT_PIDFILE)
  except OSError:
    pass
  # Mic-trigger mode: the detector's pid, same treatment (its
  # pidfile is written by the root det guard launcher).
  try:
    with open(DET_PIDFILE) as f:
      pid = int(f.read().strip())
  except (OSError, ValueError):
    pid = None
  if pid is not None and "wakeword_detect" in _cmdline(pid):
    try:
      os.kill(pid, signal.SIGKILL)
      cloudlog.warning("musegadgetwakewordd: killed stale wake-word detector (pid %d)", pid)
    except (ProcessLookupError, PermissionError):
      pass
  try:
    os.unlink(DET_PIDFILE)
  except OSError:
    pass


def _signal_group(pid: int, sig: signal.Signals) -> None:
  try:
    os.killpg(pid, sig)
  except (ProcessLookupError, PermissionError):
    pass


def _read_guarded_pid(pidfile: str, marker: str, shim_pid: int) -> tuple:
  """(pid, starttime) of a guarded process from its launcher's
  pidfile, verified: its cmdline carries the marker and its
  ancestor chain reaches the shim the supervisor launched. The
  starttime is captured so later kills can re-verify identity --
  a recycled pid must never be signalled."""
  try:
    with open(pidfile) as f:
      pid = int(f.read().strip())
  except (OSError, ValueError):
    return None, None
  if pid <= 0 or marker not in _cmdline(pid):
    return None, None
  if shim_pid not in _ancestors(pid):
    return None, None
  starttime = _proc_starttime(pid)
  if starttime is None:
    return None, None
  return pid, starttime


def _read_bt_client_pid(shim_pid: int) -> tuple:
  return _read_guarded_pid(BT_CLIENT_PIDFILE, "wakeword_voice_call", shim_pid)


def _descendants(root_pid: int) -> set:
  """The root's descendant pid set (root included), from one pass
  over /proc ppids. (/proc/<pid>/task/<tid>/children needs
  CONFIG_PROC_CHILDREN, which this kernel may not have; ppid is
  always there.)"""
  ppid_of = {}
  try:
    pids = [int(name) for name in os.listdir("/proc") if name.isdigit()]
  except OSError:
    return {root_pid}
  for pid in pids:
    try:
      with open(f"/proc/{pid}/stat", "rb") as f:
        data = f.read()
      ppid_of[pid] = int(data[data.rfind(b")") + 2:].split()[1])
    except (OSError, IndexError, ValueError):
      continue
  tree = {root_pid}
  frontier = [root_pid]
  while frontier:
    current = frontier.pop()
    for pid, ppid in ppid_of.items():
      if ppid == current and pid not in tree:
        tree.add(pid)
        frontier.append(pid)
  return tree


def _scan_tree_for_snd(root_pid: int) -> tuple:
  """Tripwire: (hit, fault). Stats every fd of the client's
  descendant tree; a character device with the ALSA major (116)
  is a hit. The guard makes hits impossible by construction --
  this catches a construction failure loudly instead of silently
  sharing the codec. A vanished process or a just-closed fd is
  skipped; an unreadable fd directory or fd is a fault, never a
  pass: a scan that cannot see must not report clean. (The caller
  requires several consecutive faults before latching, so a
  transient procfs race at exec time cannot latch the mode off.)"""
  for pid in _descendants(root_pid):
    try:
      fds = os.listdir(f"/proc/{pid}/fd")
    except FileNotFoundError:
      continue
    except PermissionError:
      return False, f"fd directory of pid {pid} is not readable"
    except OSError:
      continue
    for fd in fds:
      try:
        st = os.stat(f"/proc/{pid}/fd/{fd}")
      except FileNotFoundError:
        continue  # closed mid-scan
      except PermissionError:
        return False, f"fd {fd} of pid {pid} is not stat-able"
      except OSError:
        continue
      if stat.S_ISCHR(st.st_mode) and os.major(st.st_rdev) == SND_MAJOR:
        return True, None
  return False, None


def _scan_tree_for_snd_classified(root_pid: int) -> tuple:
  """Detector tripwire: (hit, fault), with fds classified by
  their /dev/snd name. pcmC0D0c (capture) and controlC0 are the
  detector's by design -- its namespace holds nothing else. ANY
  other sound fd is a hit: a playback node by name, or a
  major-116 character device whose name could not be read (an
  ALSA fd that is not one of the two expected nodes means the
  namespace failed, whatever it is). An unreadable fd directory
  is a fault, never a pass -- the same rule as the client scan;
  the caller requires several consecutive faults before
  latching. Known blind spots, accepted: a process holding the
  device only via mmap (no fd) and a double-forked process
  reparented outside the scanned tree are invisible here. The
  mount namespace is the real control; this scan is a backstop,
  not the boundary."""
  for pid in _descendants(root_pid):
    try:
      fds = os.listdir(f"/proc/{pid}/fd")
    except FileNotFoundError:
      continue
    except PermissionError:
      return False, f"fd directory of pid {pid} is not readable"
    except OSError:
      continue
    for fd in fds:
      path = f"/proc/{pid}/fd/{fd}"
      try:
        target = os.readlink(path)
      except FileNotFoundError:
        continue  # closed mid-scan
      except PermissionError:
        return False, f"fd {fd} of pid {pid} is not readable"
      except OSError:
        continue
      if target.startswith("/dev/snd/"):
        if target.rsplit("/", 1)[-1] in ("controlC0", "pcmC0D0c"):
          continue
        return True, None
      try:
        st = os.stat(path)
      except OSError:
        continue
      if stat.S_ISCHR(st.st_mode) and os.major(st.st_rdev) == SND_MAJOR:
        return True, None
  return False, None


def _scan_playback_holders() -> list:
  """Canary (Claude's scoping suggestion): the pids holding a
  playback PCM (/dev/snd/pcmC*D*p) open, excluding soundd, which
  owns it by design. Advisory only -- the result is published
  into the status file and logged on change; nothing is killed
  on its word. It watches the whole class of failure (anything
  at all on the comma's speaker that is not soundd) rather than
  any one mechanism. Unreadable processes are skipped: a canary
  that cannot see must stay silent, not guess."""
  holders = []
  try:
    pids = [int(name) for name in os.listdir("/proc") if name.isdigit()]
  except OSError:
    return holders
  for pid in pids:
    if "soundd" in _cmdline(pid):
      continue
    try:
      fds = os.listdir(f"/proc/{pid}/fd")
    except OSError:
      continue
    for fd in fds:
      try:
        target = os.readlink(f"/proc/{pid}/fd/{fd}")
      except OSError:
        continue
      name = target.rsplit("/", 1)[-1]
      if target.startswith("/dev/snd/pcmC") and name.endswith("p"):
        holders.append(pid)
        break
  return sorted(holders)


def _regate_loop(child, regate: dict) -> None:
  """The Bluetooth device re-gate, on its own thread (shared by
  the voice client and the detector): it shells out to
  bluealsa-aplay (up to seconds), and running it in the monitor
  loop would stall both the fd scan and stop handling past the
  manager's stop budget. It posts a consecutive-failure count.
  Sleep before the first probe: the gate just passed, and a
  transient miss during SCO setup must not count toward device
  loss. An exception counts as a failure -- a thread that dies
  silently would disable device-loss detection."""
  end = time.monotonic() + REGATE_S
  while not regate["done"] and time.monotonic() < end:
    time.sleep(0.25)
  while not regate["done"] and child.poll() is None:
    try:
      ready, _, why = btaudio.resolve_ready_device()
    except Exception as e:  # noqa: BLE001
      ready, why = False, f"regate error: {e}"
    if ready:
      regate["fails"] = 0
    else:
      regate["fails"] += 1
      regate["why"] = why
    end = time.monotonic() + REGATE_S
    while not regate["done"] and time.monotonic() < end:
      time.sleep(0.25)


class BtGate:
  """Bluetooth-mode launch gates with their own retry state:
  root artifacts and freshness, the system apply (owned and
  retried from here -- it is the only apply path, so a reboot
  or a param enabled later is picked up), and the device gate.
  Returns (problem, address, wait_seconds)."""

  def __init__(self) -> None:
    self.apply_next = 0.0
    self.apply_backoff = 30.0

  def check(self, stop: dict) -> tuple:
    if btaudio is None:
      return "bluetooth audio module failed to import; bluetooth audio unavailable", None, POLL_S
    problem = btaudio.root_artifacts_problem(_HERE)
    if problem is not None:
      return problem, None, POLL_S
    ok, reason = btaudio.bluealsa_profiles_applied()
    if not ok:
      now = time.monotonic()
      if now >= self.apply_next:
        self._apply(stop)
        ok, reason = btaudio.bluealsa_profiles_applied()
        if ok:
          self.apply_backoff = 30.0
      if not ok:
        return f"bluetooth audio not applied ({reason}); run system/musegadget/setup_musegadget_btaudio.sh if this persists", None, BT_DEVICE_POLL_S
    ready, addr, reason = btaudio.resolve_ready_device()
    if not ready:
      return f"waiting for a bluetooth audio device ({reason})", None, BT_DEVICE_POLL_S
    return None, addr, 0

  APPLY_LOG = os.path.join(WW_DIR, "bt-apply.log")

  def _apply(self, stop: dict) -> None:
    # The apply log lives in WW_DIR, which run_child creates --
    # but the gate runs BEFORE any child, so after a reboot on a
    # system where the directory was never created, the log open
    # would fail and the gate would retry forever without ever
    # applying. Create it here too.
    try:
      os.makedirs(WW_DIR, exist_ok=True)
    except OSError:
      pass
    # Polled rather than run(): a stop request during the apply
    # must be honored within the manager's budget, not after up
    # to minutes of service restarts. Output goes to a FILE, not
    # a pipe: an abandoned pipe would close under the root apply
    # and kill it mid-restart with a broken-pipe error, and an
    # undrained one could block it. On stop (or the cap) the
    # apply is left running -- it is root-owned, the supervisor
    # cannot kill it, and its own lock serializes the next
    # attempt while its stamp makes a completed run detectable.
    try:
      log_file = open(self.APPLY_LOG, "wb")
    except OSError as e:
      cloudlog.warning("musegadgetwakewordd: bluetooth audio apply log could not open: %s", e)
      self._schedule_retry()
      return
    with log_file:
      try:
        proc = subprocess.Popen(["sudo", "-n", btaudio.ROOT_APPLY],
                                stdout=log_file, stderr=subprocess.STDOUT)
      except OSError as e:
        cloudlog.warning("musegadgetwakewordd: bluetooth audio apply could not start: %s", e)
        self._schedule_retry()
        return
      deadline = time.monotonic() + 300
      while proc.poll() is None and not stop["requested"] and time.monotonic() < deadline:
        time.sleep(0.25)
    if proc.poll() is None:
      cloudlog.warning("musegadgetwakewordd: bluetooth audio apply still running; leaving it to finish under its lock (log at %s)",
                       self.APPLY_LOG)
    else:
      try:
        with open(self.APPLY_LOG) as f:
          lines = f.read().strip().splitlines()
      except OSError:
        lines = []
      for line in lines[-10:]:
        if line.strip():
          cloudlog.info("musegadgetwakewordd: %s", line.strip())
      if proc.returncode != 0:
        cloudlog.warning("musegadgetwakewordd: bluetooth audio apply failed rc=%s; log at %s", proc.returncode, self.APPLY_LOG)
    self._schedule_retry()

  def _schedule_retry(self) -> None:
    self.apply_next = time.monotonic() + self.apply_backoff
    self.apply_backoff = min(600.0, self.apply_backoff * 2)


def _stop_child(child, stop: dict) -> None:
  """The graceful stop walk, shared by the stop request and the
  Bluetooth-mode re-gates: SIGINT (the client's hangup path),
  SIGTERM, SIGKILL, all to the child's process group."""
  for sig, grace in ((signal.SIGINT, 2), (signal.SIGTERM, 1)):
    if child.poll() is not None:
      return
    _signal_group(child.pid, sig)
    try:
      child.wait(timeout=grace)
    except subprocess.TimeoutExpired:
      pass
  if child.poll() is None:
    _signal_group(child.pid, signal.SIGKILL)
    child.wait()


def run_child(env: dict, stop: dict, bt_addr: str | None = None, status_cb=None, call_only: bool = False,
              max_run_s: float | None = None) -> tuple:
  """Run one voice client and supervise it. Returns (returncode,
  reason): reason is "exit" for a natural exit, or the Bluetooth
  supervision outcome -- "device-lost", "mode-flip", "snd-fault",
  "launch-failure". On a stop request, walk the group down
  (SIGINT, SIGTERM, SIGKILL) inside the manager's stop budget.

  With bt_addr set (Bluetooth mode), the launch goes through the
  shim and the root guard launcher, the environment gains the
  per-launch generated ALSA config, and the monitor loop adds the
  fd tripwire, the device re-gate, and the mode re-check (the
  mode re-check runs in both modes: toggling
  MuseGadgetBtAudioEnabled restarts the child under the new
  mode rather than leaving the old mode's audio path running).

  call_only (Bluetooth mode's call role): the trampoline admits
  a call immediately instead of listening for the wake word --
  the separate detector process already heard it. Only ever set
  by the Bluetooth session in main(); a non-Bluetooth launch is
  byte-for-byte the parent's."""
  os.makedirs(WW_DIR, exist_ok=True)
  launched_bt = bt_addr is not None
  child_env = dict(env)
  if not call_only:
    # Never let an inherited value turn a listening launch into
    # a call-only admission, in either mode.
    child_env.pop("MUSEGADGET_CALL_ONLY", None)
  if launched_bt:
    launch_id = f"{int(time.time())}-{os.getpid()}"
    try:
      config_path = btaudio.write_alsa_config(bt_addr, launch_id)
    except (OSError, ValueError) as e:
      cloudlog.error("musegadgetwakewordd: could not generate the bluetooth ALSA config: %s", e)
      return None, "launch-failure"
    child_env["ALSA_CONFIG_PATH"] = config_path
    child_env["MUSEGADGET_BT_AUDIO"] = "1"
    if call_only:
      child_env["MUSEGADGET_CALL_ONLY"] = "1"
    try:
      os.unlink(BT_CLIENT_PIDFILE)
    except OSError:
      pass

  with open(CHILD_LOG, "wb") as log:
    if launched_bt:
      child = subprocess.Popen([WW_PYTHON, BT_SHIM], env=child_env, stdin=subprocess.PIPE,
                               stdout=log, stderr=subprocess.STDOUT,
                               start_new_session=True, preexec_fn=_set_pdeathsig_term)
      try:
        child.stdin.write(json.dumps(child_env).encode())
        child.stdin.close()
      except (BrokenPipeError, OSError):
        pass
    else:
      child = subprocess.Popen([WW_PYTHON, TRAMPOLINE], env=child_env, stdout=log, stderr=subprocess.STDOUT,
                               start_new_session=True, preexec_fn=_set_pdeathsig)
    try:
      with open(PIDFILE, "w") as f:
        f.write(str(child.pid))
    except OSError:
      pass

    reason = "exit"
    client_pid = None
    client_starttime = None
    launched_at = time.monotonic()
    last_scan = launched_at
    next_param_check = launched_at + PARAM_CHECK_S
    mode_mismatch = 0
    scan_faults = 0
    # The device re-gate runs on its own thread: it shells out to
    # bluealsa-aplay (up to seconds), and running it in this loop
    # would stall both the fd scan and stop handling past the
    # manager's stop budget. It posts a consecutive-failure count.
    regate = {"fails": 0, "why": "", "done": False}

    regate_thread = None
    if launched_bt:
      regate_thread = threading.Thread(target=_regate_loop, args=(child, regate), daemon=True, name="bt-regate")
      regate_thread.start()
    try:
      while child.poll() is None:
        if status_cb is not None:
          # Heartbeat for the menu's status lines: without it the
          # status file goes stale 30 s into a healthy listening
          # session and the panel reads "unknown" for hours. The
          # publisher throttles (change or 10 s), so calling it
          # every tick is cheap.
          status_cb()
        if stop["requested"]:
          _stop_child(child, stop)
          break
        now = time.monotonic()
        if now >= next_param_check:
          next_param_check = now + PARAM_CHECK_S
          # The user's car-link off switch ends a running
          # session on its own, link up or not: the flag is a
          # file (an exact read, not a param), so one read is
          # authoritative -- unlike the mode check below, which
          # needs two.
          if launched_bt and btaudio is not None and btaudio.user_off():
            cloudlog.info("musegadgetwakewordd: the user turned the car link off; stopping the voice client")
            _stop_child(child, stop)
            reason = "user-off"
            break
          # Tolerant read (the launched mode is the fallback) and
          # two consecutive disagreeing reads: a transient bad
          # read must never flip a Bluetooth child back to the
          # comma's hardware mid-listen.
          if bt_mode_enabled(launched_bt) != launched_bt:
            mode_mismatch += 1
            if mode_mismatch >= 2:
              cloudlog.warning("musegadgetwakewordd: bluetooth audio mode changed; restarting the voice client")
              _stop_child(child, stop)
              reason = "mode-flip"
              break
          else:
            mode_mismatch = 0
        if launched_bt:
          if client_pid is None and now - launched_at > 0.5:
            client_pid, client_starttime = _read_bt_client_pid(child.pid)
            if client_pid is None and now - launched_at > CLIENT_PID_TIMEOUT_S:
              cloudlog.error("musegadgetwakewordd: guarded client did not report its pid; treating as a launch failure")
              # Graceful walk, NOT a bare group SIGKILL: if sudo
              # put the client in its own session the group signal
              # cannot reach it, but the SIGTERM step reaches the
              # shim, whose handler kills the client through the
              # pidfile (cmdline-verified, ancestry-independent).
              # The trampoline's ancestor check is the backstop
              # for a client exec'd after this walk gives up.
              _stop_child(child, stop)
              reason = "launch-failure"
              break
          if client_pid is not None and now - last_scan >= SCAN_S:
            last_scan = now
            hit, fault = _scan_tree_for_snd(client_pid)
            if hit:
              cloudlog.error("musegadgetwakewordd: BLUETOOTH AUDIO FAULT: the guarded client holds a sound device; killing the voice client")
              _kill_client_tree(child, client_pid, client_starttime)
              reason = "snd-fault"
              break
            if fault:
              scan_faults += 1
              if scan_faults >= 3:
                cloudlog.error("musegadgetwakewordd: BLUETOOTH AUDIO FAULT: fd scan failed repeatedly (%s); killing the voice client", fault)
                _kill_client_tree(child, client_pid, client_starttime)
                reason = "snd-fault"
                break
            else:
              scan_faults = 0
          if regate["fails"] >= REGATE_FAILS:
            cloudlog.warning("musegadgetwakewordd: bluetooth audio device lost (%s); stopping the voice client", regate["why"])
            _stop_child(child, stop)
            reason = "device-lost"
            break
          if max_run_s is not None and now - launched_at > max_run_s:
            cloudlog.warning("musegadgetwakewordd: call reached the %ds cap; ending it", max_run_s)
            _stop_child(child, stop)
            reason = "call-cap"
            break
        time.sleep(0.25)
    finally:
      regate["done"] = True
      # Sweep any stray member of the child's group (a helper the
      # client spawned), then drop the pidfiles. In Bluetooth mode
      # also kill the client by pid directly: if sudo put it in
      # its own session (use_pty), the group sweep cannot reach
      # it. The pid's starttime is re-verified first -- it may
      # have been recycled since the client died.
      _signal_group(child.pid, signal.SIGKILL)
      if launched_bt and client_pid is not None and _proc_starttime(client_pid) == client_starttime:
        try:
          os.kill(client_pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
          pass
      try:
        os.unlink(PIDFILE)
      except OSError:
        pass
      if launched_bt:
        try:
          os.unlink(BT_CLIENT_PIDFILE)
        except OSError:
          pass
  return child.returncode, reason


def run_detector(env: dict, stop: dict, status_cb=None) -> tuple:
  """Run one capture-only wake-word detector and supervise it.
  Returns (returncode, reason): "wake" / "unconfirmed" for the
  detector's distinct exit codes, or the shared Bluetooth
  supervision outcomes -- "device-lost", "mode-flip", "snd-fault",
  "launch-failure", "exit".

  Bluetooth mode only, and guarded in EVERY state: the launch
  goes through wakeword_det_shim.py and the root det guard
  launcher, which is the only path that exists in this function
  -- there is no direct launch to fall back to, whatever the
  supervisor's state. The detector's environment deliberately
  has NO ALSA_CONFIG_PATH: that per-launch allowlist config
  belongs to the call client (its default must resolve to
  bluealsa); the detector opens the comma microphone through the
  system config, inside a namespace where only the capture node
  exists. Supervision mirrors the call client's: pidfile-verified
  identity, an fd tripwire (classified by node name -- capture
  and control are the detector's, anything else is a fault), the
  device re-gate on its own thread, and the mode re-check."""
  os.makedirs(WW_DIR, exist_ok=True)
  # Allowlist environment: the detector needs none of the call
  # client's SDK session state (no VM id, no token paths, and
  # deliberately NO ALSA_CONFIG_PATH -- that per-launch allowlist
  # config belongs to the call client, whose default must
  # resolve to bluealsa; the detector opens the comma microphone
  # through the system config, inside a namespace where only the
  # capture node exists).
  det_env = {key: env[key] for key in
             ("PATH", "HOME", "LANG", "MUSE_WAKEWORD_LIBRARY", "MUSEGADGET_WAKE_SENSITIVITY",
              "MUSEGADGET_SUPERVISOR_PID", "MUSEGADGET_SUPERVISOR_STARTTIME")
             if key in env}
  det_env["MUSEGADGET_BT_AUDIO"] = "1"
  det_env["MUSEGADGET_DET_READY_FILE"] = DET_READY_FILE
  for stale in (DET_PIDFILE, DET_READY_FILE):
    try:
      os.unlink(stale)
    except OSError:
      pass

  with open(DET_LOG, "wb") as log:
    child = subprocess.Popen([WW_PYTHON, DET_SHIM], env=det_env, stdin=subprocess.PIPE,
                             stdout=log, stderr=subprocess.STDOUT,
                             start_new_session=True, preexec_fn=_set_pdeathsig_term)
    try:
      child.stdin.write(json.dumps(det_env).encode())
      child.stdin.close()
    except (BrokenPipeError, OSError):
      pass
    try:
      with open(PIDFILE, "w") as f:
        f.write(str(child.pid))
    except OSError:
      pass

    reason = "exit"
    det_pid = None
    det_starttime = None
    det_stuck = False
    launched_at = time.monotonic()
    last_scan = launched_at
    next_param_check = launched_at + PARAM_CHECK_S
    mode_mismatch = 0
    scan_faults = 0
    regate = {"fails": 0, "why": "", "done": False}
    regate_thread = threading.Thread(target=_regate_loop, args=(child, regate), daemon=True, name="bt-regate-det")
    regate_thread.start()
    try:
      while child.poll() is None:
        # "armed" is published only once the detector has both
        # reported its pid AND written its ready marker (capture
        # actually open); before that the callback reports the
        # launch window as "starting", not a claim that audio
        # flows.
        if status_cb is not None and det_pid is not None:
          status_cb(os.path.exists(DET_READY_FILE))
        if stop["requested"]:
          _stop_child(child, stop)
          break
        now = time.monotonic()
        if now >= next_param_check:
          next_param_check = now + PARAM_CHECK_S
          # The user's car-link off switch ends the detector
          # too, link up or not (same rule as the call client).
          if btaudio is not None and btaudio.user_off():
            cloudlog.info("musegadgetwakewordd: the user turned the car link off; stopping the detector")
            _stop_child(child, stop)
            reason = "user-off"
            break
          # Tolerant read with the launched mode (Bluetooth) as
          # the fallback, two consecutive disagreeing reads --
          # the same rule as the call client: a transient bad
          # read must never flip a running detector's mode.
          if not bt_mode_enabled(True):
            mode_mismatch += 1
            if mode_mismatch >= 2:
              cloudlog.warning("musegadgetwakewordd: bluetooth audio mode changed; stopping the detector")
              _stop_child(child, stop)
              reason = "mode-flip"
              break
          else:
            mode_mismatch = 0
        if det_pid is None and now - launched_at > 0.5:
          det_pid, det_starttime = _read_guarded_pid(DET_PIDFILE, "wakeword_detect", child.pid)
          if det_pid is None and now - launched_at > CLIENT_PID_TIMEOUT_S:
            cloudlog.error("musegadgetwakewordd: guarded detector did not report its pid; treating as a launch failure")
            # Graceful walk, NOT a bare group SIGKILL -- the same
            # reasoning as the call client's launch failure: the
            # SIGTERM step reaches the shim, whose handler kills
            # the detector through the pidfile, and the
            # detector's own lifeline is the backstop.
            _stop_child(child, stop)
            reason = "launch-failure"
            break
        if det_pid is not None and now - last_scan >= SCAN_S:
          last_scan = now
          hit, fault = _scan_tree_for_snd_classified(det_pid)
          if hit:
            cloudlog.error("musegadgetwakewordd: DETECTOR AUDIO FAULT: the detector holds a sound device "
                           "beyond its capture grant; killing the detector")
            _kill_client_tree(child, det_pid, det_starttime)
            reason = "snd-fault"
            break
          if fault:
            scan_faults += 1
            if scan_faults >= 3:
              cloudlog.error("musegadgetwakewordd: DETECTOR AUDIO FAULT: fd scan failed repeatedly (%s); killing the detector", fault)
              _kill_client_tree(child, det_pid, det_starttime)
              reason = "snd-fault"
              break
          else:
            scan_faults = 0
        if regate["fails"] >= REGATE_FAILS:
          cloudlog.warning("musegadgetwakewordd: bluetooth audio device lost (%s); stopping the detector", regate["why"])
          _stop_child(child, stop)
          reason = "device-lost"
          break
        time.sleep(0.25)
    finally:
      regate["done"] = True
      _signal_group(child.pid, signal.SIGKILL)
      if det_pid is not None and _proc_starttime(det_pid) == det_starttime:
        try:
          os.kill(det_pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
          pass
      if det_pid is not None:
        # The handoff guarantee: do not return while the
        # detector still exists. The call client never opens the
        # capture device (its namespace has no /dev/snd at all);
        # what this protects is the NEXT detector launch (an
        # EBUSY on the mic) and the one-role-at-a-time rule.
        # Bounded: a detector that survives its SIGKILL is
        # reported as stuck, and a stuck detector means no call
        # is placed on its wake.
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and _proc_starttime(det_pid) == det_starttime:
          time.sleep(0.05)
        if _proc_starttime(det_pid) == det_starttime:
          det_stuck = True
          cloudlog.error("musegadgetwakewordd: the detector survived its SIGKILL; treating the role as stuck")
      try:
        os.unlink(PIDFILE)
      except OSError:
        pass
      try:
        os.unlink(DET_PIDFILE)
      except OSError:
        pass
  rc = child.returncode
  # Salvage the detector's calibration lines into the supervisor
  # log before the next launch truncates DET_LOG: the per-
  # detection floor/threshold/ratio figures are how the
  # confirmation constants get tuned from real drives.
  try:
    with open(DET_LOG, "rb") as f:
      f.seek(0, os.SEEK_END)
      f.seek(max(0, f.tell() - 16384))
      for line in f.read().decode(errors="replace").splitlines():
        if "confirmation:" in line:
          cloudlog.info("musegadgetwakewordd: %s", line.strip())
  except OSError:
    pass
  if det_stuck:
    reason = "detector-stuck"
  elif reason == "exit" and rc == DETECT_WAKE_RC:
    reason = "wake"
  elif reason == "exit" and rc == DETECT_UNCONFIRMED_RC:
    reason = "unconfirmed"
  return rc, reason


def _kill_client_tree(child, client_pid: int, client_starttime: int | None) -> None:
  _signal_group(child.pid, signal.SIGKILL)
  if client_starttime is not None and _proc_starttime(client_pid) == client_starttime:
    try:
      os.kill(client_pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
      pass
  try:
    child.wait(timeout=3)
  except subprocess.TimeoutExpired:
    pass


def _wait_for_param_toggle(stop: dict, was_bt: bool) -> None:
  """Latch wait after a Bluetooth fault or an SCO-flap latch:
  nothing relaunches until the mode param toggles (or the
  supervisor restarts). The fallback is the latched mode itself:
  a transient read failure must not look like a toggle and
  re-arm the latch."""
  while not stop["requested"]:
    if bt_mode_enabled(was_bt) != was_bt:
      return
    sleep_or_stop(BT_DEVICE_POLL_S, stop)


def _flap_latch_wait(stop: dict, bt: bool) -> None:
  """The SCO-flap latch: wait FLAP_LATCH_S, waking early if the
  mode param toggles."""
  deadline = time.monotonic() + FLAP_LATCH_S
  while not stop["requested"] and time.monotonic() < deadline:
    if bt_mode_enabled(bt) != bt:
      break
    sleep_or_stop(BT_DEVICE_POLL_S, stop)


STATUS_JSON = os.path.join(WW_DIR, "status.json")


def _status_summary(state: dict) -> str:
  """One-line Muse status for the MuseGadgetStatus param --
  the sunnylink.ai Muse section's read-only status row reads
  params, not files, so the status the menu shows from
  status.json is mirrored there. Same honesty rules as the
  status file: only what the supervisor currently knows, and
  the param is cleared at manager start, so a stopped
  supervisor leaves no claim behind after a reboot. Unlike
  status.json (which never leaves the device), this string is
  synced to Erik's sunnylink account, so the Bluetooth device
  is identified by its last two octets only -- enough to tell
  "the car" from "some other device", without publishing the
  car's full MAC."""
  listener = state.get("listener_state") or ("armed" if state.get("listener_running") else "off")
  if not state.get("bt_mode"):
    bt = "bluetooth audio off"
  elif state.get("bt_device"):
    bt = f"bluetooth device …{str(state['bt_device'])[-5:]}"
  elif state.get("bt_problem"):
    bt = ("bluetooth waiting: " + str(state["bt_problem"]))[:96]
  else:
    bt = "bluetooth waiting"
  # Structural backstop for the masking above: the problem
  # strings are fixed literals today, but no full Bluetooth
  # address may ever ride this string to the cloud, whoever
  # composes the problem text tomorrow.
  return re.sub(r"([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", "…", f"listener {listener} · {bt}")


def _publish_status(state: dict, cache: dict) -> None:
  """Publish the Muse status the sunnylink menu displays
  (read-only status lines: listener armed, Bluetooth device).
  Written atomically, throttled to real changes or a 10 s
  heartbeat, and wrapped so a status failure can never disturb
  supervision. Carries no secrets: booleans, the pinned/ready
  Bluetooth address, and gate reason strings only."""
  now = time.monotonic()
  snapshot = dict(state)
  if snapshot == cache.get("snapshot") and now - cache.get("at", 0) < 10:
    return
  try:
    os.makedirs(WW_DIR, exist_ok=True)
    tmp = STATUS_JSON + ".tmp"
    with open(tmp, "w") as f:
      json.dump(snapshot, f)
    os.replace(tmp, STATUS_JSON)
    cache["snapshot"] = snapshot
    cache["at"] = now
  except OSError:
    pass
  # The param mirror rides the file publish's throttle and is
  # written only when the summary actually changed: this
  # function is called from heartbeat paths, and an unconditional
  # put would fsync /data on every call (including the calls
  # where the file write just failed and the throttle did not
  # advance). cache["summary"] is set only on a successful put,
  # so a failed write is retried on the next publish.
  summary = _status_summary(state)
  if summary != cache.get("summary"):
    try:
      Params().put("MuseGadgetStatus", summary)
      cache["summary"] = summary
    except Exception:  # noqa: BLE001
      pass


def _status_state(bt: bool | None, bt_addr: str | None, bt_problem: str | None, listener_running: bool,
                  listener_state: str | None = None) -> dict:
  def _param(name: str) -> bool:
    try:
      return Params().get_bool(name)
    except Exception:  # noqa: BLE001
      return False

  if listener_state is None:
    listener_state = "armed" if listener_running else "off"
  return {
    "gadget_enabled": _param("MuseGadgetEnabled"),
    "wake_enabled": _param("MuseGadgetWakeWordEnabled"),
    "bt_mode": bool(bt),
    "bt_device": bt_addr,
    "bt_problem": bt_problem,
    "listener_running": listener_running,
    # The detector's honest state for the menu: "armed" (the
    # detector is listening, or the parent-mode client is),
    # "waiting" (Bluetooth mode but no ready device / latched /
    # between roles -- the detector is NOT armed), "in-call",
    # or "off". Older readers ignore the key.
    "listener_state": listener_state,
  }


def main() -> None:
  env = gadget_env()
  env["MUSE_WAKEWORD_LIBRARY"] = WW_LIBRARY

  stop = {"requested": False}
  status_cache: dict = {}

  def _request_stop(signum, frame):
    stop["requested"] = True

  signal.signal(signal.SIGTERM, _request_stop)
  signal.signal(signal.SIGINT, _request_stop)

  reap_stale_child()

  bt_gate = BtGate()
  last_problem = None
  fast_exits = 0
  resolve_fails = 0
  flap_exits = 0
  wake_events: list = []  # unconfirmed detection times (rate limiter)
  suspect_calls: list = []  # wake-admitted calls that ended almost immediately

  canary = {"at": 0.0, "holders": []}
  link_cache = {"at": 0.0, "state": None, "pin": None}

  def _publish(bt_v, addr, problem, running, listener_state=None) -> None:
    """_publish_status with the playback canary folded in: in
    Bluetooth mode, every ~30 s, scan for holders of the comma's
    playback device other than soundd and publish them into the
    status file (logged on change). Advisory only -- it watches
    the whole failure class rather than any one mechanism, and
    kills nothing. Bluetooth mode only: in parent mode the
    client legitimately holds the playback device, and the
    parent's status file carries no canary key."""
    state = _status_state(bt_v, addr, problem, running, listener_state)
    if bt_v:
      now = time.monotonic()
      if now - canary["at"] >= 30:
        canary["at"] = now
        holders = _scan_playback_holders()
        if holders != canary["holders"]:
          if holders:
            cloudlog.warning("musegadgetwakewordd: canary: the comma's playback device is held by "
                             "unexpected pid(s) %s (soundd excluded)", holders)
          canary["holders"] = holders
      state["snd_playback_holders"] = canary["holders"]
    # The pinned car's real link state, published for the
    # settings panel's car-bluetooth toggle (its label must be
    # the link's actual state, not the gate's readiness):
    # refreshed on a 10 s throttle -- at most one
    # `bluetoothctl info` per publish -- in BOTH modes: the
    # toggle disconnects/reconnects the link itself whether or
    # not Bluetooth audio mode is on, so its label needs the
    # link state either way (Claude review, Dec 13, 2026). The
    # same refresh drives auto-trust in Bluetooth mode, so a
    # re-pair never needs the manual bluetoothctl step again.
    # The user-off flag is a bare file stat and is published
    # in both modes: it outlives mode toggles, and the
    # toggle's label reads it even with Bluetooth audio off.
    if btaudio is not None:
      state["bt_user_off"] = btaudio.user_off()
      now = time.monotonic()
      pin_state, pin_addr = btaudio.read_device_pin()
      if pin_state != "ok":
        pin_addr = None
      # The pin is re-read every publish (a file read, cheap)
      # so a pin change from the picker invalidates the cache
      # at once instead of serving the old device's state for
      # up to a throttle period.
      if now - link_cache["at"] >= 10 or link_cache["pin"] != pin_addr:
        link_cache["at"] = now
        link_cache["pin"] = pin_addr
        link = btaudio.pinned_link_state(timeout=3.0)
        if link is not None and bt_v:
          # timeout=3 like the info read: _publish also runs
          # from the child monitors' status callbacks, so a
          # refresh must stay bounded (worst case ~6 s, once
          # per throttle period, and only in the brief
          # paired-but-untrusted window does the trust half
          # run at all). The 60 s retry throttle in
          # ensure_pinned_trusted re-tries a slow attempt.
          trusted = btaudio.ensure_pinned_trusted(
            link, addr=pin_addr, timeout=3.0, log=lambda msg: cloudlog.info("musegadgetwakewordd: %s", msg))
          if trusted is not None:
            link = (link[0], link[1], trusted)
        link_cache["state"] = link
      link = link_cache["state"]
      state["bt_connected"] = link[0] if link is not None else None
      state["bt_trusted"] = link[2] if link is not None else None
    _publish_status(state, status_cache)

  def _bt_classify(rc, reason: str, ran: float, role: str) -> None:
    """Exit classification for one Bluetooth-mode role (detector
    or call client): the same classes the single client used --
    mode-flip restarts clean, device loss and quick exits feed
    the SCO-flap latch, a sound fault latches until the mode
    param toggles, launch-chain failures back off on their own
    class, and quick natural exits back off as fast exits. Every
    wait here leaves the feature DISARMED; nothing in this
    function launches anything."""
    nonlocal fast_exits, flap_exits
    if reason == "user-off":
      # The monitor stopped the role for the user's off tap.
      # Named explicitly, not left to the flag check below:
      # if the user already tapped back on, the flag is clear
      # by the time this runs, and the exit is still not a
      # fault class.
      fast_exits = 0
      flap_exits = 0
      return
    if btaudio is not None and btaudio.user_off():
      # The backstop for every exit path the caller-side
      # checks did not intercept (a fast-exit backoff, the
      # SCO-flap latch): while the user's off flag stands, an
      # exit is the toggle's consequence, never a fault class
      # -- no backoff, no latch. The outer loop's user-off
      # wait owns the state.
      return
    if reason == "mode-flip":
      fast_exits = 0
      flap_exits = 0
      return
    if reason == "device-lost":
      fast_exits = 0
      # A device lost almost immediately after launch is the
      # likely shape of the car dropping a call-less SCO link:
      # count quick losses toward the flap latch instead of
      # blipping the car's audio every ~20 s forever. The
      # detector never touches SCO, so its device losses are not
      # flap evidence -- the outer gate paces its re-arm.
      if role != "detector" and ran < DEVICE_LOST_FLAP_S:
        flap_exits += 1
        if flap_exits >= FLAP_MAX:
          cloudlog.error("musegadgetwakewordd: %d quick device losses after launch; "
                         "latching for %ds (possible SCO flap)", flap_exits, FLAP_LATCH_S)
          flap_exits = 0
          _publish(True, None, "latched off after repeated quick device losses", False, "latched")
          _flap_latch_wait(stop, True)
      else:
        flap_exits = 0
      return
    if reason == "snd-fault":
      cloudlog.error("musegadgetwakewordd: bluetooth audio latched off after a sound-device fault; "
                     "toggle MuseGadgetBtAudioEnabled to re-arm")
      _publish(True, None, "latched off after a sound-device fault", False, "fault")
      _wait_for_param_toggle(stop, True)
      return
    if reason == "launch-failure":
      fast_exits += 1
      backoff = min(MAX_BACKOFF_S, POLL_S * 2 ** fast_exits)
      cloudlog.warning("musegadgetwakewordd: bluetooth launch failed; backing off %ds", backoff)
      sleep_or_stop(backoff, stop)
      return
    # Launch-chain failures (a guard refusal, the launchers'
    # 70-79 range, a shim's 70/75, and death by a launcher's own
    # 30 s alarm relayed through sudo) are their own class:
    # exponential backoff, no SCO-flap accounting.
    if rc is not None and (rc == 3 or 70 <= rc <= 79 or rc == -signal.SIGALRM):
      fast_exits += 1
      backoff = min(MAX_BACKOFF_S, POLL_S * 2 ** fast_exits)
      cloudlog.warning("musegadgetwakewordd: bluetooth launch chain failed rc=%s after %.0fs; backing off %ds; see %s",
                       rc, ran, backoff, DET_LOG if role == "detector" else CHILD_LOG)
      sleep_or_stop(backoff, stop)
      return
    cloudlog.warning("musegadgetwakewordd: %s exited rc=%s after %.0fs; see %s",
                     role, rc, ran, DET_LOG if role == "detector" else CHILD_LOG)
    # A role that exits almost immediately while its device still
    # reports ready is most likely flapping on SCO: latch it
    # instead of re-attempting forever. Detector exits are exempt:
    # the detector holds no SCO link, so its quick exits are
    # crash-loop evidence for the fast-exit backoff below, not
    # flap evidence.
    if role != "detector" and ran < FLAP_EXIT_S and btaudio is not None:
      _ready, _addr, _why = btaudio.resolve_ready_device()
      if not _ready:
        flap_exits = 0
      if _ready:
        flap_exits += 1
        if flap_exits >= FLAP_MAX:
          cloudlog.error("musegadgetwakewordd: %d quick exits with a ready bluetooth device; "
                         "latching for %ds (possible SCO flap)", flap_exits, FLAP_LATCH_S)
          flap_exits = 0
          _publish(True, None, "latched off after repeated quick exits", False, "latched")
          _flap_latch_wait(stop, True)
          return
    else:
      flap_exits = 0
    if ran < FAST_EXIT_S:
      fast_exits += 1
      backoff = min(MAX_BACKOFF_S, POLL_S * 2 ** fast_exits)
      cloudlog.warning("musegadgetwakewordd: backing off %ds before relaunch", backoff)
      sleep_or_stop(backoff, stop)
    else:
      fast_exits = 0

  def _bt_session(child_env: dict, bt_addr: str) -> None:
    """One Bluetooth-mode session: the detector role, then -- on
    a confirmed wake -- the call role, then back out to the
    outer loop's gates. The detector only ever arms here, after
    the outer gate has passed, and every return from this
    function leaves the feature disarmed: re-arming always
    re-enters through the gate and VM checks, and no state in
    here falls back to a non-Bluetooth launch."""
    nonlocal fast_exits, flap_exits

    def _count_suspect() -> bool:
      """One suspect event toward the false-wake budget (a
      wake-admitted call that ended almost immediately, or a
      confirmed wake that placed no call). Returns True when the
      budget tripped and the latch wait ran -- the session is
      over either way it returns."""
      now = time.monotonic()
      suspect_calls.append(now)
      while suspect_calls and now - suspect_calls[0] > WAKE_RATE_WINDOW_S:
        suspect_calls.pop(0)
      if len(suspect_calls) >= WAKE_RATE_MAX_SUSPECT_CALLS:
        cloudlog.error("musegadgetwakewordd: %d suspect wake events in %ds; disarming for %ds "
                       "(false-wake rate limit; toggle MuseGadgetBtAudioEnabled to re-arm sooner)",
                       len(suspect_calls), WAKE_RATE_WINDOW_S, FLAP_LATCH_S)
        suspect_calls.clear()
        _publish(True, None, "latched off by the false-wake rate limit", False, "latched")
        _flap_latch_wait(stop, True)
        return True
      return False

    cloudlog.info("musegadgetwakewordd: arming the wake-word detector (comma mic, capture-only); detector log at %s", DET_LOG)
    # "starting" until the detector's ready marker exists;
    # run_detector's status_cb publishes from that point on.
    _publish(True, bt_addr, None, False, "starting")
    started = time.monotonic()
    rc, reason = run_detector(child_env, stop,
                              status_cb=lambda ready: _publish(True, bt_addr, None, ready,
                                                               "armed" if ready else "starting"))
    ran = time.monotonic() - started
    _publish(True, None, None, False, "starting")
    if stop["requested"]:
      return
    if reason in ("device-lost", "user-off") and btaudio is not None and btaudio.user_off():
      # The user turned the car link off mid-listen: the
      # device loss (or the monitor stopping the detector for
      # the flag) is the toggle working, not a flap. No
      # classification, no latch accounting -- the outer
      # loop's user-off wait owns the state from here.
      return
    if reason == "wake" and btaudio is not None and btaudio.user_off():
      # The user turned the link off between the wake and the
      # re-gate: no re-gate (its failure would read as a
      # device problem), no suspect accounting, no call.
      return
    if reason == "wake":
      # Re-gate before the call role: the detector may have been
      # armed for hours, and the address resolved at session
      # start can be stale (device re-picked, car reconnected).
      # The mode read here is STRICT (an unreadable param means
      # no call): this is a consent point, not a monitor -- a
      # missed wake costs a repeat, a spurious call opens the
      # car's hands-free link. Anything but a fresh ready device
      # in Bluetooth mode means no call -- disarm and let the
      # outer loop's gates sort it out.
      fresh_addr = None
      if read_bt_mode() is True and btaudio is not None:
        _ready, fresh_addr, _why = btaudio.resolve_ready_device()
        if not _ready:
          fresh_addr = None
      if fresh_addr is None:
        cloudlog.warning("musegadgetwakewordd: wake confirmed but no bluetooth device is ready on re-check; not placing the call")
        # A wake that places no call still counts toward the
        # false-wake budget: a TV plus flapping device readiness
        # must not be an unbudgeted loop.
        _count_suspect()
        return
      cloudlog.info("musegadgetwakewordd: wake word confirmed; starting the call over bluetooth audio")
      _publish(True, fresh_addr, None, True, "in-call")
      started = time.monotonic()
      rc, reason = run_child(child_env, stop, fresh_addr,
                             status_cb=lambda: _publish(True, fresh_addr, None, True, "in-call"),
                             call_only=True, max_run_s=WAKE_CALL_MAX_S)
      ran = time.monotonic() - started
      _publish(True, None, None, False, "starting")
      # Every call end is logged with its shape: the suspect
      # threshold and the rc-0 assumption get calibrated from
      # exactly these lines on real drives.
      cloudlog.info("musegadgetwakewordd: wake-admitted call ended: rc=%s reason=%s after %.1fs", rc, reason, ran)
      if stop["requested"]:
        return
      if reason in ("device-lost", "user-off") and btaudio is not None and btaudio.user_off():
        # Same as the detector's case above: the user hung
        # the link up on purpose; not device loss, no flap
        # accounting.
        return
      if reason == "exit" and rc == 0:
        # A call that ended cleanly is USE, not a crash: it must
        # never feed the fast-exit backoff or the SCO-flap latch
        # (a normal call is shorter than both windows by design).
        fast_exits = 0
        flap_exits = 0
        # Suspect-call budget: a clean call that ends almost
        # immediately was almost certainly not a conversation
        # (the SDK ends a speechless call on its own inside this
        # scale). Only clean exits count -- a crash already paid
        # its own backoff in the classifier, and counting it here
        # too could latch twice back to back.
        if ran < WAKE_SUSPECT_CALL_S and _count_suspect():
          return
      elif reason == "call-cap":
        cloudlog.warning("musegadgetwakewordd: wake-admitted call ended at the duration cap")
        fast_exits = 0
        flap_exits = 0
      else:
        _bt_classify(rc, reason, ran, "voice client")
      # Re-arm cooldown: Muse's last words leave the car
      # speakers and enter the comma mic; an immediate detector
      # relaunch risks a self-wake loop.
      sleep_or_stop(REARM_COOLDOWN_S, stop)
      return
    if reason == "unconfirmed" and btaudio is not None and btaudio.user_off():
      # As with the wake path: the user's off tap ends the
      # session without false-wake accounting or a latch.
      return
    if reason == "unconfirmed":
      now = time.monotonic()
      wake_events.append(now)
      while wake_events and now - wake_events[0] > WAKE_RATE_WINDOW_S:
        wake_events.pop(0)
      if len(wake_events) >= WAKE_RATE_MAX_UNCONFIRMED:
        cloudlog.error("musegadgetwakewordd: %d unconfirmed wake detections in %ds; disarming for %ds "
                       "(false-wake rate limit; toggle MuseGadgetBtAudioEnabled to re-arm sooner)",
                       len(wake_events), WAKE_RATE_WINDOW_S, FLAP_LATCH_S)
        wake_events.clear()
        _publish(True, None, "latched off by the false-wake rate limit", False, "latched")
        _flap_latch_wait(stop, True)
      else:
        # A brief settle before re-arming: the tail of whatever
        # fooled the detector should not still be in the air.
        sleep_or_stop(REARM_COOLDOWN_S, stop)
      return
    _bt_classify(rc, reason, ran, "detector")

  while not stop["requested"]:
    try:
      problem = wakeword_problem(env)
      if problem is not None:
        if problem != last_problem:
          cloudlog.warning("musegadgetwakewordd: waiting: %s", problem)
          last_problem = problem
        _publish(bool(read_bt_mode()), None, problem, False, "off")
        sleep_or_stop(POLL_S, stop)
        continue

      bt = read_bt_mode()
      if bt is None:
        problem = "MuseGadgetBtAudioEnabled could not be read; waiting rather than launching on the comma's hardware"
        if problem != last_problem:
          cloudlog.warning("musegadgetwakewordd: waiting: %s", problem)
          last_problem = problem
        _publish(False, None, problem, False, "off")
        sleep_or_stop(POLL_S, stop)
        continue
      bt_addr = None
      if bt and btaudio is not None and btaudio.user_off():
        # The user turned the car link off at the settings
        # panel: link-down is the expected state, not a fault.
        # No gate, no apply, nothing that would heal or
        # escalate the car's absence -- publish the off state
        # and wait. Muse audio stays silent (the fail-closed
        # design), and the flag clears only from the panel's
        # connect press.
        if last_problem != "user-off":
          cloudlog.info("musegadgetwakewordd: car bluetooth link is off at the user's request; waiting")
          last_problem = "user-off"
        _publish(True, None, None, False, "off")
        sleep_or_stop(BT_DEVICE_POLL_S, stop)
        continue
      if bt:
        problem, bt_addr, wait_s = bt_gate.check(stop)
        if problem is not None:
          if problem != last_problem:
            cloudlog.warning("musegadgetwakewordd: waiting: %s", problem)
            last_problem = problem
          _publish(True, None, problem, False, "waiting")
          sleep_or_stop(wait_s, stop)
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
      child_env["MUSEGADGET_SUPERVISOR_PID"] = str(os.getpid())
      starttime = _proc_starttime(os.getpid())
      if starttime is not None:
        child_env["MUSEGADGET_SUPERVISOR_STARTTIME"] = str(starttime)
      if bt:
        # Mic-trigger session: the capture-only detector role and,
        # on a confirmed wake, the call role. All classification
        # and waits happen inside; the loop re-enters through the
        # gates above before anything can arm again.
        _bt_session(child_env, bt_addr)
        continue
      cloudlog.info("musegadgetwakewordd: starting wake-word listening (sensitivity %s, bluetooth audio %s); client log at %s",
                    child_env["MUSEGADGET_WAKE_SENSITIVITY"], "on" if bt else "off", CHILD_LOG)
      started = time.monotonic()
      _publish(bt, bt_addr, None, True)
      rc, reason = run_child(child_env, stop, bt_addr,
                             status_cb=lambda: _publish(bt, bt_addr, None, True))
      # No address here: an exited child has no connected device,
      # and showing the launch-time address until the gate next
      # publishes would contradict the no-device silence rule on
      # the menu's status line.
      _publish(bt, None, None, False)
      if stop["requested"]:
        break
      ran = time.monotonic() - started

      if reason == "mode-flip":
        fast_exits = 0
        flap_exits = 0
        continue
      if reason == "device-lost":
        fast_exits = 0
        # A device lost almost immediately after launch is the
        # likely shape of the car dropping a call-less SCO link:
        # the device vanishes, the child stops, the car
        # reconnects, and the cycle would repeat every ~20 s
        # forever, blipping the car's audio each time. Count
        # quick device-lost exits toward the same flap latch.
        if bt and ran < DEVICE_LOST_FLAP_S:
          flap_exits += 1
          if flap_exits >= FLAP_MAX:
            cloudlog.error("musegadgetwakewordd: %d quick device losses after launch; "
                           "latching for %ds (possible SCO flap)", flap_exits, FLAP_LATCH_S)
            flap_exits = 0
            _flap_latch_wait(stop, bt)
        else:
          flap_exits = 0
        continue
      if reason == "snd-fault":
        cloudlog.error("musegadgetwakewordd: bluetooth audio latched off after a sound-device fault; "
                       "toggle MuseGadgetBtAudioEnabled to re-arm")
        _wait_for_param_toggle(stop, bt)
        continue
      if reason == "launch-failure":
        fast_exits += 1
        backoff = min(MAX_BACKOFF_S, POLL_S * 2 ** fast_exits)
        cloudlog.warning("musegadgetwakewordd: bluetooth launch failed; backing off %ds", backoff)
        sleep_or_stop(backoff, stop)
        continue

      # Launch-chain failures (the trampoline's refusal, the
      # launcher's 70-79 range, the shim's 70, and death by the
      # launcher's own 30 s alarm relayed through sudo -- the
      # client can never die by SIGALRM, the alarm is cleared
      # before its exec) are their own class: exponential
      # backoff, no SCO-flap accounting, and a log line that says
      # what actually failed.
      if bt and rc is not None and (rc == 3 or 70 <= rc <= 79 or rc == -signal.SIGALRM):
        fast_exits += 1
        backoff = min(MAX_BACKOFF_S, POLL_S * 2 ** fast_exits)
        cloudlog.warning("musegadgetwakewordd: bluetooth launch chain failed rc=%s after %.0fs; backing off %ds; see %s",
                         rc, ran, backoff, CHILD_LOG)
        sleep_or_stop(backoff, stop)
        continue

      cloudlog.warning("musegadgetwakewordd: voice client exited rc=%s after %.0fs; see %s", rc, ran, CHILD_LOG)
      # A Bluetooth-mode client that exits almost immediately while
      # its device still reports ready is most likely flapping on
      # SCO (the car dropping a call-less link). That is a distinct
      # failure class from a crash: latch it instead of re-attempting
      # SCO forever, since every attempt can blip the car's audio.
      if bt and ran < FLAP_EXIT_S and btaudio is not None:
        _ready, _addr, _why = btaudio.resolve_ready_device()
        if not _ready:
          flap_exits = 0
        if _ready:
          flap_exits += 1
          if flap_exits >= FLAP_MAX:
            cloudlog.error("musegadgetwakewordd: %d quick exits with a ready bluetooth device; "
                           "latching for %ds (possible SCO flap)", flap_exits, FLAP_LATCH_S)
            flap_exits = 0
            _flap_latch_wait(stop, bt)
            continue
      else:
        flap_exits = 0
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

  # A clean stop (feature toggled off, manager shutdown) must
  # not leave the last summary standing in MuseGadgetStatus:
  # the sunnylink.ai status row would keep reading it as the
  # current state. The param is also cleared at manager start,
  # so this covers the feature-off case, not just reboots.
  try:
    Params().remove("MuseGadgetStatus")
  except Exception:  # noqa: BLE001
    pass

  sys.exit(0)


if __name__ == "__main__":
  main()
