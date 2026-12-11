"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import math

import numpy as np
import pyray as rl

from openpilot.common.constants import CV
from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.system.ui.lib.application import gui_app, FontWeight
from openpilot.system.ui.lib.text_measure import measure_text_cached

# Erik's request (Nov 27, 2026, revised the same evening): the only lead-car
# readout he wants is the lead vehicle's own speed — a bare number, no unit
# label, overlaid at the lead car's position on the camera view. This
# replaces the earlier same-day display (chevron + gap-in-seconds hero +
# distance/relative-speed chip), which he found too much; the chevron, the
# gap readout and the chip are all gone. The number is centred on the spot
# the stock lead chevron occupied (its position still comes from
# ModelRenderer._update_leads) and is drawn in the model renderer like the
# chevron was, so it follows the chevron's visibility: shown whenever the
# lead indicator renders (openpilot longitudinal control + valid
# radarState), including while disengaged.
LEAD_SPEED_FONT_SIZE = 39
MAX_LEAD_SPEED = 100.0  # m/s; beyond this the radar value is not sane

# Other cars (Dec 11, 2026): smaller, dimmer, pale-cyan numbers on the Honda
# radar tracks around the lead (see other_car_speeds.py for selection), so
# the big white lead number stays unmistakable -- and visibly jumps between
# the small labels if radard's lead choice flip-flops. Size shrinks with
# distance so far labels don't swamp the horizon. Same bare number and units
# as the lead.
OTHER_SPEED_FONT_SIZE_NEAR = 26
OTHER_SPEED_FONT_SIZE_FAR = 18
OTHER_SPEED_COLOR = rl.Color(165, 215, 255, 220)

SCREEN_MARGIN = 16


class LeadDisplay:
  def __init__(self):
    self._font_bold = gui_app.font(FontWeight.BOLD)

  def draw(self, sm, radar_state, rect: rl.Rectangle, lead_vehicles, other_cars=()) -> None:
    """Draw other-car speeds, then the lead's on top. Others show even with no lead."""
    for car, point in other_cars:
      self._draw_other_car(car, point)
    self._draw_lead(sm, radar_state, rect, lead_vehicles)

  def _draw_other_car(self, car, point) -> None:
    conversion = CV.MS_TO_KPH if ui_state.is_metric else CV.MS_TO_MPH
    speed_text = str(round(car.v_abs * conversion))
    font_size = int(round(float(np.interp(car.d_rel, [10.0, 80.0], [OTHER_SPEED_FONT_SIZE_NEAR, OTHER_SPEED_FONT_SIZE_FAR]))))
    text_size = measure_text_cached(self._font_bold, speed_text, font_size)
    # Centred on the track's ground point, nudged down like the lead number
    # sits below its old chevron apex. Not clamped into the rect: the renderer
    # already rejected off-screen tracks, and clamping would detach a label
    # from its car.
    text_x = point[0] - text_size.x / 2
    text_y = point[1] + 6 - text_size.y / 2
    rl.draw_text_ex(self._font_bold, speed_text, rl.Vector2(text_x + 2, text_y + 2), font_size, 0, rl.Color(0, 0, 0, 200))
    rl.draw_text_ex(self._font_bold, speed_text, rl.Vector2(text_x, text_y), font_size, 0, OTHER_SPEED_COLOR)

  def _draw_lead(self, sm, radar_state, rect: rl.Rectangle, lead_vehicles) -> None:
    """Draw the lead vehicle's speed (bare number) at the lead car's position."""
    lead = radar_state.leadOne
    if not lead or not lead.status:
      return

    lead_vehicle = lead_vehicles[0]
    if not lead_vehicle.chevron or len(lead_vehicle.chevron) < 3:
      return

    # Absolute lead speed: radard's vLead when it is populated, otherwise
    # reconstruct it from ego speed + relative speed.
    v_lead = None
    if math.isfinite(lead.vLead) and lead.vLead > 0.0:
      v_lead = lead.vLead
    else:
      v_ego = sm['carState'].vEgo
      if math.isfinite(lead.vRel) and math.isfinite(v_ego):
        v_lead = v_ego + lead.vRel
    if v_lead is not None and -0.5 <= v_lead < 0.0:
      v_lead = 0.0  # filter noise around a stopped lead, not a real negative speed
    if v_lead is None or not math.isfinite(v_lead) or not 0.0 <= v_lead <= MAX_LEAD_SPEED:
      return

    conversion = CV.MS_TO_KPH if ui_state.is_metric else CV.MS_TO_MPH
    speed_text = str(round(v_lead * conversion))
    text_size = measure_text_cached(self._font_bold, speed_text, LEAD_SPEED_FONT_SIZE)

    # Centre the number on the chevron's position: apex x, midway between
    # the apex and the base.
    chevron = lead_vehicle.chevron
    center_x = chevron[1][0]
    center_y = (chevron[1][1] + chevron[0][1]) / 2
    text_x = float(np.clip(center_x - text_size.x / 2, SCREEN_MARGIN,
                           max(SCREEN_MARGIN, rect.width - text_size.x - SCREEN_MARGIN)))
    text_y = float(np.clip(center_y - text_size.y / 2, SCREEN_MARGIN,
                           max(SCREEN_MARGIN, rect.height - text_size.y - SCREEN_MARGIN)))

    shadow_color = rl.Color(0, 0, 0, 200)
    rl.draw_text_ex(self._font_bold, speed_text, rl.Vector2(text_x + 2, text_y + 2), LEAD_SPEED_FONT_SIZE, 0, shadow_color)
    rl.draw_text_ex(self._font_bold, speed_text, rl.Vector2(text_x, text_y), LEAD_SPEED_FONT_SIZE, 0, rl.WHITE)
