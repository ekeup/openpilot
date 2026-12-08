#!/usr/bin/python3
"""Put the comma into Bluetooth pairing mode for a bounded window.

Launched detached by the "pair bluetooth" button in the
sunnypilot settings section (Erik's placement, 2026-12-01: the
pairing button lives under SunnyPilot, not in the sunnylink
menu). An external device -- the Honda head unit first, other
headsets later -- initiates the pairing from its side while the
comma is discoverable.

Pairing confirmation (changed 2026-12-04): the first version
answered with a NoInputNoOutput agent (Just Works), on the
assumption that a head unit can always complete that mode.
Erik's CR-V disproved it the same day the button shipped: its
HandsFreeLink uses SSP numeric comparison -- it displays a
six-digit number and waits for the "phone" to confirm the
number matches. Verified live from the comma mid-attempt:
HandsFreeLink connected but Paired/Bonded stayed no, and both
attempts timed out, because a NoInputNoOutput agent is never
asked to confirm anything. This version therefore registers a
real BlueZ agent (org.bluez.Agent1 over D-Bus, capability
DisplayYesNo) for the duration of the window, and drives the
adapter's Pairable/Discoverable properties over D-Bus too --
synchronously, with read-back -- instead of fire-and-forget
bluetoothctl commands whose effect was never verified.

Security shape of auto-confirm: pressing the button is the
user saying "pair with the device I am about to use", and
auto-confirm discards the protection numeric comparison
normally provides -- for 120 seconds, another device in
Bluetooth range could try to be paired in the car's place.
The bounds on that, in the order they bite:
- The window is short and opened by hand, on the device, by
  the person standing next to the car.
- The agent only answers a device whose Bluetooth class is
  audio/video (the car's class, 0x04 major; phones and
  computers are refused), only the first such device to ask,
  and at most three confirmation attempts while that device
  stays unpaired. Refused pairing requests never bind the
  window, but they are counted: after eight refusals the
  agent stops doing bluetoothctl lookups for new devices, so
  in-range noise cannot keep spawning subprocesses. The
  bound device is exempt from that cap -- its requests are
  still checked and answered -- so noise cannot lock the car
  out of its own window either.
- The car-first pinning below records at most one lone first
  pairing as Muse's audio device and never overwrites an
  existing pin, so no later window can re-point the audio
  path at all.
Those bounds reduce the risk; they do not erase it. An
attacker in range during a first-ever pairing window, with
an audio/video-class hands-free device, actively racing the
car, could still win and be pinned. Erik accepted that trade
for a pairing flow the car can actually complete
(2026-12-04). Every agent decision is logged to
/data/musegadget/bt-pair.log.

Safety shape:
- The window is bounded twice: BlueZ's own DiscoverableTimeout
  reverts discoverability even if this process dies, and the
  process explicitly turns discoverable and pairable off at
  the end on every exit path it can reach (timeout callback,
  signal handler, exception, watchdog).
- The agent's lifetime is tied to this process's bus
  connection: however the process dies, bluetoothd drops the
  agent, and a pairing request that needs an agent then has
  nothing to answer it. PairableTimeout is set as a further
  backstop, so even a window whose process was killed stops
  being pairable shortly after it should have ended.
- A lockfile (flock, released by the kernel on process death)
  makes concurrent invocations no-ops: a second press while a
  window is open does not extend it.
- Nothing here initiates a pairing or a connection itself; it
  only opens the window and answers the external device's
  requests as described above. The bond is created by the
  external device's request and BlueZ's agent exchange.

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
device made; it still pairs and connects nothing itself. The
one further exception is trust: when the device this window
paired is the pinned one, it is trusted on the spot (see
_trust_pinned_pairing) -- a paired-but-untrusted car's service
connections are rejected by BlueZ, and Erik does not want
setting trust by hand to be a step (2026-12-08).
"""

from __future__ import annotations

import fcntl
import os
import re
import signal
import subprocess
import sys
import time

WINDOW_S = 120
LOCK_PATH = "/data/musegadget/btaudio/pair-mode.lock"
DEVICE_TXT = "/data/musegadget/btaudio/device.txt"
LOG_PATH = "/data/musegadget/bt-pair.log"
BLUETOOTHCTL = "/usr/bin/bluetoothctl"

AGENT_PATH = "/org/musegadget/btagent"
AGENT_CAPABILITY = "DisplayYesNo"
ADAPTER_IFACE = "org.bluez.Adapter1"
AUDIO_VIDEO_MAJOR_CLASS = 0x04
MAX_CONFIRMATIONS = 3
MAX_REFUSALS = 8
BOND_POLL_S = 2
BOND_POLL_MAX_S = 20

_BDADDR_RE = re.compile(r"^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")
_DEV_PATH_RE = re.compile(r"dev_((?:[0-9A-Fa-f]{2}_){5}[0-9A-Fa-f]{2})$")
_CLASS_RE = re.compile(r"Class:\s*0x([0-9A-Fa-f]+)")


def _log(msg: str) -> None:
  """Best-effort log: a line in the pairing log file, mirrored
  to stderr (the settings UI launches this script with its
  output /dev/null'd, so the file is the durable copy)."""
  line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} bt_pair_mode: {msg}"
  print(line, file=sys.stderr)
  try:
    with open(LOG_PATH, "a") as f:
      f.write(line + "\n")
  except OSError:
    pass


def _addr_of(device_path: str) -> str:
  m = _DEV_PATH_RE.search(device_path)
  return m.group(1).replace("_", ":").upper() if m else device_path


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


def _device_info(addr: str) -> tuple:
  """(bluetooth class as int, paired as bool) for one device
  from `bluetoothctl info`; either element is None when
  unknown. Read via bluetoothctl rather than a D-Bus call so
  the agent's method handlers never make blocking D-Bus calls
  on the connection that is dispatching them."""
  try:
    out = subprocess.run([BLUETOOTHCTL, "info", addr], capture_output=True, text=True, timeout=5)
    if out.returncode != 0:
      return None, None
    cls = None
    paired = None
    for line in out.stdout.splitlines():
      m = _CLASS_RE.search(line)
      if m:
        cls = int(m.group(1), 16)
      stripped = line.strip()
      if stripped.startswith("Paired:"):
        paired = stripped.split(":", 1)[1].strip() == "yes"
    return cls, paired
  except (OSError, subprocess.SubprocessError):
    return None, None


def _is_audio_video(cls) -> bool:
  return cls is not None and ((cls >> 8) & 0x1F) == AUDIO_VIDEO_MAJOR_CLASS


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


def _trust_pinned_pairing(before: set | None) -> None:
  """Trust the pinned device when it was the device paired in
  this window (Erik, 2026-12-08: trust must be automatic --
  after the Dec 7 pairing, the car's service connections were
  rejected until Trusted was set by hand). The supervisor's
  gate auto-trusts on its poll too (btaudio's
  ensure_pinned_trusted); doing it here as well closes the
  window between the bond landing and that poll. Only the
  pinned address is ever trusted, and only when it is the one
  new device this window paired. A device already paired
  before the window (re-authorized rather than newly bonded)
  is not seen by the diff and is left to the gate poll.
  Best-effort throughout: a failure here leaves the gate's
  auto-trust to catch it."""
  try:
    if before is None:
      return
    try:
      with open(DEVICE_TXT) as f:
        pin = f.read().strip().upper()
    except OSError:
      return
    if not _BDADDR_RE.match(pin):
      return
    after = _paired_devices()
    if after is None or (after - before) != {pin}:
      return
    out = subprocess.run([BLUETOOTHCTL, "trust", pin], capture_output=True, text=True, timeout=10)
    if out.returncode == 0 and "trust succeeded" in (out.stdout or ""):
      _log(f"auto-trusted pinned device {pin} (paired in this window)")
    else:
      _log(f"auto-trust of pinned device {pin} did not take; the gate's auto-trust will retry")
  except (OSError, subprocess.SubprocessError):
    pass


# --- BlueZ agent -------------------------------------------------
# Imported inside a guard at module scope: dbus-python and
# PyGObject are present in the system python on the device
# (verified 2026-12-04: dbus 1.3.2, GLib 2.80), but a missing
# binding must fail the window closed with a logged reason,
# never crash the launcher path with an import traceback.

try:
  import dbus
  import dbus.exceptions
  import dbus.service
  from dbus.mainloop.glib import DBusGMainLoop
  from gi.repository import GLib

  class _Rejected(dbus.exceptions.DBusException):
    _dbus_error_name = "org.bluez.Error.Rejected"

  class _PairingAgent(dbus.service.Object):
    """org.bluez.Agent1 that answers for one pairing window.

    The first unpaired audio/video-class device to ask for
    confirmation (or pairing authorization) binds the window
    to itself; only that device is auto-confirmed (at most
    MAX_CONFIRMATIONS attempts, and only while it stays
    unpaired) and has its services auto-authorized. Every
    other request is rejected. Service authorization never
    binds: an already-bonded device reconnecting mid-window
    must not be able to consume the car's window."""

    def __init__(self, bus, path):
      super().__init__(bus, path)
      self._bound_device = None
      self._confirmations = 0
      self._refusals = 0

    def bound_address(self):
      return _addr_of(self._bound_device) if self._bound_device is not None else None

    def _bound_to_other(self, device) -> bool:
      return self._bound_device is not None and self._bound_device != device

    def _refuse(self, msg: str):
      self._refusals += 1
      _log(msg)
      raise _Rejected(msg)

    def _flooded(self) -> bool:
      """True once MAX_REFUSALS requests have been refused:
      from there the agent answers nothing that would need a
      bluetoothctl lookup, so in-range noise cannot keep
      spawning subprocesses."""
      return self._refusals >= MAX_REFUSALS

    @dbus.service.method("org.bluez.Agent1", in_signature="", out_signature="")
    def Release(self):
      _log("agent released by bluetoothd")

    @dbus.service.method("org.bluez.Agent1", in_signature="o", out_signature="s")
    def RequestPinCode(self, device):
      _log(f"rejected PIN-code request from {_addr_of(device)} (legacy pairing not supported)")
      raise _Rejected("PIN code entry not supported")

    @dbus.service.method("org.bluez.Agent1", in_signature="os", out_signature="")
    def DisplayPinCode(self, device, pincode):
      _log(f"display-only PIN code from {_addr_of(device)} (not confirmed)")

    @dbus.service.method("org.bluez.Agent1", in_signature="o", out_signature="u")
    def RequestPasskey(self, device):
      _log(f"rejected passkey-entry request from {_addr_of(device)} (no keyboard on the comma)")
      raise _Rejected("passkey entry not supported")

    @dbus.service.method("org.bluez.Agent1", in_signature="ouq", out_signature="")
    def DisplayPasskey(self, device, passkey, entered):
      _log(f"display-only passkey {int(passkey):06d} from {_addr_of(device)} (not confirmed)")

    @dbus.service.method("org.bluez.Agent1", in_signature="ou", out_signature="")
    def RequestConfirmation(self, device, passkey):
      addr = _addr_of(device)
      shown = f"{int(passkey):06d}"
      if self._flooded() and self._bound_device != device:
        # The flood gate applies to NEW devices only: the bound
        # device's requests are still checked and answered (the
        # paired/class/attempt-limit checks below cap it), so
        # in-range noise cannot lock the car out of its window.
        _log(f"rejected confirmation of passkey {shown} for {addr}: refusal limit reached")
        raise _Rejected("pairing window refusal limit reached")
      if self._bound_to_other(device):
        self._refuse(f"rejected confirmation of passkey {shown} for {addr}: window is bound to another device")
      if self._bound_device == device and self._confirmations >= MAX_CONFIRMATIONS:
        _log(f"rejected confirmation of passkey {shown} for {addr}: attempt limit reached")
        raise _Rejected("pairing window attempt limit reached")
      cls, paired = _device_info(addr)
      if paired:
        self._refuse(f"rejected confirmation of passkey {shown} for {addr}: device is already paired")
      if not _is_audio_video(cls):
        self._refuse(f"rejected confirmation of passkey {shown} for {addr}: class {cls!r} is not audio/video")
      # All checks passed: only now does the request bind the
      # window and consume a confirmation attempt.
      if self._bound_device is None:
        self._bound_device = device
      self._confirmations += 1
      _log(f"auto-confirmed passkey {shown} for {addr} (attempt {self._confirmations}, class 0x{cls:06x})")

    @dbus.service.method("org.bluez.Agent1", in_signature="o", out_signature="")
    def RequestAuthorization(self, device):
      addr = _addr_of(device)
      if self._bound_device == device:
        _log(f"auto-authorized pairing with {addr} (bound device)")
        return
      if self._flooded():
        _log(f"rejected authorization for {addr}: refusal limit reached")
        raise _Rejected("pairing window refusal limit reached")
      if self._bound_to_other(device):
        self._refuse(f"rejected authorization for {addr}: window is bound to another device")
      cls, paired = _device_info(addr)
      if paired:
        # A device bonded in an earlier window re-authorizing:
        # harmless, and it must not consume this window.
        _log(f"auto-authorized pairing with {addr} (already paired; window not bound)")
        return
      if not _is_audio_video(cls):
        self._refuse(f"rejected authorization for {addr}: class {cls!r} is not audio/video")
      self._bound_device = device
      _log(f"auto-authorized pairing with {addr} (window now bound to it, class 0x{cls:06x})")

    @dbus.service.method("org.bluez.Agent1", in_signature="os", out_signature="")
    def AuthorizeService(self, device, uuid):
      addr = _addr_of(device)
      if self._bound_device is not None and self._bound_device == device:
        _log(f"auto-authorized service {uuid} for {addr}")
        return
      # Logged and rejected, but NOT counted as a refusal: a
      # bonded device reconnecting mid-window can ask about
      # several service UUIDs in a row, and those must not burn
      # the refusal budget the car may still need. This handler
      # binds nothing and spawns no subprocess, so there is
      # nothing for the cap to protect here.
      _log(f"rejected service {uuid} for {addr}: not the window's bound device")
      raise _Rejected("not the pairing window's device")

    @dbus.service.method("org.bluez.Agent1", in_signature="", out_signature="")
    def Cancel(self):
      _log("pairing request cancelled by bluetoothd")

except ImportError:
  dbus = None
  GLib = None
  _PairingAgent = None


def _find_adapter_path(bus) -> str:
  """The first org.bluez.Adapter1 object path, falling back to
  the conventional hci0 path."""
  try:
    om = dbus.Interface(bus.get_object("org.bluez", "/"), "org.freedesktop.DBus.ObjectManager")
    for path, ifaces in om.GetManagedObjects().items():
      if ADAPTER_IFACE in ifaces:
        return path
  except dbus.exceptions.DBusException:
    pass
  return "/org/bluez/hci0"


def _run_window(window: int, paired_before: set | None) -> int:
  """Open the pairing window for `window` seconds. Returns the
  process exit code. The agent is registered (and made the
  default) BEFORE discoverability is enabled, the adapter
  properties are set synchronously and read back, and the
  teardown runs on every exit path; if setup itself fails, no
  window is opened at all."""
  if dbus is None or GLib is None or _PairingAgent is None:
    _log("dbus/GLib bindings unavailable in system python; not opening a pairing window")
    return 1

  state = {"torn_down": False, "finished": False, "poll_deadline": None}
  loop = GLib.MainLoop()

  try:
    DBusGMainLoop(set_as_default=True)
    bus = dbus.SystemBus()
    agent = _PairingAgent(bus, AGENT_PATH)
    manager = dbus.Interface(bus.get_object("org.bluez", "/org/bluez"), "org.bluez.AgentManager1")
    adapter = dbus.Interface(bus.get_object("org.bluez", _find_adapter_path(bus)),
                             "org.freedesktop.DBus.Properties")
  except Exception as e:  # bus down, bluetoothd down, bindings broken
    _log(f"window setup failed before registration ({e!r}); not opening a pairing window")
    return 1

  def teardown() -> None:
    if state["torn_down"]:
      return
    state["torn_down"] = True
    try:
      adapter.Set(ADAPTER_IFACE, "Discoverable", dbus.Boolean(False), timeout=5)
    except Exception as e:
      _log(f"discoverable-off failed ({e!r}); DiscoverableTimeout remains as backstop")
    try:
      adapter.Set(ADAPTER_IFACE, "Pairable", dbus.Boolean(False), timeout=5)
    except Exception as e:
      _log(f"pairable-off failed ({e!r}); PairableTimeout remains as backstop")
    try:
      manager.UnregisterAgent(AGENT_PATH, timeout=5)
    except Exception:
      pass
    try:
      agent.remove_from_connection()
    except Exception:  # the bus connection may already be gone
      pass
    _log("pairing window closed")

  def finish() -> None:
    if state["finished"]:
      return
    state["finished"] = True
    try:
      teardown()
      _pin_first_pairing(paired_before)
      _trust_pinned_pairing(paired_before)
    finally:
      loop.quit()

  def on_poll() -> bool:
    try:
      paired = _paired_devices()
      if (paired is not None and agent.bound_address() in paired) or time.monotonic() >= state["poll_deadline"]:
        finish()
        return False
      return True
    except Exception as e:
      _log(f"bond poll failed ({e!r}); closing the pairing window")
      finish()
      return False

  def on_window_end() -> bool:
    # A bond can complete a few seconds after the window's last
    # confirmation (the car finishes its side after our instant
    # auto-confirm). If the bound device has not shown up as
    # paired yet, give it a short grace period before the pin
    # snapshot so a successful pairing is not missed. During
    # the grace the agent stays registered and the adapter
    # stays pairable, but the agent still answers only the
    # bound device.
    try:
      bound = agent.bound_address()
      paired = _paired_devices()
      if bound is not None and (paired is None or bound not in paired):
        state["poll_deadline"] = time.monotonic() + BOND_POLL_MAX_S
        GLib.timeout_add_seconds(BOND_POLL_S, on_poll)
      else:
        finish()
    except Exception as e:
      _log(f"window-end handling failed ({e!r}); closing the pairing window")
      finish()
    return False

  def on_signal() -> bool:
    _log("signal received; closing the pairing window")
    finish()
    return False

  def on_watchdog() -> bool:
    # Belt and braces: if the orderly teardown somehow did not
    # end the process, exit anyway -- process death closes the
    # bus connection (bluetoothd drops the agent) and BlueZ's
    # DiscoverableTimeout reverts discoverability.
    _log("watchdog fired; exiting without orderly teardown")
    teardown()
    os._exit(1)

  try:
    try:
      manager.RegisterAgent(AGENT_PATH, AGENT_CAPABILITY, timeout=10)
      manager.RequestDefaultAgent(AGENT_PATH, timeout=10)
    except dbus.exceptions.DBusException as e:
      _log(f"agent registration failed ({e.get_dbus_name()}); not opening a pairing window")
      return 1
    _log(f"agent registered (capability {AGENT_CAPABILITY})")
    # Signal handling goes in before the window opens, so there
    # is no interval where a signal takes the default action
    # and skips teardown.
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, on_signal)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, on_signal)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGHUP, on_signal)
    pairable_timeout_set = None
    try:
      try:
        adapter.Set(ADAPTER_IFACE, "PairableTimeout", dbus.UInt32(window + BOND_POLL_MAX_S + 10), timeout=5)
        pairable_timeout_set = int(adapter.Get(ADAPTER_IFACE, "PairableTimeout", timeout=5))
      except dbus.exceptions.DBusException as e:
        # A backstop only; its absence must not cost the window.
        _log(f"could not set PairableTimeout ({e.get_dbus_name()}); continuing without that backstop")
      adapter.Set(ADAPTER_IFACE, "Pairable", dbus.Boolean(True), timeout=5)
      adapter.Set(ADAPTER_IFACE, "DiscoverableTimeout", dbus.UInt32(window), timeout=5)
      adapter.Set(ADAPTER_IFACE, "Discoverable", dbus.Boolean(True), timeout=5)
      pairable = bool(adapter.Get(ADAPTER_IFACE, "Pairable", timeout=5))
      discoverable = bool(adapter.Get(ADAPTER_IFACE, "Discoverable", timeout=5))
      timeout_set = int(adapter.Get(ADAPTER_IFACE, "DiscoverableTimeout", timeout=5))
    except dbus.exceptions.DBusException as e:
      _log(f"adapter setup failed ({e.get_dbus_name()}); closing the pairing window")
      teardown()
      return 1
    if not (pairable and discoverable):
      _log(f"adapter read-back wrong (pairable={pairable}, discoverable={discoverable}); closing the pairing window")
      teardown()
      return 1
    _log(f"pairing window open for {window}s (discoverable-timeout read back as {timeout_set}s, "
         f"pairable-timeout read back as {pairable_timeout_set})")
    GLib.timeout_add_seconds(window, on_window_end)
    GLib.timeout_add_seconds(window + 60, on_watchdog)
    loop.run()
  except KeyboardInterrupt:
    teardown()
  except Exception as e:
    _log(f"unexpected error during the pairing window ({e!r}); closing it")
    teardown()
    return 1
  return 0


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
  return _run_window(window, _paired_devices())


if __name__ == "__main__":
  sys.exit(main())
