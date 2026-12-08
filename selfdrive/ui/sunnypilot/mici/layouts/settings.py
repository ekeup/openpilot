"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import json
import os
import re
import subprocess
import time

from openpilot.common.basedir import BASEDIR
from openpilot.selfdrive.ui.mici.layouts.settings import settings as OP
from openpilot.selfdrive.ui.mici.layouts.settings.settings import SettingsBigButton
from openpilot.selfdrive.ui.mici.layouts.settings.device import DeviceLayoutMici
from openpilot.selfdrive.ui.mici.widgets.button import BigCircleButton
from openpilot.selfdrive.ui.mici.widgets.dialog import BigConfirmationDialog, BigDialog
from openpilot.selfdrive.ui.sunnypilot.mici.layouts.sunnylink import SunnylinkLayoutMici
from openpilot.selfdrive.ui.sunnypilot.mici.layouts.models import ModelsLayoutMici
from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.system.ui.lib.application import gui_app, MousePos
from openpilot.system.ui.lib.multilang import tr

BT_PAIR_MODE_SCRIPT = os.path.join(BASEDIR, "system/musegadget/bt_pair_mode.py")

BT_DEVICE_TXT = "/data/musegadget/btaudio/device.txt"
BT_USER_OFF_TXT = "/data/musegadget/btaudio/user_off"
MUSE_STATUS_JSON = "/data/musegadget/wakeword/status.json"

_BDADDR_RE = re.compile(r"^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")

ICON_SIZE = 70
BIG_ICON_SIZE = 110


def _bt_pin() -> str:
  """The pinned Bluetooth audio device address from the pin
  file the supervisor's gate reads (btaudio.read_device_pin),
  or "" when unpinned."""
  try:
    with open(BT_DEVICE_TXT) as f:
      return f.read().strip().upper()
  except OSError:
    return ""


_bt_status_cache = {"at": 0.0, "data": None}


def _bt_status():
  """The supervisor's published status, cached for a second
  (this panel refreshes often; the file changes rarely). None
  when the file is missing, unparseable, or older than 30 s --
  a stale status reads "unknown", never a guessed state. Same
  rules as the sunnylink menu's reader."""
  now = time.time()
  if now - _bt_status_cache["at"] < 1.0:
    return _bt_status_cache["data"]
  data = None
  try:
    if now - os.path.getmtime(MUSE_STATUS_JSON) < 30:
      with open(MUSE_STATUS_JSON) as f:
        parsed = json.load(f)
      if isinstance(parsed, dict):
        data = parsed
  except (OSError, ValueError):
    data = None
  _bt_status_cache["at"] = now
  _bt_status_cache["data"] = data
  return data


def _bt_link_connected(addr: str):
  """The device's Connected state from a FRESH
  `bluetoothctl info` read, or None when the read fails.
  Press-time only: this shells out, and refresh() must stay
  cheap. None means "unknown" -- the toggle never acts on a
  guess."""
  try:
    out = subprocess.run(["/usr/bin/bluetoothctl", "info", addr], capture_output=True, text=True, timeout=5)
    if out.returncode != 0:
      return None
    for line in out.stdout.splitlines():
      stripped = line.strip()
      if stripped.startswith("Connected:"):
        return stripped.split(":", 1)[1].strip() == "yes"
    return None
  except (OSError, subprocess.SubprocessError):
    return None


def _bt_write_user_off() -> None:
  """Set the supervisor's user-off flag atomically (tmp +
  replace, the pin file's pattern)."""
  os.makedirs(os.path.dirname(BT_USER_OFF_TXT), exist_ok=True)
  tmp = BT_USER_OFF_TXT + ".tmp"
  with open(tmp, "w") as f:
    f.write("off\n")
  os.replace(tmp, BT_USER_OFF_TXT)


def _bt_clear_user_off() -> None:
  try:
    os.unlink(BT_USER_OFF_TXT)
  except OSError:
    pass


class CarBluetoothBigButton(SettingsBigButton):
  # Toggle for the car's Bluetooth hands-free link -- the one
  # device Muse audio may use. Moved here from the sunnylink
  # Muse section (Erik, 2026-12-08): Settings is where he
  # reaches for it. And it is a toggle now: a press disconnects
  # the link when it is up and reconnects it when it is down.
  #
  # The label is the link's REAL state: the supervisor
  # publishes bt_connected from its own `bluetoothctl info`
  # reads (musegadgetwakewordd), not the gate's readiness --
  # the old button derived "connected" from the gate's device
  # and could say "not connected" while the car was linked.
  # refresh() stays cheap (pin file + the cached status file);
  # a press decides from a FRESH info read, never the cached
  # label, and runs detached, so the UI never blocks waiting
  # on the car's answer.
  #
  # Disconnect sets the user-off flag first: while it stands,
  # the supervisor treats the car's absence as the expected
  # state (no gate, no fault escalation, Muse audio silent)
  # and only this button's connect press clears it. The flag
  # is a file, so "off" survives reboots. Connect clears the
  # flag first, so the gate can pass as the link comes up.
  #
  # There is deliberately no no-pin path: connecting an
  # arbitrary paired device would feed the gate's "auto" mode
  # and contradict car-first pinning -- with no pin (or an
  # invalid one) the press does nothing, and choosing a
  # device is the sunnylink picker's job. Pairing is the
  # "pair bluetooth" button below; this button never pairs
  # and never touches any device but the pinned one.
  def __init__(self):
    super().__init__(tr("car bluetooth"), "", gui_app.texture("icons_mici/settings/comma_icon.png", 55, 55))
    # Monotonic, never wall time: the comma's clock steps when
    # GPS/NTP sets it, and a backward step would stick both the
    # debounce and the pending state for the step's size.
    self._last_press = float("-inf")
    self._proc = None
    self._proc_started = 0.0
    self._op = None  # "connect" | "disconnect" | None
    self.refresh()

  def _op_failed(self) -> bool:
    return self._proc is not None and self._proc.poll() not in (None, 0)

  def _status_connected(self, status, pin: str):
    """(connected, user_off) from a status dict. The user-off
    flag file is the source of truth (this button writes it;
    the supervisor republishes it as bt_user_off), so it is
    read directly and can never lag a press. The connected
    fallback covers an older supervisor that publishes only
    the gate's device: that reads as connected when it is
    the pin."""
    user_off = os.path.exists(BT_USER_OFF_TXT)
    if status is None:
      return None, user_off
    user_off = user_off or bool(status.get("bt_user_off"))
    connected = status.get("bt_connected")
    if connected is None:
      connected = (status.get("bt_device") or "").upper() == pin
    return connected, user_off

  def _op_done(self, status, pin: str) -> bool:
    """Whether the published state already shows what the
    in-flight press was aiming for -- the pending claim ends
    there instead of running out its window."""
    connected, user_off = self._status_connected(status, pin)
    if self._op == "connect":
      return bool(connected) and not user_off
    if self._op == "disconnect":
      return user_off or connected is False
    return True

  def refresh(self):
    pin = _bt_pin()
    if pin and not _BDADDR_RE.match(pin):
      self.set_value("invalid pin")
      return
    if not pin:
      self.set_value("no device pinned")
      return
    status = _bt_status()
    if self._op is not None:
      if self._op_done(status, pin):
        self._op = None
      elif time.monotonic() - self._last_press < 25 and not self._op_failed():
        # Longer than the press debounce: the supervisor's
        # next gate poll plus a throttled status publish can
        # take a while to catch up with a change that already
        # happened. An op that already exited non-zero (car
        # absent, radio off) ends the claim at once instead
        # of showing a pending state for the full window.
        self.set_value("disconnecting..." if self._op == "disconnect" else "connecting...")
        return
    if status is None:
      self.set_value("unknown")
      return
    if not status.get("bt_mode"):
      self.set_value("bt audio off")
      return
    connected, user_off = self._status_connected(status, pin)
    if user_off:
      self.set_value("off")
    else:
      self.set_value("connected" if connected else "not connected")

  def _handle_mouse_release(self, mouse_pos: MousePos):
    super()._handle_mouse_release(mouse_pos)
    target = _bt_pin()
    if not target or not _BDADDR_RE.match(target):
      return  # no pin, or an invalid one: never toggle on a guess
    if self._proc is not None and self._proc.poll() is None:
      if time.monotonic() - self._proc_started < 60:
        return  # an op to an absent car can outlive the debounce; don't stack another
      self._proc.kill()  # an op hanging past a minute is wedged; clear it for this press
      self._proc.poll()
    now = time.monotonic()
    if now - self._last_press < 10:
      return  # one op at a time; bluetoothctl stacks otherwise
    connected = _bt_link_connected(target)
    if connected is None:
      return  # state unreadable: never toggle on a guess
    was_off = os.path.exists(BT_USER_OFF_TXT)
    try:
      if connected:
        _bt_write_user_off()
        self._proc = subprocess.Popen(["/usr/bin/bluetoothctl", "disconnect", target],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                      start_new_session=True)
        self._op = "disconnect"
      else:
        _bt_clear_user_off()
        self._proc = subprocess.Popen(["/usr/bin/bluetoothctl", "connect", target],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                      start_new_session=True)
        self._op = "connect"
    except OSError:
      # Nothing launched: restore the flag to its pre-press
      # state and make no pending claim.
      if was_off:
        try:
          _bt_write_user_off()
        except OSError:
          pass
      else:
        _bt_clear_user_off()
      self._op = None
      return
    self._last_press = now
    self._proc_started = now
    self.refresh()


class SettingsLayoutSP(OP.SettingsLayout):
  def __init__(self):
    OP.SettingsLayout.__init__(self)

    device_panel = DeviceLayoutMici()
    self._scroller._items[2].set_click_callback(lambda: gui_app.push_widget(device_panel))

    self.icon_offroad_enable = gui_app.texture("../../sunnypilot/selfdrive/assets/icons_mici/always_offroad.png", BIG_ICON_SIZE,
                                               BIG_ICON_SIZE)
    self.icon_offroad_disable = gui_app.texture("../../sunnypilot/selfdrive/assets/icons_mici/disable_offroad.png", BIG_ICON_SIZE,
                                                BIG_ICON_SIZE)
    self.icon_offroad_slider = gui_app.texture("icons_mici/settings/device/lkas.png", BIG_ICON_SIZE, BIG_ICON_SIZE)

    sunnylink_panel = SunnylinkLayoutMici(back_callback=gui_app.pop_widget)
    sunnylink_btn = SettingsBigButton(tr("sunnylink"), "", gui_app.texture("icons_mici/settings/developer/ssh.png", 55, 55))
    sunnylink_btn.set_click_callback(lambda: gui_app.push_widget(sunnylink_panel))

    models_panel = ModelsLayoutMici(back_callback=gui_app.pop_widget)
    models_btn = SettingsBigButton(tr("models"), "", gui_app.texture("../../sunnypilot/selfdrive/assets/offroad/icon_models.png", ICON_SIZE, ICON_SIZE))
    models_btn.set_click_callback(lambda: gui_app.push_widget(models_panel))

    # The car-bluetooth link toggle (connect/disconnect for
    # the pinned car). Erik's placement (2026-12-08): third
    # entry in this panel, right after sunnylink -- Settings
    # is where he reaches for it. The class carries its own
    # comment.
    car_bt_btn = CarBluetoothBigButton()
    self._car_bt_btn = car_bt_btn

    # Pair an external Bluetooth device (the car head unit first,
    # headsets later). Erik's placement (2026-12-01): this button
    # lives here in the sunnypilot settings section, NOT in the
    # sunnylink menu with the other Muse controls.
    pair_bt_btn = SettingsBigButton(tr("pair bluetooth"), "", gui_app.texture("icons_mici/settings/comma_icon.png", 55, 55))
    pair_bt_btn.set_click_callback(self._handle_pair_bluetooth)
    self._pair_bt_btn = pair_bt_btn

    # onroad: enable button sits at the front (left of toggles)
    self._enable_offroad_btn_onroad = BigCircleButton(self.icon_offroad_enable, red=True)
    self._enable_offroad_btn_onroad.set_click_callback(lambda: self._handle_always_offroad(True))
    self._enable_offroad_btn_onroad.set_visible(lambda: ui_state.started and not ui_state.always_offroad)

    # offroad: enable button sits at the end (right of developer)
    self._enable_offroad_btn_offroad = BigCircleButton(self.icon_offroad_enable, red=True)
    self._enable_offroad_btn_offroad.set_click_callback(lambda: self._handle_always_offroad(True))
    self._enable_offroad_btn_offroad.set_visible(lambda: not ui_state.started and not ui_state.always_offroad)

    self._disable_offroad_btn = BigCircleButton(self.icon_offroad_disable, red=False)
    self._disable_offroad_btn.set_click_callback(lambda: self._handle_always_offroad(False))
    self._disable_offroad_btn.set_visible(lambda: ui_state.always_offroad)

    items = self._scroller._items.copy()

    items.insert(1, sunnylink_btn)
    items.insert(2, car_bt_btn)
    items.insert(3, models_btn)
    items.insert(4, pair_bt_btn)

    # front slots (only one ever visible at a time): exit-always-offroad, then enable-onroad
    items.insert(0, self._enable_offroad_btn_onroad)
    items.insert(0, self._disable_offroad_btn)
    # end slot: enable-offroad (right of developer)
    items.append(self._enable_offroad_btn_offroad)

    self._scroller._items.clear()
    for item in items:
      self._scroller.add_widget(item)

  def _update_state(self):
    super()._update_state()
    self._car_bt_btn.refresh()

  def _handle_pair_bluetooth(self):
    icon = gui_app.texture("icons_mici/settings/comma_icon.png", 64, 64)

    def _start_pairing():
      if not os.path.isfile(BT_PAIR_MODE_SCRIPT):
        gui_app.push_widget(BigDialog(tr("pairing unavailable"), tr("bluetooth pairing helper not found")))
        return
      try:
        subprocess.Popen(["/usr/bin/python3", BT_PAIR_MODE_SCRIPT],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
        gui_app.push_widget(BigDialog(tr("pairing mode on"), tr("discoverable for 2 minutes - add the comma from the other device")))
      except OSError:
        gui_app.push_widget(BigDialog(tr("pairing unavailable"), tr("bluetooth pairing helper not found")))

    dlg = BigConfirmationDialog(tr("slide to pair bluetooth"), icon, confirm_callback=_start_pairing)
    gui_app.push_widget(dlg)

  def _handle_always_offroad(self, enable: bool):

    def _set_offroad_status(status: bool):
      if not ui_state.engaged:
        ui_state.params.put_bool("OffroadMode", status)
        ui_state.always_offroad = status

    if not enable:
      dlg = BigConfirmationDialog(tr("slide to exit always offroad"), self.icon_offroad_slider, red=False,
                                  confirm_callback=lambda: _set_offroad_status(False))
    else:
      if ui_state.engaged:
        gui_app.push_widget(BigDialog(tr("disengage to enable always offroad"), "", ))
        return

      dlg = BigConfirmationDialog(tr("slide to force offroad"), self.icon_offroad_slider, red=True,
                                  confirm_callback=lambda: _set_offroad_status(True))
    gui_app.push_widget(dlg)
