"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
from cereal import car, log

from openpilot.common.params import Params

AudibleAlert = car.CarControl.HUDControl.AudibleAlert

ALERTS_ALWAYS_PLAY = {
  AudibleAlert.warningSoft,
  AudibleAlert.warningImmediate,
  AudibleAlert.promptDistracted,
  AudibleAlert.promptRepeat,
}


class QuietMode:
  def __init__(self):
    self.params = Params()
    self._param_enabled: bool = self.params.get_bool("QuietMode")
    self._limo = False
    self._frame = 0

  @property
  def enabled(self) -> bool:
    # Effective quiet = the user's QuietMode param OR Limo personality.
    # Limo never writes the param: no clobbering the standing preference,
    # no restore logic, leaving Limo restores the prior state on the next
    # selfdriveState frame, and reboots are correct because personality
    # itself is persistent. Ungated on engagement on purpose, so the
    # engage chime is quiet in Limo too rather than timing-dependent.
    # ALERTS_ALWAYS_PLAY is unchanged: FCW, driver-monitoring prompts,
    # soft/immediate-disable faults and promptRepeat always sound; only
    # chimes (engage/disengage/refuse, LDW, blindspot-blocked, ...) are
    # silenced, and every visual still shows.
    return self._param_enabled or self._limo

  def set_personality(self, personality) -> None:
    # Limo is the relaxed enum slot (display name only, for log compat).
    # capnp message fields expose .raw; schema constants are plain ints.
    self._limo = getattr(personality, "raw", personality) == log.LongitudinalPersonality.relaxed

  def load_param(self) -> None:
    self._frame += 1
    if self._frame % 50 == 0:  # 2.5 seconds
      self._param_enabled = self.params.get_bool("QuietMode")

  def should_play_sound(self, current_alert: int) -> bool:
    """
    Check if a sound should be played based on the Quiet Mode setting
    and the current alert.
    """
    if not self.enabled:
      return bool(current_alert != AudibleAlert.none)

    return current_alert in ALERTS_ALWAYS_PLAY
