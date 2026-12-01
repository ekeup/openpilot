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
CHILD_LOG = os.path.join(WW_DIR, "voice-call.log")
_HERE = os.path.dirname(os.path.abspath(__file__))
TRAMPOLINE = os.path.join(_HERE, "wakeword_voice_call.py")
BT_SHIM = os.path.join(_HERE, "wakeword_bt_shim.py")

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
  if pid is not None and ("wakeword_voice_call" in _cmdline(pid) or "wakeword_bt_shim" in _cmdline(pid)):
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


def _signal_group(pid: int, sig: signal.Signals) -> None:
  try:
    os.killpg(pid, sig)
  except (ProcessLookupError, PermissionError):
    pass


def _read_bt_client_pid(shim_pid: int) -> tuple:
  """(pid, starttime) of the guarded client from the launcher's
  pidfile, verified: its cmdline is the voice client and its
  ancestor chain reaches the shim the supervisor launched. The
  starttime is captured so later kills can re-verify identity --
  a recycled pid must never be signalled."""
  try:
    with open(BT_CLIENT_PIDFILE) as f:
      pid = int(f.read().strip())
  except (OSError, ValueError):
    return None, None
  if pid <= 0 or "wakeword_voice_call" not in _cmdline(pid):
    return None, None
  if shim_pid not in _ancestors(pid):
    return None, None
  starttime = _proc_starttime(pid)
  if starttime is None:
    return None, None
  return pid, starttime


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


def run_child(env: dict, stop: dict, bt_addr: str | None = None, status_cb=None) -> tuple:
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
  mode rather than leaving the old mode's audio path running)."""
  os.makedirs(WW_DIR, exist_ok=True)
  launched_bt = bt_addr is not None
  child_env = dict(env)
  if launched_bt:
    launch_id = f"{int(time.time())}-{os.getpid()}"
    try:
      config_path = btaudio.write_alsa_config(bt_addr, launch_id)
    except (OSError, ValueError) as e:
      cloudlog.error("musegadgetwakewordd: could not generate the bluetooth ALSA config: %s", e)
      return None, "launch-failure"
    child_env["ALSA_CONFIG_PATH"] = config_path
    child_env["MUSEGADGET_BT_AUDIO"] = "1"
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

    def _regate_loop() -> None:
      # Sleep before the first probe: the gate just passed, and a
      # transient miss during SCO setup must not count toward
      # device loss. An exception counts as a failure -- a thread
      # that dies silently would disable device-loss detection.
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

    regate_thread = None
    if launched_bt:
      regate_thread = threading.Thread(target=_regate_loop, daemon=True, name="bt-regate")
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


def _status_state(bt: bool | None, bt_addr: str | None, bt_problem: str | None, listener_running: bool) -> dict:
  def _param(name: str) -> bool:
    try:
      return Params().get_bool(name)
    except Exception:  # noqa: BLE001
      return False

  return {
    "gadget_enabled": _param("MuseGadgetEnabled"),
    "wake_enabled": _param("MuseGadgetWakeWordEnabled"),
    "bt_mode": bool(bt),
    "bt_device": bt_addr,
    "bt_problem": bt_problem,
    "listener_running": listener_running,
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
  while not stop["requested"]:
    try:
      problem = wakeword_problem(env)
      if problem is not None:
        if problem != last_problem:
          cloudlog.warning("musegadgetwakewordd: waiting: %s", problem)
          last_problem = problem
        _publish_status(_status_state(bool(read_bt_mode()), None, problem, False), status_cache)
        sleep_or_stop(POLL_S, stop)
        continue

      bt = read_bt_mode()
      if bt is None:
        problem = "MuseGadgetBtAudioEnabled could not be read; waiting rather than launching on the comma's hardware"
        if problem != last_problem:
          cloudlog.warning("musegadgetwakewordd: waiting: %s", problem)
          last_problem = problem
        _publish_status(_status_state(False, None, problem, False), status_cache)
        sleep_or_stop(POLL_S, stop)
        continue
      bt_addr = None
      if bt:
        problem, bt_addr, wait_s = bt_gate.check(stop)
        if problem is not None:
          if problem != last_problem:
            cloudlog.warning("musegadgetwakewordd: waiting: %s", problem)
            last_problem = problem
          _publish_status(_status_state(True, None, problem, False), status_cache)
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
      cloudlog.info("musegadgetwakewordd: starting wake-word listening (sensitivity %s, bluetooth audio %s); client log at %s",
                    child_env["MUSEGADGET_WAKE_SENSITIVITY"], "on" if bt else "off", CHILD_LOG)
      started = time.monotonic()
      _publish_status(_status_state(bt, bt_addr, None, True), status_cache)
      rc, reason = run_child(child_env, stop, bt_addr,
                             status_cb=lambda: _publish_status(_status_state(bt, bt_addr, None, True), status_cache))
      # No address here: an exited child has no connected device,
      # and showing the launch-time address until the gate next
      # publishes would contradict the no-device silence rule on
      # the menu's status line.
      _publish_status(_status_state(bt, None, None, False), status_cache)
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

  sys.exit(0)


if __name__ == "__main__":
  main()
