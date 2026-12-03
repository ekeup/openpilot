"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import json
import os
import subprocess
import time

import pyray as rl

from collections.abc import Callable

from cereal import custom
from openpilot.selfdrive.ui.mici.widgets.button import BigButton, BigToggle
from openpilot.selfdrive.ui.mici.widgets.dialog import BigDialog, BigConfirmationDialog
from openpilot.selfdrive.ui.sunnypilot.mici.layouts.onboarding import SunnylinkConsentPage
from openpilot.selfdrive.ui.sunnypilot.mici.widgets.sunnylink_pairing_dialog import SunnylinkPairingDialog
from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.sunnypilot.sunnylink.api import UNREGISTERED_SUNNYLINK_DONGLE_ID
from openpilot.system.ui.lib.application import gui_app, MousePos, FontWeight
from openpilot.system.ui.lib.multilang import tr
from openpilot.system.ui.widgets import Widget
from openpilot.system.ui.widgets.label import UnifiedLabel
from openpilot.system.ui.widgets.scroller import NavScroller
from openpilot.system.version import sunnylink_consent_version, sunnylink_consent_declined

class SunnylinkInfo(Widget):
  def __init__(self):
    super().__init__()

    self.set_rect(rl.Rectangle(0, 0, 360, 180))

    header_color = rl.Color(255, 255, 255, int(255 * 0.9))
    subheader_color = rl.Color(255, 255, 255, int(255 * 0.9 * 0.65))
    max_width = int(self._rect.width - 20)
    self.device_id_header = UnifiedLabel(tr("device id"), 48, max_width=max_width, text_color=header_color,
                                         font_weight=FontWeight.DISPLAY, shimmer=True)
    self.device_id_text = UnifiedLabel(UNREGISTERED_SUNNYLINK_DONGLE_ID, 32, max_width=max_width, text_color=subheader_color,
                                       font_weight=FontWeight.ROMAN, scroll=True)

    self.sponsor_header = UnifiedLabel(tr("sponsor tier"), 48, max_width=max_width, text_color=header_color,
                                       font_weight=FontWeight.DISPLAY, shimmer=True)
    self.sponsor_text = UnifiedLabel("N/A", 32, max_width=max_width, text_color=subheader_color, font_weight=FontWeight.ROMAN)

  def _render(self, _):
    self.device_id_header.set_position(self._rect.x + 20, self._rect.y - 10)
    self.device_id_header.render()

    self.device_id_text.set_position(self._rect.x + 20, self._rect.y + 68 - 25)
    self.device_id_text.render()

    self.sponsor_header.set_position(self._rect.x + 20, self._rect.y + 114 - 30)
    self.sponsor_header.render()

    self.sponsor_text.set_position(self._rect.x + 20, self._rect.y + 161 - 25)
    self.sponsor_text.render()

DM_FACE_THRESHOLD_OPTIONS = [70, 60, 50, 40]  # percent; 70 is stock / most sensitive


class DmSensitivityBigButton(BigButton):
  # Not a sunnylink feature: this lives in the sunnylink panel only because the
  # mici settings tree has no better home for it. It writes the
  # DriverMonitorFaceThreshold param (integer percent); the driver monitoring
  # policy reads it when the monitoring process starts, so a change takes
  # effect at the next drive start. Lower percent = the camera model's face
  # confidence can dip lower before the driver counts as "not seen", which is
  # what sun glare causes.
  def __init__(self):
    # Label stays short on purpose: BigButton draws the value in whatever
    # vertical space the wrapped label leaves, and a long label ("driver
    # monitoring sensitivity", 3 lines) squeezed the value out entirely --
    # Erik saw the button with no value on device 2026-11-23.
    super().__init__(tr("driver monitoring"), "")
    self.set_enabled(lambda: not ui_state.engaged)
    self.refresh()

  @staticmethod
  def _get_pct() -> int:
    try:
      return int(ui_state.params.get("DriverMonitorFaceThreshold") or 70)
    except (TypeError, ValueError):
      return 70

  def refresh(self):
    pct = self._get_pct()
    self.set_value(str(pct) + "%" + (" (stock)" if pct == 70 else ""))

  def _handle_mouse_release(self, mouse_pos: MousePos):
    super()._handle_mouse_release(mouse_pos)
    if ui_state.engaged:
      return
    cur = self._get_pct()
    if cur in DM_FACE_THRESHOLD_OPTIONS:
      nxt = DM_FACE_THRESHOLD_OPTIONS[(DM_FACE_THRESHOLD_OPTIONS.index(cur) + 1) % len(DM_FACE_THRESHOLD_OPTIONS)]
    else:
      nxt = 70
    ui_state.params.put("DriverMonitorFaceThreshold", nxt)
    self.refresh()


CAMERA_OFFSET_OPTIONS = [0.0, 0.35, -0.35]


class CameraOffsetBigButton(BigButton):
  # sunnypilot already ships the CameraOffset param and modeld support for it
  # (sunnypilot/modeld_v2/camera_offset_helper.py shears the model input,
  # mimicking a laterally offset camera, so the car re-centers in the lane);
  # it just has no settings UI on mici. This button cycles preset values.
  # modeld re-reads the param about once a second and eases the applied
  # offset toward it, so changes take effect live on the next drive.
  def __init__(self):
    super().__init__(tr("camera offset"), "")
    # Deliberately NOT gated on engaged (unlike the other buttons here):
    # live tuning while driving is the point of this control. modeld
    # re-reads the param about once a second and eases the applied offset
    # toward it (0.9/0.1 lerp per model frame). Three stops only, at
    # Erik's request: -0.35, 0, +0.35 — the ends of the setting's designed
    # range (sunnypilot params_metadata). The earlier whole-number and
    # +/-40 cycles were far out of range and the model largely ignored
    # them (Claude code review, Nov 27, 2026).
    self.refresh()

  @staticmethod
  def _get_val() -> float:
    try:
      return float(ui_state.params.get("CameraOffset") or 0.0)
    except (TypeError, ValueError):
      return 0.0

  def refresh(self):
    val = self._get_val()
    self.set_value("0 (stock)" if val == 0.0 else f"{val:+.2f}")

  def _handle_mouse_release(self, mouse_pos: MousePos):
    super()._handle_mouse_release(mouse_pos)
    cur = self._get_val()
    idx = next((i for i, v in enumerate(CAMERA_OFFSET_OPTIONS) if abs(v - cur) < 1e-6), 0)
    nxt = CAMERA_OFFSET_OPTIONS[(idx + 1) % len(CAMERA_OFFSET_OPTIONS)]
    ui_state.params.put("CameraOffset", nxt)
    self.refresh()


INCH_M = 0.0254
LANE_POS_OPTIONS_IN = [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10,
                       -10, -9, -8, -7, -6, -5, -4, -3, -2, -1]


class LanePositionBigButton(BigButton):
  # A true lane-position offset, the steering-path counterpart to the
  # camera offset button above: controlsd reads the LanePositionOffset
  # param (metres, + = right of lane centre) and biases the model's
  # desired curvature so the car holds that offset in the lane
  # (sunnypilot/selfdrive/controls/lib/lane_position_offset.py). The param
  # stays in metres; the button speaks inches because that is how Erik
  # judges lane position. NOT gated on engaged, same as camera offset:
  # live tuning while driving is the point, and controlsd slews the
  # applied setpoint (0.03 m/s) so changes arrive gently.
  def __init__(self):
    super().__init__(tr("lane position"), "")
    self.refresh()

  @staticmethod
  def _get_inches() -> int:
    try:
      metres = float(ui_state.params.get("LanePositionOffset") or 0.0)
    except (TypeError, ValueError):
      metres = 0.0
    return int(round(metres / INCH_M))

  def refresh(self):
    inches = self._get_inches()
    if inches == 0:
      self.set_value("0 (centre)")
    elif inches > 0:
      self.set_value(f"Right {inches} in")
    else:
      self.set_value(f"Left {-inches} in")

  def _handle_mouse_release(self, mouse_pos: MousePos):
    super()._handle_mouse_release(mouse_pos)
    cur = self._get_inches()
    idx = next((i for i, v in enumerate(LANE_POS_OPTIONS_IN) if v == cur), 0)
    nxt = LANE_POS_OPTIONS_IN[(idx + 1) % len(LANE_POS_OPTIONS_IN)]
    ui_state.params.put("LanePositionOffset", nxt * INCH_M)
    self.refresh()


WAKE_SENSITIVITY_OPTIONS = ["low", "default", "high"]
WAKE_SENSITIVITY_LABELS = {"low": "Low", "default": "Normal", "high": "High"}


class MuseWakeSensitivityBigButton(BigButton):
  # The wake-word listener's sensitivity (MuseGadgetWakeSensitivity,
  # read by musegadgetwakewordd when it launches the listener; a
  # change takes effect at the next listener restart). Cycles the
  # three stops the SDK detector supports, displayed as Low /
  # Normal / High after the driver-monitoring pattern. Lives here
  # with the other Muse controls per Erik's rule that Muse
  # settings belong in the sunnylink menu (2026-12-01).
  def __init__(self):
    super().__init__(tr("wake sensitivity"), "")
    self.refresh()

  @staticmethod
  def _get_val() -> str:
    val = ui_state.params.get("MuseGadgetWakeSensitivity")
    return val if val in WAKE_SENSITIVITY_OPTIONS else "default"

  def refresh(self):
    self.set_value(WAKE_SENSITIVITY_LABELS[self._get_val()])

  def _handle_mouse_release(self, mouse_pos: MousePos):
    super()._handle_mouse_release(mouse_pos)
    cur = self._get_val()
    nxt = WAKE_SENSITIVITY_OPTIONS[(WAKE_SENSITIVITY_OPTIONS.index(cur) + 1) % len(WAKE_SENSITIVITY_OPTIONS)]
    ui_state.params.put("MuseGadgetWakeSensitivity", nxt)
    self.refresh()


MUSE_BT_DEVICE_TXT = "/data/musegadget/btaudio/device.txt"
MUSE_PAIRING_JSON = "/data/musegadget/state/pairing.json"
MUSE_STATUS_JSON = "/data/musegadget/wakeword/status.json"

import re as _re

_BDADDR_RE = _re.compile(r"^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")


def _muse_bt_pin() -> str:
  """The pinned Bluetooth audio device address from the pin file
  the supervisor's gate reads (btaudio.read_device_pin), or ""
  when unpinned (= any ready paired device may be used)."""
  try:
    with open(MUSE_BT_DEVICE_TXT) as f:
      return f.read().strip().upper()
  except OSError:
    return ""


def _muse_paired_devices():
  """Addresses of devices paired with the comma, from
  bluetoothctl, or None when the enumeration itself failed (a
  failed enumeration must not turn a valid pin into "auto").
  Press-time only: this shells out, and refresh() must stay
  cheap enough for the panel's update cadence. Entries are
  validated against the same address shape the gate accepts,
  so a malformed line can never be written as a pin (the gate
  would read it as an invalid pin and fail closed)."""
  try:
    out = subprocess.run(["bluetoothctl", "devices", "Paired"], capture_output=True, text=True, timeout=5)
    if out.returncode != 0:
      return None
    addrs = []
    for line in out.stdout.splitlines():
      parts = line.split()
      if len(parts) >= 2 and parts[0] == "Device" and _BDADDR_RE.match(parts[1]):
        addrs.append(parts[1].upper())
    return addrs
  except (OSError, subprocess.SubprocessError):
    return None


_muse_status_cache = {"at": 0.0, "data": None}


def _muse_status():
  """The supervisor's published status, shared by the status
  buttons and cached for a second (the panel refreshes often;
  the file changes rarely). None when the file is missing,
  unparseable, or older than 30 s -- a stale status reads
  "unknown", never a guessed state."""
  now = time.time()
  if now - _muse_status_cache["at"] < 1.0:
    return _muse_status_cache["data"]
  data = None
  try:
    if now - os.path.getmtime(MUSE_STATUS_JSON) < 30:
      with open(MUSE_STATUS_JSON) as f:
        parsed = json.load(f)
      if isinstance(parsed, dict):
        data = parsed
  except (OSError, ValueError):
    data = None
  _muse_status_cache["at"] = now
  _muse_status_cache["data"] = data
  return data


class MuseBtDeviceBigButton(BigButton):
  # Picker for the Bluetooth audio device Muse audio routes to:
  # cycles "auto" (any ready paired device) and each paired
  # device, writing the supervisor gate's pin file. A pinned
  # device that is not ready fails the gate closed -- Muse gets
  # silence, never the comma's hardware (Erik's routing rule).
  def __init__(self):
    super().__init__(tr("bluetooth device"), "")
    self.refresh()

  def refresh(self):
    pin = _muse_bt_pin()
    if pin and not _BDADDR_RE.match(pin):
      self.set_value("invalid pin")
    else:
      self.set_value(pin if pin else "auto (any paired)")

  def _handle_mouse_release(self, mouse_pos: MousePos):
    super()._handle_mouse_release(mouse_pos)
    paired = _muse_paired_devices()
    if paired is None:
      return  # enumeration failed; leave the pin exactly as it is
    options = [""] + paired
    cur = _muse_bt_pin()
    idx = options.index(cur) if cur in options else 0
    nxt = options[(idx + 1) % len(options)]
    try:
      os.makedirs(os.path.dirname(MUSE_BT_DEVICE_TXT), exist_ok=True)
      if nxt:
        tmp = MUSE_BT_DEVICE_TXT + ".tmp"
        with open(tmp, "w") as f:
          f.write(nxt + "\n")
        os.replace(tmp, MUSE_BT_DEVICE_TXT)
      else:
        os.unlink(MUSE_BT_DEVICE_TXT)
    except OSError:
      pass
    self.refresh()


class MuseBtConnectBigButton(BigButton):
  # Connect action for the car's Bluetooth hands-free link -- the
  # one device Muse audio may use. Pairing lives in the
  # sunnypilot settings root; this button only re-establishes the
  # link to the already-paired car from the menu, for the times
  # the car's own auto-connect does not fire (the gate then sees
  # the ready device and Muse audio comes up on its own).
  # Connecting a Bluetooth device exists solely in the comma's
  # own menus (Erik, 2026-12-03): sunnylink.ai gets the Muse
  # toggles and read-only status, never a connect action.
  # refresh() stays cheap (pin file + the supervisor's cached
  # status, same sources as the status buttons below); the
  # connect itself happens press-time only and runs detached,
  # so the UI never blocks waiting on the car's answer. There
  # is deliberately no no-pin connect path: connecting an
  # arbitrary paired device would feed the gate's "auto" mode
  # and contradict car-first pinning -- with no pin, the press
  # does nothing and choosing a device is the picker's job.
  def __init__(self):
    super().__init__(tr("car bluetooth"), "")
    # Monotonic, never wall time: the comma's clock steps when
    # GPS/NTP sets it, and a backward step would stick both the
    # debounce and the "connecting..." state for the step's size.
    self._last_press = float("-inf")
    self._proc = None
    self._proc_started = 0.0
    self.refresh()

  def refresh(self):
    pin = _muse_bt_pin()
    if pin and not _BDADDR_RE.match(pin):
      self.set_value("invalid pin")
      return
    if not pin:
      self.set_value("no device pinned")
      return
    status = _muse_status()
    if status is None:
      self.set_value("unknown")
    elif not status.get("bt_mode"):
      self.set_value("bt audio off")
    elif (status.get("bt_device") or "").upper() == pin:
      self.set_value("connected")
    elif time.monotonic() - self._last_press < 25 and not (self._proc is not None and self._proc.poll() not in (None, 0)):
      # Longer than the press debounce: the supervisor's next
      # gate poll plus a throttled status publish can take a
      # while to catch up with a connect that already worked.
      # A connect child that already exited non-zero (car
      # absent, radio off) ends the claim at once instead of
      # showing "connecting..." for the full window.
      self.set_value("connecting...")
    else:
      self.set_value("not connected")

  def _handle_mouse_release(self, mouse_pos: MousePos):
    super()._handle_mouse_release(mouse_pos)
    target = _muse_bt_pin()
    if not target or not _BDADDR_RE.match(target):
      return  # no pin, or an invalid one: never connect on a guess
    if self._proc is not None and self._proc.poll() is None:
      if time.monotonic() - self._proc_started < 60:
        return  # a connect to an absent car can outlive the debounce; don't stack another
      self._proc.kill()  # a connect hanging past a minute is wedged; clear it for this press
      self._proc.poll()
    now = time.monotonic()
    if now - self._last_press < 10:
      return  # one connect attempt at a time; bluetoothctl stacks otherwise
    try:
      self._proc = subprocess.Popen(["/usr/bin/bluetoothctl", "connect", target],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    start_new_session=True)
    except OSError:
      return  # nothing launched: no press timestamp, no "connecting..." claim
    self._last_press = now
    self._proc_started = now
    self.refresh()


class MuseStatusBigButton(BigButton):
  # Read-only status line (Erik's confirmed Muse section spec):
  # kind is "pairing" (the gadget's pairing.json exists -- its
  # CONTENTS hold tokens and are never read here), "listener"
  # (armed or not), or "bt" (the connected Bluetooth audio
  # device, or the no-device silence state). Live state comes
  # from the status file musegadgetwakewordd publishes; a stale
  # or missing file reads "unknown", never a guessed state.
  def __init__(self, kind: str):
    self._kind = kind
    label = {"pairing": tr("gadget pairing"), "listener": tr("listener"), "bt": tr("bt audio")}[kind]
    super().__init__(label, "")
    self.set_enabled(False)
    self.refresh()

  def refresh(self):
    if self._kind == "pairing":
      self.set_value("paired" if os.path.exists(MUSE_PAIRING_JSON) else "not paired")
      return
    status = _muse_status()
    if status is None:
      self.set_value("unknown")
      return
    if self._kind == "listener":
      # listener_state (published by musegadgetwakewordd since the
      # mic-trigger build) distinguishes the detector's states:
      # in Bluetooth mode the detector only arms with a ready
      # hands-free device, and "waiting" says so honestly instead
      # of reading "off". Older status files have no such key and
      # fall back to the running flag.
      state = status.get("listener_state")
      if state == "waiting":
        self.set_value("waiting for bluetooth device")
      elif state == "starting":
        self.set_value("starting")
      elif state == "in-call":
        self.set_value("in call")
      elif state == "latched":
        self.set_value("disarmed (latched)")
      elif state == "fault":
        self.set_value("disarmed (audio fault)")
      elif state in ("armed", "off"):
        self.set_value(state)
      else:
        self.set_value("armed" if status.get("listener_running") else "off")
    else:
      if not status.get("bt_mode"):
        self.set_value("off")
      elif status.get("bt_device"):
        self.set_value(status["bt_device"])
      else:
        self.set_value("no device - silent")


class SunnylinkLayoutMici(NavScroller):
  def __init__(self, back_callback: Callable):
    super().__init__()
    self.set_back_callback(back_callback)
    self._restore_in_progress = False
    self._backup_in_progress = False
    self._sunnylink_enabled = ui_state.params.get("SunnylinkEnabled")

    self._sunnylink_info = SunnylinkInfo()

    self._sunnylink_toggle = BigToggle(text=tr("enable sunnylink"),
                                       initial_state=self._sunnylink_enabled,
                                       toggle_callback=self._sunnylink_toggle_callback)
    self._sunnylink_sponsor_button = SunnylinkPairBigButton(sponsor_pairing=False)
    self._sunnylink_pair_button = SunnylinkPairBigButton(sponsor_pairing=True)
    self._backup_btn = BigButton(tr("backup settings"), "")
    self._backup_btn.set_click_callback(lambda: self._handle_backup_restore_btn(restore=False))
    self._restore_btn = BigButton(tr("restore settings"), "")
    self._restore_btn.set_click_callback(lambda: self._handle_backup_restore_btn(restore=True))
    self._sunnylink_uploader_toggle = BigToggle(text=tr("sunnylink uploader"), initial_state=False,
                                                toggle_callback=self._sunnylink_uploader_callback)
    self._dm_sensitivity_btn = DmSensitivityBigButton()
    self._camera_offset_btn = CameraOffsetBigButton()
    self._lane_pos_btn = LanePositionBigButton()
    # Muse controls (Erik, 2026-12-01: Muse settings live in the
    # sunnylink menu). Deliberately NOT gated on sunnylink being
    # enabled, same as the driver-monitoring button above: the
    # Muse gadget has nothing to do with the sunnylink service.
    self._muse_gadget_toggle = BigToggle(text=tr("muse gadget"),
                                         initial_state=bool(ui_state.params.get("MuseGadgetEnabled")),
                                         toggle_callback=self._muse_gadget_toggle_callback)
    self._muse_wake_toggle = BigToggle(text=tr("muse wake word"),
                                       initial_state=bool(ui_state.params.get("MuseGadgetWakeWordEnabled")),
                                       toggle_callback=self._muse_wake_toggle_callback)
    self._muse_bt_audio_toggle = BigToggle(text=tr("muse bluetooth audio"),
                                           initial_state=bool(ui_state.params.get("MuseGadgetBtAudioEnabled")),
                                           toggle_callback=self._muse_bt_audio_toggle_callback)
    self._muse_wake_sensitivity_btn = MuseWakeSensitivityBigButton()
    self._muse_bt_device_btn = MuseBtDeviceBigButton()
    self._muse_bt_connect_btn = MuseBtConnectBigButton()
    self._muse_pairing_status = MuseStatusBigButton("pairing")
    self._muse_listener_status = MuseStatusBigButton("listener")
    self._muse_bt_status = MuseStatusBigButton("bt")

    self._scroller.add_widgets([
      self._sunnylink_info,
      self._sunnylink_toggle,
      self._dm_sensitivity_btn,
      self._camera_offset_btn,
      self._lane_pos_btn,
      self._muse_gadget_toggle,
      self._muse_wake_toggle,
      self._muse_bt_audio_toggle,
      self._muse_wake_sensitivity_btn,
      self._muse_bt_device_btn,
      self._muse_bt_connect_btn,
      self._muse_pairing_status,
      self._muse_listener_status,
      self._muse_bt_status,
      self._sunnylink_sponsor_button,
      self._sunnylink_pair_button,
      self._backup_btn,
      self._restore_btn,
      self._sunnylink_uploader_toggle
    ])

  def _update_state(self):
    super()._update_state()
    self._sunnylink_enabled = ui_state.params.get("SunnylinkEnabled")
    self._sunnylink_toggle.set_checked(self._sunnylink_enabled)
    self._sunnylink_pair_button.set_visible(self._sunnylink_enabled)
    self._sunnylink_sponsor_button.set_visible(self._sunnylink_enabled)
    self._backup_btn.set_visible(self._sunnylink_enabled)
    self._restore_btn.set_visible(self._sunnylink_enabled)
    self._sunnylink_uploader_toggle.set_visible(self._sunnylink_enabled)
    # deliberately not gated on sunnylink being enabled: driver monitoring
    # sensitivity has nothing to do with the sunnylink service
    self._dm_sensitivity_btn.refresh()
    self._camera_offset_btn.refresh()
    self._lane_pos_btn.refresh()
    # same reasoning for the Muse controls: always visible, state
    # re-read from the params so SSH-side changes show up here too
    self._muse_gadget_toggle.set_checked(bool(ui_state.params.get("MuseGadgetEnabled")))
    self._muse_wake_toggle.set_checked(bool(ui_state.params.get("MuseGadgetWakeWordEnabled")))
    self._muse_bt_audio_toggle.set_checked(bool(ui_state.params.get("MuseGadgetBtAudioEnabled")))
    self._muse_wake_sensitivity_btn.refresh()
    self._muse_bt_device_btn.refresh()
    self._muse_bt_connect_btn.refresh()
    self._muse_pairing_status.refresh()
    self._muse_listener_status.refresh()
    self._muse_bt_status.refresh()
    self.handle_backup_restore_progress()

    self._sunnylink_info.device_id_text.set_text(ui_state.params.get("SunnylinkDongleId") or UNREGISTERED_SUNNYLINK_DONGLE_ID)
    self._sunnylink_info.sponsor_text.set_text(ui_state.sunnylink_state.get_sponsor_tier().name.lower() or "N/A")
    self._sunnylink_info.set_visible(self._sunnylink_enabled)

    if ui_state.sunnylink_state.is_sponsor():
      self._sunnylink_sponsor_button.set_text(tr("thanks"))
      self._sunnylink_sponsor_button.set_value(ui_state.sunnylink_state.get_sponsor_tier().name.lower())
      self._sunnylink_sponsor_button.set_enabled(False)
    else:
      self._sunnylink_sponsor_button.set_text(tr("sponsor"))
      self._sunnylink_sponsor_button.set_value("")

    if ui_state.sunnylink_state.is_paired():
      self._sunnylink_pair_button.set_text(tr("paired"))
    else:
      self._sunnylink_pair_button.set_text(tr("pair"))

  def show_event(self):
    super().show_event()
    ui_state.update_params()
    ui_state.sunnylink_state.set_settings_open(True)

  def hide_event(self):
    super().hide_event()
    ui_state.sunnylink_state.set_settings_open(False)

  @staticmethod
  def _sunnylink_toggle_callback(state: bool):
    sl_consent: bool = ui_state.params.get("CompletedSunnylinkConsentVersion") == sunnylink_consent_version
    sl_enabled: bool = ui_state.params.get("SunnylinkEnabled")

    def sl_terms_accepted():
      ui_state.params.put("CompletedSunnylinkConsentVersion", sunnylink_consent_version)
      ui_state.params.put_bool("SunnylinkEnabled", True)
      gui_app.pop_widget()

    def sl_terms_declined():
      ui_state.params.put("CompletedSunnylinkConsentVersion", sunnylink_consent_declined)
      ui_state.params.put_bool("SunnylinkEnabled", False)
      gui_app.pop_widget()

    if state and not sl_consent and not sl_enabled:
      sl_terms_dlg = SunnylinkConsentPage(on_accept=sl_terms_accepted, on_decline=sl_terms_declined)
      gui_app.push_widget(sl_terms_dlg)
    else:
      ui_state.params.put_bool("SunnylinkEnabled", state)

    ui_state.update_params()

  @staticmethod
  def _sunnylink_uploader_callback(state: bool):
    ui_state.params.put_bool("EnableSunnylinkUploader", state)

  @staticmethod
  def _muse_gadget_toggle_callback(state: bool):
    ui_state.params.put_bool("MuseGadgetEnabled", state)

  @staticmethod
  def _muse_wake_toggle_callback(state: bool):
    ui_state.params.put_bool("MuseGadgetWakeWordEnabled", state)

  @staticmethod
  def _muse_bt_audio_toggle_callback(state: bool):
    ui_state.params.put_bool("MuseGadgetBtAudioEnabled", state)

  def _handle_backup_restore_btn(self, restore: bool = False):
    lbl = tr("slide to restore") if restore else tr("slide to backup")
    icon = gui_app.texture("icons_mici/settings/device/update.png", 64, 64)
    dlg = BigConfirmationDialog(lbl, icon, confirm_callback=self._restore_handler if restore else self._backup_handler)
    gui_app.push_widget(dlg)

  def _backup_handler(self):
    self._backup_in_progress = True
    self._backup_btn.set_enabled(False)
    ui_state.params.put_bool("BackupManager_CreateBackup", True)

  def _restore_handler(self):
    self._restore_in_progress = True
    self._restore_btn.set_enabled(False)
    ui_state.params.put("BackupManager_RestoreVersion", "latest")

  def handle_backup_restore_progress(self):
    sunnylink_backup_manager = ui_state.sm["backupManagerSP"]

    backup_status = sunnylink_backup_manager.backupStatus
    restore_status = sunnylink_backup_manager.restoreStatus
    backup_progress = sunnylink_backup_manager.backupProgress
    restore_progress = sunnylink_backup_manager.restoreProgress

    if self._backup_in_progress:
      self._restore_btn.set_enabled(False)
      self._backup_btn.set_enabled(False)

      if backup_status == custom.BackupManagerSP.Status.inProgress:
        self._backup_in_progress = True
        self._backup_btn.set_text(tr("backing up"))
        text = tr(f"{backup_progress}%")
        self._backup_btn.set_value(text)

      elif backup_status == custom.BackupManagerSP.Status.failed:
        self._backup_in_progress = False
        self._backup_btn.set_enabled(not ui_state.is_onroad())
        self._backup_btn.set_text(tr("backup"))
        self._backup_btn.set_value(tr("failed"))

      elif (backup_status == custom.BackupManagerSP.Status.completed or
            (backup_status == custom.BackupManagerSP.Status.idle and backup_progress == 100.0)):
        self._backup_in_progress = False
        gui_app.push_widget(BigDialog(title=tr("settings backed up"), description=""))
        self._backup_btn.set_enabled(not ui_state.is_onroad())

    elif self._restore_in_progress:
      self._restore_btn.set_enabled(False)
      self._backup_btn.set_enabled(False)

      if restore_status == custom.BackupManagerSP.Status.inProgress:
        self._restore_in_progress = True
        self._restore_btn.set_text(tr("restoring"))
        text = tr(f"{restore_progress}%")
        self._restore_btn.set_value(text)

      elif restore_status == custom.BackupManagerSP.Status.failed:
        self._restore_in_progress = False
        self._restore_btn.set_enabled(not ui_state.is_onroad())
        self._restore_btn.set_text(tr("restore"))
        self._restore_btn.set_value(tr("failed"))
        gui_app.push_widget(BigDialog(title=tr("unable to restore"), description="try again later."))

      elif (restore_status == custom.BackupManagerSP.Status.completed or
            (restore_status == custom.BackupManagerSP.Status.idle and restore_progress == 100.0)):
        self._restore_in_progress = False
        gui_app.push_widget(BigConfirmationDialog(
          title="slide to restart", icon=gui_app.texture("icons_mici/settings/device/reboot.png", 64, 64),
          confirm_callback=lambda: gui_app.request_close()))

    else:
      can_enable = self._sunnylink_enabled and not ui_state.is_onroad()
      self._backup_btn.set_enabled(can_enable)
      self._backup_btn.set_text(tr("backup settings"))
      self._backup_btn.set_value("")
      self._restore_btn.set_enabled(can_enable)
      self._restore_btn.set_text(tr("restore settings"))
      self._restore_btn.set_value("")


class SunnylinkPairBigButton(BigButton):
  def __init__(self, sponsor_pairing: bool = False):
    self.sponsor_pairing = sponsor_pairing
    super().__init__("")

  def _update_state(self):
    super()._update_state()

  def _handle_mouse_release(self, mouse_pos: MousePos):
    super()._handle_mouse_release(mouse_pos)

    network_type = ui_state.sm["deviceState"].networkType

    dlg: BigDialog | SunnylinkPairingDialog | None = None

    if network_type == 0:
      dlg = BigDialog(tr("no internet"), tr("please connect to WiFi & try again"))
    elif UNREGISTERED_SUNNYLINK_DONGLE_ID == (ui_state.params.get("SunnylinkDongleId") or UNREGISTERED_SUNNYLINK_DONGLE_ID):
      dlg = BigDialog(tr("sunnylink dongle id not found"), tr("please reboot & try again"))
    elif self.sponsor_pairing:
      dlg = SunnylinkPairingDialog(sponsor_pairing=True)
    elif not self.sponsor_pairing:
      dlg = SunnylinkPairingDialog(sponsor_pairing=False)
    if dlg:
      gui_app.push_widget(dlg)
