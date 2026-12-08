#!/usr/bin/env python3
"""Bluetooth audio routing for the Muse Gadget (Erik's audio
architecture, 2026-11-30).

The rule: the comma's microphone and speaker belong exclusively to
comma processes. The Muse SDK — and any later add-on audio, such
as Spotify — may use ONLY Bluetooth audio devices. Bluetooth is
REQUIRED, not preferred: when no Bluetooth audio device is
connected, the gadget side gets no audio path at all (silence),
never the comma hardware, never any other fallback.

This module is the shared machinery for that rule:

- A generated, allowlist ALSA config. The SDK's voice client opens
  PortAudio's default device; ALSA_CONFIG_PATH decides what
  "default" means. The generated file defines exactly one PCM — a
  plug over the bluealsa (Bluetooth) hands-free device — and
  nothing else, so no name the client can ask for resolves to the
  comma's sound hardware. (An earlier draft included the system
  alsa.conf and tried to override the hardware names one by one;
  Claude's design review showed a denylist is incomplete by
  construction, so the config is an allowlist instead.)
- A device gate. `bluealsa-aplay -L` lists an HFP device's PCM at
  0 Hz until its codec is selected; the gate requires the SCO
  profile at 8000 Hz (CVSD selected — this bluez-alsa build has no
  mSBC, and its source sets CVSD autonomously during service-level
  setup, so the gate passes once the car's hands-free link is up).
- The root apply path (--apply, run via a root-owned copy under
  /data/musegadget-root): presents the adapter as a phone
  (Class 0x5A020C, name "Erik's Comma") next to the base install's
  ExchangeMTU cap, and enables bluealsa's hfp-ag profile alongside
  a2dp-source. Idempotent, stamp-gated, read-back verified.
- Freshness checks for the root-owned copies, so a branch update
  cannot silently leave a stale launcher running as root.
- The pinned device's link state (bluetoothctl info), automatic
  Trusted for the pinned device (a paired-but-untrusted car's
  service connections are rejected by BlueZ, and setting trust
  by hand is not a step that should exist), and the user's off
  switch for the car link (a flag file the settings panel's
  car-bluetooth toggle sets and clears).

The /dev/snd denial itself lives in snd_guard_launch.py; this
module never touches the comma's audio path, and nothing here runs
at import time. Stdlib only: the root apply path executes a copy of
this file, and it must not depend on the live tree.
"""

from __future__ import annotations
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import time

MUSEGADGET_DIR = "/data/musegadget"
BT_DIR = os.path.join(MUSEGADGET_DIR, "btaudio")
DEVICE_TXT = os.path.join(BT_DIR, "device.txt")
USER_OFF_TXT = os.path.join(BT_DIR, "user_off")

ROOT_DIR = "/data/musegadget-root"
ROOT_MAIN_CONF = os.path.join(ROOT_DIR, "bluetooth-main.conf")
ROOT_BTAUDIO = os.path.join(ROOT_DIR, "btaudio.py")
ROOT_LAUNCHER = os.path.join(ROOT_DIR, "snd_guard_launch.py")
ROOT_DET_LAUNCHER = os.path.join(ROOT_DIR, "det_guard_launch.py")
ROOT_CAPTURE_SND = os.path.join(ROOT_DIR, "capture-snd")
ROOT_APPLY = os.path.join(ROOT_DIR, "apply_bt_audio.sh")
ROOT_EMPTY_SND = os.path.join(ROOT_DIR, "empty-snd")
ROOT_STAMP = os.path.join(ROOT_DIR, "STAMP")

ETC_MAIN_CONF = "/etc/bluetooth/main.conf"
STOCK_MAIN_CONF_FALLBACK = ETC_MAIN_CONF
DROPIN_DIR = "/run/systemd/system/bluealsa.service.d"
DROPIN_PATH = os.path.join(DROPIN_DIR, "10-musegadget.conf")
RUN_STAMP = "/run/musegadget-btaudio.stamp"
RUN_LOCK = "/run/musegadget-btaudio.lock"
STOCK_BLUEALSA_UNIT = "/usr/lib/systemd/system/bluealsa.service"

HFP_AG_UUID = "0000111f-0000-1000-8000-00805f9b34fb"
ADAPTER_CLASS = "0x5A020C"
ADAPTER_CLASS_MAJOR_MINOR = 0x020C  # Phone major, Smartphone minor
ADAPTER_NAME = "Erik's Comma"
EXCHANGE_MTU = "256"

BDADDR_RE = re.compile(r"^[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}$")
_APLAY_DEV_RE = re.compile(r"^bluealsa:DEV=([0-9A-Fa-f:]{17}),PROFILE=(\w+),")
_APLAY_DIR_RE = re.compile(r"^\s*(?:playback|capture),.*?\b(\d+)\s*Hz\b")
_APLAY_HZ_RE = re.compile(r"\b(\d+)\s*Hz\b")


def _run(argv: list, timeout: float = 15.0, combine: bool = True) -> tuple:
  """(returncode, output). Output is stdout+stderr unless
  combine=False (stdout only -- for reads whose bytes are hashed
  or parsed as file content). returncode is None on timeout or
  launch failure. PATH is pinned: this file runs as root, and its
  subprocesses must not resolve through a caller's PATH."""
  env = {**os.environ, "LC_ALL": "C", "PATH": "/usr/sbin:/usr/bin:/sbin:/bin"}
  try:
    out = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=env)
    return out.returncode, (out.stdout or "") + ((out.stderr or "") if combine else "")
  except (OSError, subprocess.TimeoutExpired) as e:
    return None, str(e)


def _sha256_bytes(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


def _sha256_file(path: str) -> str | None:
  try:
    with open(path, "rb") as f:
      return _sha256_bytes(f.read())
  except OSError:
    return None


# ----------------------------------------------------------------
# ALSA config (allowlist)

def generate_alsa_config(dev_addr: str) -> str:
  """The whole audio world of a Bluetooth-mode voice client: one
  PCM, the bluealsa hands-free device at a pinned address. No
  system config is included, so hardware names (hw, plughw,
  front, dmix, ...) simply do not exist for this process."""
  if not BDADDR_RE.fullmatch(dev_addr or ""):
    raise ValueError(f"not a Bluetooth address: {dev_addr!r}")
  return (
    "# Muse Gadget Bluetooth audio -- generated per launch by\n"
    "# btaudio.py; do not edit. Allowlist config: the only PCM\n"
    "# that exists here is the Bluetooth hands-free device. No\n"
    "# name in this file can resolve to the comma's sound\n"
    "# hardware, and the system ALSA config is not included.\n"
    "pcm.!default {\n"
    "  type plug\n"
    "  slave.pcm {\n"
    "    type bluealsa\n"
    f"    device \"{dev_addr.upper()}\"\n"
    "    profile \"sco\"\n"
    "    service \"org.bluealsa\"\n"
    "  }\n"
    "  hint {\n"
    "    show on\n"
    "    description \"Bluetooth hands-free (Muse Gadget)\"\n"
    "  }\n"
    "}\n"
  )


def write_alsa_config(dev_addr: str, launch_id: str) -> str:
  """Write the per-launch config atomically and return its path.
  Per-launch paths remove the check-then-use window: a config is
  generated for one launch, handed to that child, and never
  rewritten while a child runs (alsa-lib re-reads config files on
  change, so a shared path could change a running child's next
  open). Raises on any failure -- a failed generation must fault
  the launch, never fall back to a stale config."""
  if not re.fullmatch(r"[A-Za-z0-9_.-]+", launch_id):
    raise ValueError(f"bad launch id: {launch_id!r}")
  text = generate_alsa_config(dev_addr)
  data = text.encode()
  os.makedirs(BT_DIR, exist_ok=True)
  final = os.path.join(BT_DIR, f"alsa-bt-{launch_id}.conf")
  tmp = final + ".tmp"
  with open(tmp, "wb") as f:
    f.write(data)
    f.flush()
    os.fsync(f.fileno())
  with open(tmp, "rb") as f:
    if _sha256_bytes(f.read()) != _sha256_bytes(data):
      raise OSError("generated ALSA config failed read-back verification")
  os.replace(tmp, final)
  for name in os.listdir(BT_DIR):
    if name.startswith("alsa-bt-") and (name.endswith(".conf") or name.endswith(".conf.tmp")) \
        and os.path.join(BT_DIR, name) != final:
      try:
        os.unlink(os.path.join(BT_DIR, name))
      except OSError:
        pass
  return final


# ----------------------------------------------------------------
# Device gate

def read_device_pin() -> tuple:
  """(state, address): state is "absent" (no pin file; any ready
  device may be used), "ok" (pinned address, uppercased), or
  "invalid" (a pin file exists but does not hold exactly one
  address -- fail closed; a half-written pin must never silently
  mean "unpinned")."""
  try:
    with open(DEVICE_TXT) as f:
      raw = f.read()
  except FileNotFoundError:
    return "absent", None
  except OSError:
    return "invalid", None
  value = raw.strip()
  if BDADDR_RE.match(value):
    return "ok", value.upper()
  return "invalid", None


def bt_audio_devices(timeout: float = 3.0) -> dict | None:
  """{address: sampling Hz} for HFP (PROFILE=sco) PCMs bluealsa
  currently lists, or None when bluealsa cannot be queried at all.
  A device whose codec is not yet selected lists at 0 Hz.

  bluealsa-aplay -L prints each PCM in one of two shapes: the
  rate on the direction line ("playback, ... 8000 Hz"), or, as
  newer bluealsa does, split across a name line (ending in the
  direction) and a codec line ("SCO (CVSD): ... 8000 Hz"). Both
  are accepted: the first rate found after a sco DEV line is
  that PCM's rate."""
  rc, out = _run(["bluealsa-aplay", "-L"], timeout=timeout)
  if rc != 0:
    return None
  devices: dict = {}
  pending = None
  for line in out.splitlines():
    m = _APLAY_DEV_RE.match(line.strip())
    if m:
      pending = (m.group(1).upper(), m.group(2)) if m.group(2) == "sco" else None
      continue
    m = _APLAY_DIR_RE.match(line)
    if m and pending is not None:
      devices[pending[0]] = int(m.group(1))
      pending = None
      continue
    if pending is not None:
      # Two-line format: the name line carries no rate, the codec
      # line that follows it does. Take the rate from there.
      m = _APLAY_HZ_RE.search(line)
      if m:
        devices[pending[0]] = int(m.group(1))
        pending = None
  return devices


def resolve_ready_device() -> tuple:
  """(ready, address, reason). Ready means: an HFP device is
  connected with its codec selected (8000 Hz), and the address to
  pin is unambiguous. Anything else is a wait, with a reason code
  the supervisor can log on state changes."""
  pin_state, pin_addr = read_device_pin()
  if pin_state == "invalid":
    return False, None, "device-pin-invalid"
  devices = bt_audio_devices()
  if devices is None:
    return False, None, "bluealsa-unreachable"
  if pin_state == "ok":
    hz = devices.get(pin_addr)
    if hz is None:
      return False, None, "device-not-connected"
    if hz != 8000:
      return False, None, "codec-unselected"
    return True, pin_addr, "ready"
  ready = sorted(addr for addr, hz in devices.items() if hz == 8000)
  if len(ready) == 1:
    return True, ready[0], "ready"
  if len(ready) > 1:
    return False, None, "ambiguous-devices"
  if devices:
    return False, None, "codec-unselected"
  return False, None, "no-device"


# ----------------------------------------------------------------
# Pinned-device link state, auto-trust, and the user's off switch

_INFO_BOOL_KEYS = ("Connected", "Paired", "Bonded", "Trusted")
TRUST_RETRY_S = 60.0
_trust_attempt: dict = {"addr": None, "at": 0.0}


def pinned_link_state(timeout: float = 5.0) -> tuple | None:
  """(connected, paired, trusted) for the PINNED device from
  one `bluetoothctl info` call, or None when there is no usable
  pin or the query fails -- callers must treat None as
  "unknown", never as "disconnected". Paired is Paired-or-
  Bonded (BlueZ versions differ in which they print). This is
  the adapter's own view of the link, distinct from the gate's
  readiness check above (bluealsa says whether Muse audio can
  flow; this says whether the car's link itself is up, and
  whether BlueZ trusts it)."""
  pin_state, pin_addr = read_device_pin()
  if pin_state != "ok":
    return None
  rc, out = _run(["bluetoothctl", "info", pin_addr], timeout=timeout)
  if rc != 0:
    return None
  fields: dict = {}
  for line in out.splitlines():
    stripped = line.strip()
    for key in _INFO_BOOL_KEYS:
      if stripped.startswith(key + ":"):
        fields[key] = stripped.split(":", 1)[1].strip() == "yes"
  if "Connected" not in fields:
    return None
  return (fields["Connected"],
          fields.get("Paired", False) or fields.get("Bonded", False),
          fields.get("Trusted", False))


def ensure_pinned_trusted(state: tuple | None = None, addr: str | None = None, log=print,
                          timeout: float = 10) -> bool | None:
  """Make the pinned device Trusted, automatically: after the
  Dec 7 pairing, the car's service connections were rejected
  until Trusted was set by hand over SSH, and Erik does not
  want that manual step to exist. When the pinned device is
  paired/bonded but not trusted, set Trusted -- the pinned
  address ONLY, never any other device -- and return the
  resulting state; already-trusted and not-paired are no-ops.
  Returns True/False for the pinned device's Trusted state
  afterwards, or None when it cannot be known. Attempts are
  throttled per address: a trust command that does not take
  is retried at most once a minute, not once per caller poll,
  and each attempt is logged once. `state` lets a caller that
  just read pinned_link_state() pass it in, so a poll cycle
  costs one `bluetoothctl info`, not two; `addr` lets that
  caller pass the address its state describes."""
  if state is None:
    state = pinned_link_state()
  if state is None:
    return None
  _connected, paired, trusted = state
  if trusted or not paired:
    return trusted
  if addr is None:
    pin_state, addr = read_device_pin()
    if pin_state != "ok":
      return trusted
  # A caller that already read the pin (the supervisor's
  # publish path) passes it through, so the state acted on and
  # the address trusted come from the same read.
  pin_addr = addr
  now = time.monotonic()
  if _trust_attempt["addr"] == pin_addr and now - _trust_attempt["at"] < TRUST_RETRY_S:
    return trusted
  _trust_attempt["addr"] = pin_addr
  _trust_attempt["at"] = now
  rc, out = _run(["bluetoothctl", "trust", pin_addr], timeout=timeout)
  now_trusted = rc == 0 and "trust succeeded" in out
  log(f"btaudio: pinned device {pin_addr} was paired but not trusted; "
      f"auto-trust {'applied' if now_trusted else 'FAILED'} "
      f"(the car's service connections are rejected while it is untrusted)")
  return now_trusted


def user_off() -> bool:
  """The user's off switch for the car link (the settings
  panel's car-bluetooth toggle): the flag file's existence is
  the state. It survives reboots by design -- "off until I tap
  again" -- and while it is set, the supervisor treats the
  car's absence as the expected state, not a fault."""
  return os.path.exists(USER_OFF_TXT)


def set_user_off() -> None:
  """Set the off switch atomically (tmp + replace, fsynced --
  the pin write's pattern): a half-written flag must never
  read as a state."""
  os.makedirs(BT_DIR, exist_ok=True)
  tmp = USER_OFF_TXT + ".tmp"
  with open(tmp, "w") as f:
    f.write("off\n")
    f.flush()
    os.fsync(f.fileno())
  os.replace(tmp, USER_OFF_TXT)


def clear_user_off() -> None:
  try:
    os.unlink(USER_OFF_TXT)
  except OSError:
    pass


# ----------------------------------------------------------------
# Apply verification (unprivileged; used by the supervisor's gate)

def _service_main_pid(service: str) -> int:
  rc, out = _run(["systemctl", "show", service, "-p", "MainPID", "-p", "ActiveState"], timeout=10)
  pid = 0
  active = ""
  for line in out.splitlines():
    if line.startswith("MainPID="):
      try:
        pid = int(line.split("=", 1)[1])
      except ValueError:
        pid = 0
    elif line.startswith("ActiveState="):
      active = line.split("=", 1)[1].strip()
  return pid if (rc == 0 and active == "active") else 0


def bluealsa_profiles_applied() -> tuple:
  """(ok, reason): the RUNNING bluealsa process carries hfp-ag
  (checked via its /proc cmdline, not the unit file, so a loaded-
  but-not-restarted unit does not pass), bluetoothd lists the
  Handsfree Audio Gateway UUID (the SDP record exists), and the
  adapter presents the phone device class (so a system where the
  config bind was lost mid-boot does not pass on profiles
  alone)."""
  pid = _service_main_pid("bluealsa.service")
  if pid <= 0:
    return False, "bluealsa-not-running"
  try:
    with open(f"/proc/{pid}/cmdline", "rb") as f:
      cmdline = f.read().decode("utf-8", "replace")
  except OSError:
    return False, "bluealsa-cmdline-unreadable"
  if "hfp-ag" not in cmdline:
    return False, "hfp-ag-not-in-bluealsa-cmdline"
  rc, out = _run(["bluetoothctl", "show"], timeout=10)
  if rc != 0 or HFP_AG_UUID not in out.lower():
    return False, "hfp-ag-uuid-not-registered"
  m = re.search(r"Class:\s*0x([0-9a-fA-F]+)", out)
  if not m or (int(m.group(1), 16) & 0x1FFF) != 0x020C:
    return False, "adapter-class-not-phone"
  return True, "applied"


def root_artifacts_problem(tree_musegadget_dir: str) -> str | None:
  """None when the root-owned artifacts exist and match the tree
  sources this supervisor was launched from; otherwise the reason
  the Bluetooth path must wait (setup missing, or stale after a
  branch update)."""
  for path in (ROOT_BTAUDIO, ROOT_LAUNCHER, ROOT_DET_LAUNCHER, ROOT_APPLY):
    if not os.path.isfile(path):
      return f"bluetooth audio not installed; run system/musegadget/setup_musegadget_btaudio.sh (missing {path})"
  if not os.path.isdir(ROOT_EMPTY_SND):
    return "bluetooth audio not installed; run system/musegadget/setup_musegadget_btaudio.sh (missing empty-snd)"
  if not os.path.isdir(ROOT_CAPTURE_SND):
    return "bluetooth audio not installed; run system/musegadget/setup_musegadget_btaudio.sh (missing capture-snd)"
  try:
    with open(ROOT_STAMP) as f:
      stamp = json.load(f)
  except (OSError, ValueError):
    return "bluetooth audio root copies are unstamped; re-run system/musegadget/setup_musegadget_btaudio.sh"
  pairs = (
    ("btaudio.py", os.path.join(tree_musegadget_dir, "btaudio.py"), ROOT_BTAUDIO),
    ("snd_guard_launch.py", os.path.join(tree_musegadget_dir, "snd_guard_launch.py"), ROOT_LAUNCHER),
    ("det_guard_launch.py", os.path.join(tree_musegadget_dir, "det_guard_launch.py"), ROOT_DET_LAUNCHER),
  )
  for key, tree_path, root_path in pairs:
    tree_hash = _sha256_file(tree_path)
    if tree_hash is None or stamp.get(key) != tree_hash or _sha256_file(root_path) != tree_hash:
      return "bluetooth audio root copies are stale after a branch update; re-run system/musegadget/setup_musegadget_btaudio.sh"
  return None


# ----------------------------------------------------------------
# Root apply (--apply). Everything below runs as root, from the
# root-owned copy of this file, via apply_bt_audio.sh.

def _gen_main_conf(stock: str, full: bool = True) -> str:
  """stock /etc/bluetooth/main.conf text plus this build's needs:
  [General] Class (phone presentation) and Name, [GATT]
  ExchangeMTU (the base install's cap; regenerated here so one
  file carries the whole Bluetooth presentation). With
  full=False, only the base install's ExchangeMTU cap is applied
  -- that is the --revert target state."""
  lines = stock.splitlines()

  def set_key(section: str, key: str, value: str) -> None:
    current = None
    section_at = None
    key_at = None
    for i, line in enumerate(lines):
      stripped = line.strip()
      if stripped.startswith("[") and stripped.endswith("]"):
        current = stripped[1:-1]
        if current == section and section_at is None:
          section_at = i
        continue
      # Exact key match: a prefix test would let "Name" match
      # "NameResolving" and "Class" match "ClassicBondedOnly",
      # both real [General] keys in a full BlueZ main.conf.
      if current == section and "=" in stripped and stripped.split("=", 1)[0].strip() == key:
        key_at = i
    if key_at is not None:
      lines[key_at] = f"{key} = {value}"
    elif section_at is not None:
      lines.insert(section_at + 1, f"{key} = {value}")
    else:
      lines.extend([f"[{section}]", f"{key} = {value}"])

  if full:
    set_key("General", "Class", ADAPTER_CLASS)
    set_key("General", "Name", ADAPTER_NAME)
  set_key("GATT", "ExchangeMTU", EXCHANGE_MTU)
  return "\n".join(lines) + "\n"


def _read_stock_main_conf() -> str | None:
  """The stock main.conf text, read in a throwaway mount namespace
  with any bind mounts unwound there -- unmounting in the global
  namespace would open a window where a restarting bluetoothd
  reads the stock file."""
  script = (
    "i=0; while umount /etc/bluetooth/main.conf 2>/dev/null; do "
    "i=$((i+1)); [ $i -ge 8 ] && break; done; "
    "cat /etc/bluetooth/main.conf"
  )
  rc, out = _run(["unshare", "--mount", "--propagation", "private", "sh", "-c", script],
                 timeout=15, combine=False)
  # An uncommented ExchangeMTU in what we read means a bind layer
  # survived the unwind (or the stock file grew one of its own):
  # either way this is not the stock text, and laundering it into
  # "stock" is how stale layers persist. Fail closed. A commented
  # sample line (#ExchangeMTU in BlueZ's reference config) is fine.
  if rc != 0 or re.search(r"^\s*ExchangeMTU\s*=", out, re.M) or len(out) < 10:
    return None
  return out


def _derive_bluealsa_execstart() -> str | None:
  """The stock bluealsa ExecStart with -p hfp-ag added, derived
  from the unit on disk at apply time (never pinned: an OS update
  that changes the stock line changes what we derive)."""
  try:
    with open(STOCK_BLUEALSA_UNIT) as f:
      for line in f:
        line = line.strip()
        if line.startswith("ExecStart=") and line[len("ExecStart="):].strip():
          value = line[len("ExecStart="):].strip()
          if value.endswith("\\"):
            return None  # line continuation: not safe to append to
          if "hfp-ag" in value:
            return value
          return value + " -p hfp-ag"
  except OSError:
    return None
  return None


def _bluetooth_identity() -> tuple:
  """(MainPID, ExecMainStartTimestampMonotonic) for bluetooth."""
  rc, out = _run(["systemctl", "show", "bluetooth.service", "-p", "MainPID",
                  "-p", "ExecMainStartTimestampMonotonic"], timeout=10)
  pid, start = 0, ""
  for line in out.splitlines():
    if line.startswith("MainPID="):
      try:
        pid = int(line.split("=", 1)[1])
      except ValueError:
        pid = 0
    elif line.startswith("ExecMainStartTimestampMonotonic="):
      start = line.split("=", 1)[1].strip()
  return pid, start


def _ensure_adapter_powered(timeout_s: float = 20.0) -> bool:
  """Independent of the stamp: after any bluetoothd restart the
  adapter starts unpowered (AutoEnable=false), and a car cannot
  connect to an unpowered adapter."""
  deadline = time.monotonic() + timeout_s
  while time.monotonic() < deadline:
    rc, out = _run(["bluetoothctl", "show"], timeout=10)
    if rc == 0 and "Powered: yes" in out:
      return True
    _run(["bluetoothctl", "power", "on"], timeout=10)
    time.sleep(1.0)
  return False


def _verify_applied() -> str | None:
  ok, reason = bluealsa_profiles_applied()
  if not ok:
    return f"post-apply verification failed: {reason}"
  rc, out = _run(["bluetoothctl", "show"], timeout=10)
  m = re.search(r"Class: 0x([0-9a-fA-F]+)", out)
  if not m:
    return "post-apply verification failed: no adapter class in bluetoothctl show"
  observed = int(m.group(1), 16)
  # BlueZ takes only the major/minor bits from Class= and computes
  # the service bits from the registered profiles, so the read-back
  # is (computed services) | 0x020C, never literally 0x5A020C.
  if observed & 0x1FFF != ADAPTER_CLASS_MAJOR_MINOR:
    return f"post-apply verification failed: adapter class 0x{observed:06x} is not phone/smartphone"
  return None


def run_apply(log=print) -> str | None:
  """Idempotent system apply. Returns None on success, else a
  problem string. Safe to call repeatedly and concurrently: a
  lock serializes callers, content compares prevent restarts when
  nothing changed, and a /run stamp records the exact state
  (config hash + bluetoothd identity) the last successful restart
  produced, so a run killed between the bind mount and the restart
  is detected and redone rather than silently skipped."""
  if os.geteuid() != 0:
    return "apply must run as root"
  os.makedirs(os.path.dirname(RUN_LOCK), exist_ok=True)
  lock_fd = os.open(RUN_LOCK, os.O_CREAT | os.O_RDWR, 0o644)
  try:
    fcntl.flock(lock_fd, fcntl.LOCK_EX)
    return _run_apply_locked(log)
  finally:
    os.close(lock_fd)


def _run_apply_locked(log) -> str | None:
  rc, out = _run(["bluetoothctl", "show"], timeout=10)
  if rc != 0 or "Controller" not in out:
    return "radio not enabled: no Bluetooth controller (BluetoothEnabled param off?)"

  stock = _read_stock_main_conf()
  if stock is None:
    return "could not read the stock /etc/bluetooth/main.conf"
  generated = _gen_main_conf(stock)
  generated_sha = _sha256_bytes(generated.encode())

  if _sha256_file(ROOT_MAIN_CONF) != generated_sha:
    tmp = ROOT_MAIN_CONF + ".tmp"
    with open(tmp, "w") as f:
      f.write(generated)
    os.chmod(tmp, 0o644)
    os.replace(tmp, ROOT_MAIN_CONF)
    log("btaudio apply: regenerated bluetooth-main.conf")

  # The drop-in: derived from the stock unit, compared by bytes.
  execstart = _derive_bluealsa_execstart()
  if execstart is None:
    return f"could not derive a bluealsa ExecStart from {STOCK_BLUEALSA_UNIT}"
  dropin = f"[Service]\nExecStart=\nExecStart={execstart}\n"
  dropin_changed = False
  try:
    with open(DROPIN_PATH) as f:
      dropin_changed = f.read() != dropin
  except OSError:
    dropin_changed = True
  if dropin_changed:
    os.makedirs(DROPIN_DIR, exist_ok=True)
    tmp = DROPIN_PATH + ".tmp"
    with open(tmp, "w") as f:
      f.write(dropin)
    os.replace(tmp, DROPIN_PATH)
    log("btaudio apply: bluealsa drop-in updated (hfp-ag enabled)")
  # Reload whenever the bytes changed OR systemd still wants one:
  # a run killed between the write and the reload must not leave
  # the drop-in permanently unloaded (the byte compare alone
  # would call it done and verify against the old unit forever).
  rc, out = _run(["systemctl", "show", "bluealsa.service", "-p", "NeedDaemonReload"], timeout=10)
  if dropin_changed or (rc == 0 and "NeedDaemonReload=yes" in out):
    rc, out = _run(["systemctl", "daemon-reload"], timeout=30)
    if rc != 0:
      return f"systemctl daemon-reload failed: {out.strip()[-200:]}"
    dropin_changed = True

  # Decide whether bluetoothd must restart: the mounted config
  # differs from the generated file, or the stamp does not prove
  # this bluetoothd already restarted onto this exact config.
  try:
    with open(ETC_MAIN_CONF) as f:
      mounted = f.read()
  except OSError:
    mounted = ""
  stamp = {}
  try:
    with open(RUN_STAMP) as f:
      stamp = json.load(f)
  except (OSError, ValueError):
    stamp = {}
  bt_pid, bt_start = _bluetooth_identity()
  stamp_fresh = (stamp.get("conf_sha") == generated_sha and stamp.get("bt_pid") == bt_pid
                 and stamp.get("bt_start") == bt_start and bt_pid > 0)
  restarted_bt = False
  if mounted != generated or not stamp_fresh:
    if mounted != generated:
      rc, out = _run(["mount", "--bind", ROOT_MAIN_CONF, ETC_MAIN_CONF], timeout=15)
      if rc != 0:
        return f"bind-mount of bluetooth-main.conf failed: {out.strip()[-200:]}"
    rc, out = _run(["systemctl", "restart", "bluetooth.service"], timeout=60)
    if rc != 0:
      return f"bluetooth.service restart failed: {out.strip()[-200:]}"
    restarted_bt = True
    log("btaudio apply: bluetooth.service restarted onto the phone-class config")

  if not _ensure_adapter_powered():
    return "adapter did not power on after apply"

  # bluetoothd's own view of the config (its mount namespace).
  bt_pid, bt_start = _bluetooth_identity()
  if bt_pid > 0:
    try:
      with open(f"/proc/{bt_pid}/root{ETC_MAIN_CONF}") as f:
        daemon_view = f.read()
    except OSError:
      daemon_view = ""
    if f"Class = {ADAPTER_CLASS}" not in daemon_view or f"ExchangeMTU = {EXCHANGE_MTU}" not in daemon_view:
      return "bluetoothd does not see the generated config in its mount namespace"

  # bluealsa: restart when bluetooth restarted (its profile
  # registrations died with the old bluetoothd), when the drop-in
  # changed, or when it is not running with hfp-ag already.
  ok, _ = bluealsa_profiles_applied()
  if restarted_bt or dropin_changed or not ok:
    rc, out = _run(["systemctl", "restart", "bluealsa.service"], timeout=60)
    if rc != 0:
      return f"bluealsa.service restart failed: {out.strip()[-200:]}"
    log("btaudio apply: bluealsa.service restarted")

  problem = None
  deadline = time.monotonic() + 15
  while time.monotonic() < deadline:
    problem = _verify_applied()
    if problem is None:
      break
    time.sleep(1.0)
  if problem is not None:
    return problem

  bt_pid, bt_start = _bluetooth_identity()
  with open(RUN_STAMP, "w") as f:
    json.dump({"conf_sha": generated_sha, "bt_pid": bt_pid, "bt_start": bt_start}, f)
  log("btaudio apply: verified (phone class, hfp-ag registered, adapter powered)")
  return None


def run_revert(log=print) -> str | None:
  """Undo the apply, restoring the base install's Bluetooth
  state: drop-in removed, and /etc/bluetooth/main.conf bound to
  the base-style config (stock + ExchangeMTU cap only -- exactly
  what setup_musegadget.sh leaves). Unmounting the whole stack
  and re-binding the base file once is deliberate: the stack's
  layers all bind the same generated file, so they cannot be
  told apart, and popping only ours is not possible. Root only;
  returns a problem string or None."""
  if os.geteuid() != 0:
    return "revert must run as root"
  os.makedirs(os.path.dirname(RUN_LOCK), exist_ok=True)
  lock_fd = os.open(RUN_LOCK, os.O_CREAT | os.O_RDWR, 0o644)
  try:
    fcntl.flock(lock_fd, fcntl.LOCK_EX)
    try:
      os.unlink(DROPIN_PATH)
    except OSError:
      pass
    rc, out = _run(["systemctl", "daemon-reload"], timeout=30)
    if rc != 0:
      return f"systemctl daemon-reload failed: {out.strip()[-200:]}"
    for _ in range(8):
      rc, _ = _run(["umount", ETC_MAIN_CONF], timeout=15)
      if rc != 0:
        break
    stock = _read_stock_main_conf()
    if stock is None:
      return "could not read the stock main.conf after unmounting; rebooting also restores stock"
    base = _gen_main_conf(stock, full=False)
    tmp = ROOT_MAIN_CONF + ".tmp"
    with open(tmp, "w") as f:
      f.write(base)
    os.chmod(tmp, 0o644)
    os.replace(tmp, ROOT_MAIN_CONF)
    rc, out = _run(["mount", "--bind", ROOT_MAIN_CONF, ETC_MAIN_CONF], timeout=15)
    if rc != 0:
      return f"re-bind of the base config failed: {out.strip()[-200:]}"
    rc, out = _run(["systemctl", "restart", "bluetooth.service"], timeout=60)
    if rc != 0:
      return f"bluetooth.service restart failed: {out.strip()[-200:]}"
    if not _ensure_adapter_powered():
      return "adapter did not power on after revert"
    rc, out = _run(["systemctl", "restart", "bluealsa.service"], timeout=60)
    if rc != 0:
      return f"bluealsa.service restart failed: {out.strip()[-200:]}"
    try:
      os.unlink(RUN_STAMP)
    except OSError:
      pass
    log("btaudio revert: base bluetooth presentation restored (stock + ExchangeMTU cap, stock bluealsa)")
    return None
  finally:
    os.close(lock_fd)


def main() -> int:
  if "--revert" in sys.argv:
    problem = run_revert()
    if problem is not None:
      print(f"btaudio revert: {problem}", file=sys.stderr)
      return 1
    return 0
  if "--apply" in sys.argv:
    problem = run_apply()
    if problem is not None:
      print(f"btaudio apply: {problem}", file=sys.stderr)
      return 1
    return 0
  if "--verify" in sys.argv:
    ok, reason = bluealsa_profiles_applied()
    print(f"bluealsa profiles: {'applied' if ok else reason}")
    ready, addr, reason = resolve_ready_device()
    print(f"device gate: {'ready ' + str(addr) if ready else reason}")
    return 0 if ok else 1
  print(__doc__)
  return 2


if __name__ == "__main__":
  sys.exit(main())
