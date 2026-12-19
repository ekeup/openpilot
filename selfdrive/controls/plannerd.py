#!/usr/bin/env python3
import time

from cereal import car, custom
from cereal.services import SERVICE_LIST
from openpilot.common.gps import get_gps_location_service
from openpilot.common.params import Params
from openpilot.common.realtime import Priority, config_realtime_process
from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.controls.lib.ldw import LaneDepartureWarning
from openpilot.selfdrive.controls.lib.longitudinal_planner import LongitudinalPlanner
import cereal.messaging as messaging


# Diagnostic logging for the commIssue failure family (Dec 17/18, 2026):
# plannerd stamps longitudinalPlan / longitudinalPlanSP / driverAssistance
# valid=False while every input is clean on the wire, so which SubMaster
# sub-check failed (alive vs freq_ok vs valid, and for which input) is only
# visible from inside this process. The check lists below mirror the three
# all_checks calls that stamp the outputs (longitudinal_planner.publish,
# sunnypilot publish_longitudinal_plan_sp, and the driverAssistance send in
# main); keep them in sync with those call sites. If they ever drift apart,
# a failure with no zero flag in the snapshot is reported as NO_FLAG_FAILED.
PLAN_CHECK_SERVICES = {
  'longitudinalPlan': ['carState', 'controlsState', 'selfdriveState', 'radarState'],
  'longitudinalPlanSP': ['carState', 'controlsState'],
  'driverAssistance': ['carState', 'carControl', 'modelV2', 'liveParameters'],
}
PLAN_DIAG_SERVICES = sorted({s for services in PLAN_CHECK_SERVICES.values() for s in services})
PLAN_DIAG_MIN_INTERVAL = 1.0   # s; snapshot spacing at the start of an episode
PLAN_DIAG_SIG_INTERVAL = 0.25  # s; minimum spacing even when the failing signature changes


def _tracker_freq(tracker_avg) -> float:
  avg = tracker_avg.get_average()
  return 1.0 / avg if avg > 0 else float('nan')


def _plan_diag_bad(sm) -> str:
  bad = []
  for s in PLAN_DIAG_SERVICES:
    for check, flags in (('alive', sm.alive), ('freq_ok', sm.freq_ok), ('valid', sm.valid)):
      if not flags[s]:
        bad.append(f"{s}:{check}")
  return ",".join(bad) if bad else "NO_FLAG_FAILED"


def _plan_diag_snapshot(sm, cur_time: float) -> str:
  parts = []
  for s in PLAN_DIAG_SERVICES:
    ft = sm.freq_tracker[s]
    parts.append(
      f"{s}[alive={int(sm.alive[s])} freq_ok={int(sm.freq_ok[s])} valid={int(sm.valid[s])} upd={int(sm.updated[s])} "
      f"avg_freq={_tracker_freq(ft.avg_dt):.1f} recent_freq={_tracker_freq(ft.recent_avg_dt):.1f} "
      f"band={ft.min_freq:.1f}-{ft.max_freq:.1f} n={ft.avg_dt.count}/{ft.recent_avg_dt.count} "
      f"recv_age_ms={(cur_time - sm.recv_time[s]) * 1e3:.1f} alive_limit_ms={1e4 / SERVICE_LIST[s].frequency:.0f} "
      f"frame_lag={sm.frame - sm.recv_frame[s]}]")
  return " ".join(parts)


def main():
  config_realtime_process(5, Priority.CTRL_LOW)

  cloudlog.info("plannerd is waiting for CarParams")
  params = Params()
  CP = messaging.log_from_bytes(params.get("CarParams", block=True), car.CarParams)
  cloudlog.info("plannerd got CarParams: %s", CP.brand)

  cloudlog.info("plannerd is waiting for CarParamsSP")
  CP_SP = messaging.log_from_bytes(params.get("CarParamsSP", block=True), custom.CarParamsSP)
  cloudlog.info("plannerd got CarParamsSP")

  gps_location_service = get_gps_location_service(params)

  ldw = LaneDepartureWarning()
  longitudinal_planner = LongitudinalPlanner(CP, CP_SP)
  pm = messaging.PubMaster(['longitudinalPlan', 'driverAssistance', 'longitudinalPlanSP'])
  sm = messaging.SubMaster(['carControl', 'carState', 'controlsState', 'liveParameters', 'radarState', 'modelV2', 'selfdriveState',
                            'liveMapDataSP', 'carStateSP', gps_location_service],
                           poll='carState')

  # Check-failure diagnostics (see PLAN_CHECK_SERVICES above). The hot loop
  # pays one extra time.monotonic() and a few float compares per iteration,
  # plus three all_checks re-evaluations per publish iteration (dict reads;
  # the publishers already run the same three). Strings are built only when
  # a line is emitted: on the first failure of an episode, whenever the
  # failing signature changes, on a backing-off interval (1 s, then 5 s,
  # then 30 s) while a failure persists, and once when it clears. Episode
  # and failed-iteration counters are printed in each snapshot, so
  # rate-limited episodes are counted even when they get no line of their
  # own. The whole block is exception-guarded: a diagnostic must never
  # take down the planner.
  diag_invalid_since = None
  diag_broken = False
  diag_last_log = float('-inf')
  diag_episode_logged = False
  diag_lines_in_episode = 0
  diag_episode_sigs = set()
  diag_episodes_total = 0
  diag_episodes_since_log = 0
  diag_fail_iters_since_log = 0
  prev_update_end = None
  wait_dt = 0.0
  work_dt = 0.0
  max_wait_dt = 0.0
  max_work_dt = 0.0

  while True:
    update_start = time.monotonic()
    sm.update()
    now = time.monotonic()
    wait_dt = now - update_start
    work_dt = update_start - prev_update_end if prev_update_end is not None else 0.0
    prev_update_end = now
    max_wait_dt = max(max_wait_dt, wait_dt)
    max_work_dt = max(max_work_dt, work_dt)
    longitudinal_planner.sla.update_car_state(sm['carState'])
    if sm.updated['modelV2']:
      longitudinal_planner.update(sm)
      longitudinal_planner.publish(sm, pm)

      ldw.update(sm.frame, sm['modelV2'], sm['carState'], sm['carControl'])
      msg = messaging.new_message('driverAssistance')
      msg.valid = sm.all_checks(['carState', 'carControl', 'modelV2', 'liveParameters'])
      msg.driverAssistance.leftLaneDeparture = ldw.left
      msg.driverAssistance.rightLaneDeparture = ldw.right
      pm.send('driverAssistance', msg)

      try:
        # Silent until every diagnosed service has been seen once, so the
        # expected-invalid startup window produces no lines.
        if all(sm.seen[s] for s in PLAN_DIAG_SERVICES):
          failing = [name for name, services in PLAN_CHECK_SERVICES.items() if not sm.all_checks(service_list=services)]
          if failing:
            if diag_invalid_since is None:
              diag_invalid_since = now
              diag_episodes_total += 1
              diag_episodes_since_log += 1
            diag_fail_iters_since_log += 1
            sig = (tuple(failing), tuple((sm.alive[s], sm.freq_ok[s], sm.valid[s]) for s in PLAN_DIAG_SERVICES))
            interval = PLAN_DIAG_MIN_INTERVAL if diag_lines_in_episode < 10 else 5.0 if diag_lines_in_episode < 20 else 30.0
            new_sig = sig not in diag_episode_sigs and now - diag_last_log >= PLAN_DIAG_SIG_INTERVAL
            if new_sig or now - diag_last_log >= interval:
              cloudlog.warning("plannerd check failure: bad=%s outputs=%s frame=%d wait_ms=%.1f work_ms=%.1f "
                               "max_wait_ms=%.1f max_work_ms=%.1f episodes=%d episodes_since_log=%d fail_iters_since_log=%d | %s",
                               _plan_diag_bad(sm), ",".join(failing), sm.frame, wait_dt * 1e3, work_dt * 1e3,
                               max_wait_dt * 1e3, max_work_dt * 1e3, diag_episodes_total, diag_episodes_since_log,
                               diag_fail_iters_since_log, _plan_diag_snapshot(sm, now))
              diag_last_log = now
              diag_episode_sigs.add(sig)
              diag_episode_logged = True
              diag_lines_in_episode += 1
              diag_episodes_since_log = 0
              diag_fail_iters_since_log = 0
              max_wait_dt = 0.0
              max_work_dt = 0.0
          elif diag_invalid_since is not None:
            if diag_episode_logged:
              cloudlog.warning("plannerd checks recovered after %.2f s: frame=%d episodes=%d",
                               now - diag_invalid_since, sm.frame, diag_episodes_total)
            diag_invalid_since = None
            diag_episode_logged = False
            diag_lines_in_episode = 0
            diag_episode_sigs = set()
      except Exception:
        # Diagnostics must never take down the planner, but a diagnostic
        # that broke (e.g. an upstream field rename) must not fail
        # silently forever either: say so once, then stay quiet.
        if not diag_broken:
          diag_broken = True
          try:
            cloudlog.exception("plannerd check diagnostics failed; disabling")
          except Exception:
            pass


if __name__ == "__main__":
  main()
