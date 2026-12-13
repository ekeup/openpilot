"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import json
import os
import subprocess
import time

from openpilot.common.basedir import BASEDIR
from openpilot.system.musegadget import btaudio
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

MUSE_STATUS_JSON = "/data/musegadget/wakeword/status.json"

ICON_SIZE = 70
BIG_ICON_SIZE = 110


_bt_pin_cache = {"at": 0.0, "state": "absent", "addr": None}


def _bt_pin():
  """(state, address) from btaudio.read_device_pin -- the
  pin file's single reader, so this panel validates exactly
  what the supervisor's gate validates. Cached for a second:
  refresh() runs on the panel's update cadence, and the pin
  changes only from the sunnylink picker."""
  now = time.monotonic()
  if now - _bt_pin_cache["at"] < 1.0:
    return _bt_pin_cache["state"], _bt_pin_cache["addr"]
  state, addr = btaudio.read_device_pin()
  _bt_pin_cache.update(at=now, state=state, addr=addr)
  return state, addr


_bt_status_cache = {"at": 0.0, "data": None, "mtime": 0.0}


def _bt_status():
  """The supervisor's published status, cached for a second
  (this panel refreshes often; the file changes rarely). None
  when the file is missing, unparseable, or older than 30 s --
  a stale status reads "unknown", never a guessed state. Same
  rules as the sunnylink menu's reader. The file's mtime rides
  along in the cache: the toggle's pending claim completes
  only on a status published after its press."""
  now = time.time()
  if now - _bt_status_cache["at"] < 1.0:
    return _bt_status_cache["data"]
  data = None
  mtime = 0.0
  try:
    mtime = os.path.getmtime(MUSE_STATUS_JSON)
    if now - mtime < 30:
      with open(MUSE_STATUS_JSON) as f:
        parsed = json.load(f)
      if isinstance(parsed, dict):
        data = parsed
  except (OSError, ValueError):
    data = None
  _bt_status_cache["at"] = now
  _bt_status_cache["data"] = data
  _bt_status_cache["mtime"] = mtime
  return data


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
  # The flag leads the press decision: a press while it
  # stands always means "back on" -- if the car re-linked
  # itself in the meantime, the label says "connected (muse
  # off)" rather than "off", and the press just clears the
  # flag.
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
    # Wall time of the press, compared against the status
    # file's mtime: a claim completes only on a status the
    # supervisor published after the press (see _op_done).
    self._press_wall = 0.0
    self.refresh()

  def _get_label_font_size(self):
    # SettingsBigButton's 64 wraps "car bluetooth" onto two
    # lines in the 402x180 button, leaving under one line of
    # room for the 36pt status value below it -- Erik saw
    # the name only, no status (2026-12-13). 48 (BigButton's
    # own default, and the wifi button's size) keeps the
    # name on one line and leaves room for even the longest
    # status ("not connected (bt audio off)") to wrap onto
    # two lines beneath it.
    return 48

  def _op_failed(self) -> bool:
    return self._proc is not None and self._proc.poll() not in (None, 0)

  def _status_connected(self, status, pin: str):
    """(connected, user_off). user_off is the flag file's
    state, read through btaudio -- the file is the source of
    truth this button writes, and the supervisor's
    republished copy only lags it, so the status value is
    never consulted for it. connected is the supervisor's
    bt_connected when the key is present: a published null
    means its info read failed, which is UNKNOWN, not
    not-connected. The bt_device fallback applies only when
    the key is absent entirely (an older supervisor): that
    reads as connected when the gate's device is the pin."""
    user_off = btaudio.user_off()
    if status is None:
      return None, user_off
    if "bt_connected" in status:
      connected = status["bt_connected"]
    else:
      connected = (status.get("bt_device") or "").upper() == pin
    return connected, user_off

  def _op_done(self, status, pin: str) -> bool:
    """Whether the published state already shows what the
    in-flight press was aiming for -- the pending claim ends
    there instead of running out its window. Only a status
    published AFTER the press counts: an older file can still
    show the pre-press state (the supervisor publishes on a
    throttle), and completing on it would claim a state the
    press has not reached. A disconnect is done only when the
    link is actually seen down -- the flag alone proves
    nothing about the link."""
    if status is None or _bt_status_cache["mtime"] < self._press_wall:
      return False
    connected, user_off = self._status_connected(status, pin)
    if self._op == "connect":
      return connected is True and not user_off
    if self._op == "disconnect":
      return connected is False
    return True

  def refresh(self):
    pin_state, pin = _bt_pin()
    if pin_state == "invalid":
      self.set_value("invalid pin")
      return
    if pin_state != "ok" or not pin:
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
    connected, user_off = self._status_connected(status, pin)
    if user_off:
      # "off" is the Muse state; a link the car raised on
      # its own while the flag stands is shown as what it
      # is -- up, but not Muse's to use.
      self.set_value("connected (muse off)" if connected is True else "off")
    elif status is None or connected is None:
      self.set_value("unknown")
    elif not status.get("bt_mode"):
      # The toggle works on the link itself with Bluetooth
      # audio mode off too, so the label still leads with
      # the real link state (Claude review, Dec 13, 2026).
      self.set_value("connected (bt audio off)" if connected else "not connected (bt audio off)")
    else:
      self.set_value("connected" if connected else "not connected")

  def _handle_mouse_release(self, mouse_pos: MousePos):
    super()._handle_mouse_release(mouse_pos)
    pin_state, target = _bt_pin()
    if pin_state != "ok" or not target:
      return  # no pin, or an invalid one: never toggle on a guess
    if self._proc is not None and self._proc.poll() is None:
      if time.monotonic() - self._proc_started < 60:
        return  # an op to an absent car can outlive the debounce; don't stack another
      self._proc.kill()  # an op hanging past a minute is wedged; clear it for this press
      self._proc.poll()
    now = time.monotonic()
    if now - self._last_press < 10:
      return  # one op at a time; bluetoothctl stacks otherwise
    # The press decides from a FRESH link-state read
    # (btaudio.pinned_link_state), never the cached label.
    # The read can block briefly on bluetoothctl -- the same
    # press-time read the sunnylink device picker already
    # does; refresh() stays cheap.
    # timeout=2: this read runs on the UI thread, so a wedged
    # bluetoothd must not freeze the panel for the default 5 s
    # (Claude review, Dec 13, 2026).
    link = btaudio.pinned_link_state(timeout=2.0)
    if link is None:
      return  # state unreadable: never toggle on a guess
    connected = link[0]
    was_off = btaudio.user_off()
    # The flag is the user's intent and leads the decision:
    # a press while it stands is a connect press (clearing
    # the flag IS the press's point -- even if the car has
    # already re-linked itself, in which case no connect
    # command is needed at all); a press with it clear
    # disconnects a live link, or connects an absent one.
    try:
      if was_off:
        btaudio.clear_user_off()
        if connected:
          self._op = None
          self.refresh()
          return  # nothing to launch: the gate re-arms on its own
        self._proc = subprocess.Popen(["/usr/bin/bluetoothctl", "connect", target],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                      start_new_session=True)
        self._op = "connect"
      elif connected:
        btaudio.set_user_off()
        self._proc = subprocess.Popen(["/usr/bin/bluetoothctl", "disconnect", target],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                      start_new_session=True)
        self._op = "disconnect"
      else:
        self._proc = subprocess.Popen(["/usr/bin/bluetoothctl", "connect", target],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                      start_new_session=True)
        self._op = "connect"
    except OSError:
      # The flag write or the launch failed: restore the flag
      # to its pre-press state and make no pending claim.
      if was_off:
        try:
          btaudio.set_user_off()
        except OSError:
          pass
      else:
        btaudio.clear_user_off()
      self._op = None
      return
    self._last_press = now
    self._proc_started = now
    self._press_wall = time.time()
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
