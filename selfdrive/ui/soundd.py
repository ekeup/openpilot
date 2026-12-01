import math
import numpy as np
import time
import wave


from cereal import car, messaging, custom
from openpilot.common.basedir import BASEDIR
from openpilot.common.filter_simple import FirstOrderFilter
from openpilot.common.params import Params
from openpilot.common.realtime import Ratekeeper
from openpilot.common.utils import retry
from openpilot.common.swaglog import cloudlog

from openpilot.system import micd
from openpilot.system.hardware import HARDWARE

from openpilot.sunnypilot.selfdrive.ui.quiet_mode import QuietMode

SAMPLE_RATE = 48000
SAMPLE_BUFFER = 4096 # (approx 100ms)
MAX_VOLUME = 1.0
MIN_VOLUME = 0.1
ALERT_RAMP_TIME = 4 # seconds to ramp to max volume for warningImmediate
SELFDRIVE_STATE_TIMEOUT = 5 # 5 seconds
FILTER_DT = 1. / (micd.SAMPLE_RATE / micd.FFT_SAMPLES)

AMBIENT_DB = 24 # DB where MIN_VOLUME is applied
DB_SCALE = 30 # AMBIENT_DB + DB_SCALE is where MAX_VOLUME is applied

VOLUME_BASE = 20
if HARDWARE.get_device_type() == "tizi":
  AMBIENT_DB = 30
  VOLUME_BASE = 10

AudibleAlert = car.CarControl.HUDControl.AudibleAlert
AudibleAlertSP = custom.SelfdriveStateSP.AudibleAlert


_WAKE_PARAMS = None


def wake_mic_claimed() -> bool:
  """True while the Muse wake-word feature claims the comma's
  microphone (both gadget params on). micd is gated off for
  exactly that condition (system/manager/process_config.py,
  use_musegadget_wakeword -- keep the two predicates in sync),
  so no soundPressure arrives and the adaptive volume below
  would sit at MIN_VOLUME (0.1, -20 dB) for the whole drive;
  the pin in soundd_thread holds MAX_VOLUME instead -- Erik's
  decision (2026-11-30): alerts at full volume while the wake
  feature owns the mic. Read defensively and never allowed to
  raise: soundd is not restart_if_crash, so an exception here
  would cost audible alerts for the drive."""
  global _WAKE_PARAMS
  try:
    if _WAKE_PARAMS is None:
      _WAKE_PARAMS = Params()
    return bool(_WAKE_PARAMS.get_bool("MuseGadgetEnabled")) and bool(_WAKE_PARAMS.get_bool("MuseGadgetWakeWordEnabled"))
  except Exception:
    return False


sound_list_sp: dict[int, tuple[str, int | None, float]] = {
  # AudibleAlertSP, file name, play count (none for infinite)
  AudibleAlertSP.promptSingleLow: ("prompt_single_low.wav", 1, MAX_VOLUME),
  AudibleAlertSP.promptSingleHigh: ("prompt_single_high.wav", 1, MAX_VOLUME),
}

sound_list: dict[int, tuple[str, int | None, float]] = {
  # AudibleAlert, file name, play count (none for infinite)
  AudibleAlert.engage: ("engage.wav", 1, MAX_VOLUME),
  AudibleAlert.disengage: ("disengage.wav", 1, MAX_VOLUME),
  AudibleAlert.refuse: ("refuse.wav", 1, MAX_VOLUME),

  AudibleAlert.prompt: ("prompt.wav", 1, MAX_VOLUME),
  AudibleAlert.promptRepeat: ("prompt.wav", None, MAX_VOLUME),
  AudibleAlert.promptDistracted: ("prompt_distracted.wav", None, MAX_VOLUME),

  AudibleAlert.warningSoft: ("warning_soft.wav", None, MAX_VOLUME),
  AudibleAlert.warningImmediate: ("warning_immediate.wav", None, MAX_VOLUME),

  **sound_list_sp,
}
if HARDWARE.get_device_type() == "tizi":
  sound_list.update({
    AudibleAlert.engage: ("engage_tizi.wav", 1, MAX_VOLUME),
    AudibleAlert.disengage: ("disengage_tizi.wav", 1, MAX_VOLUME),
  })

def check_selfdrive_timeout_alert(sm):
  ss_missing = time.monotonic() - sm.recv_time['selfdriveState']

  if ss_missing > SELFDRIVE_STATE_TIMEOUT:
    if (sm['selfdriveState'].enabled or sm['selfdriveStateSP'].mads.enabled) and (ss_missing - SELFDRIVE_STATE_TIMEOUT) < 10:
      return True

  return False


class Soundd(QuietMode):
  def __init__(self):
    super().__init__()

    self.load_sounds()

    self.current_alert = AudibleAlert.none
    self.current_volume = MIN_VOLUME
    self.current_sound_frame = 0

    # Wake-word volume pin (see wake_mic_claimed): evaluated at
    # init on the param predicate alone -- no soundPressure can
    # have arrived yet -- and re-checked at ~1 Hz in the loop,
    # where the topic's absence is the second trigger.
    self._pin_param = wake_mic_claimed()
    self._pin_param_at = time.monotonic()
    self._pin_active = self._pin_param
    self._pin_err_logged = False
    self._pin_edge_log_at = -30.0  # so the first edge always logs, even at low uptime
    if self._pin_param:
      self.current_volume = MAX_VOLUME

    self.ramp_start_volume = MIN_VOLUME
    self.ramp_start_time = 0.

    self.selfdrive_timeout_alert = False

    self.spl_filter_weighted = FirstOrderFilter(0, 2.5, FILTER_DT, initialized=False)

  def load_sounds(self):
    self.loaded_sounds: dict[int, np.ndarray] = {}

    # Load all sounds
    for sound in sound_list:
      filename, play_count, volume = sound_list[sound]

      with wave.open(BASEDIR + "/selfdrive/assets/sounds/" + filename, 'r') as wavefile:
        assert wavefile.getnchannels() == 1
        assert wavefile.getsampwidth() == 2
        assert wavefile.getframerate() == SAMPLE_RATE

        length = wavefile.getnframes()
        self.loaded_sounds[sound] = np.frombuffer(wavefile.readframes(length), dtype=np.int16).astype(np.float32) / (2**16/2)

  def get_sound_data(self, frames): # get "frames" worth of data from the current alert sound, looping when required

    ret = np.zeros(frames, dtype=np.float32)

    if self.should_play_sound(self.current_alert):
      num_loops = sound_list[self.current_alert][1]
      sound_data = self.loaded_sounds[self.current_alert]
      written_frames = 0

      current_sound_frame = self.current_sound_frame % len(sound_data)
      loops = self.current_sound_frame // len(sound_data)

      while written_frames < frames and (num_loops is None or loops < num_loops):
        available_frames = sound_data.shape[0] - current_sound_frame
        frames_to_write = min(available_frames, frames - written_frames)
        ret[written_frames:written_frames+frames_to_write] = sound_data[current_sound_frame:current_sound_frame+frames_to_write]
        written_frames += frames_to_write
        self.current_sound_frame += frames_to_write

    return ret * self.current_volume

  def callback(self, data_out: np.ndarray, frames: int, time, status) -> None:
    if status:
      cloudlog.warning(f"soundd stream over/underflow: {status}")
    data_out[:frames, 0] = self.get_sound_data(frames)

  def update_alert(self, new_alert):
    current_alert_played_once = self.current_alert == AudibleAlert.none or self.current_sound_frame > len(self.loaded_sounds[self.current_alert])
    if self.current_alert != new_alert and (new_alert != AudibleAlert.none or current_alert_played_once):
      if new_alert == AudibleAlert.warningImmediate:
        self.ramp_start_volume = self.current_volume
        self.ramp_start_time = time.monotonic()
      self.current_alert = new_alert
      self.current_sound_frame = 0

  def get_audible_alert(self, sm):
    if sm.updated['selfdriveState']:
      new_alert = sm['selfdriveState'].alertSound.raw
      self.update_alert(new_alert)
    elif check_selfdrive_timeout_alert(sm):
      self.update_alert(AudibleAlert.warningImmediate)
      self.selfdrive_timeout_alert = True
    elif self.selfdrive_timeout_alert:
      self.update_alert(AudibleAlert.none)
      self.selfdrive_timeout_alert = False

  def calculate_volume(self, weighted_db):
    volume = ((weighted_db - AMBIENT_DB) / DB_SCALE) * (MAX_VOLUME - MIN_VOLUME) + MIN_VOLUME
    return math.pow(VOLUME_BASE, (np.clip(volume, MIN_VOLUME, MAX_VOLUME) - 1))

  def update_volume_pin(self, sm):
    """The wake-word volume pin: while the wake feature claims
    the mic (micd gated off, so no soundPressure can arrive) --
    or while soundPressure is absent for ANY reason, including
    an unrelated micd death -- hold current_volume at
    MAX_VOLUME instead of the frozen MIN_VOLUME the adaptive
    path leaves behind. The param half of the trigger is
    re-read at ~1 Hz, not per tick. Fully wrapped: soundd is
    not restart_if_crash, so nothing in here may ever raise
    into the loop -- and a persistent pin failure logs once,
    because failing silent here fails in the dangerous
    direction (quiet alerts all drive)."""
    try:
      now = time.monotonic()
      if now - self._pin_param_at >= 1.0:
        self._pin_param_at = now
        self._pin_param = wake_mic_claimed()
      active = self._pin_param or not sm.alive['soundPressure']
      self._pin_err_logged = False  # a healthy tick re-arms the log-once
      if active:
        self.current_volume = MAX_VOLUME
      if active != self._pin_active:
        self._pin_active = active
        # Edge logs are throttled: a flapping micd must not spam.
        if now - self._pin_edge_log_at >= 30.0:
          self._pin_edge_log_at = now
          if active:
            cloudlog.warning("soundd: alert volume pinned to full (%s)",
                             "wake feature claims the mic" if self._pin_param else "soundPressure absent")
          else:
            cloudlog.info("soundd: alert volume pin released; adaptive volume resumed")
    except Exception:
      # Fail LOUD, not silent: a pin that cannot run must not
      # leave alerts at the frozen minimum it exists to prevent.
      # A bare attribute assignment cannot itself raise.
      self.current_volume = MAX_VOLUME
      if not self._pin_err_logged:
        self._pin_err_logged = True
        try:
          cloudlog.exception("soundd: volume pin failed; holding full volume")
        except Exception:
          pass

  @retry(attempts=10, delay=3)
  def get_stream(self, sd):
    # reload sounddevice to reinitialize portaudio
    sd._terminate()
    sd._initialize()
    return sd.OutputStream(channels=1, samplerate=SAMPLE_RATE, callback=self.callback, blocksize=SAMPLE_BUFFER)

  def soundd_thread(self):
    # sounddevice must be imported after forking processes
    import sounddevice as sd

    sm = messaging.SubMaster(['selfdriveState', 'selfdriveStateSP', 'soundPressure'])

    with self.get_stream(sd) as stream:
      rk = Ratekeeper(20)

      cloudlog.info(f"soundd stream started: {stream.samplerate=} {stream.channels=} {stream.dtype=} {stream.device=}, {stream.blocksize=}")
      while True:
        sm.update(0)

        self.load_param()

        # Always update volume, even when alert is playing
        if sm.updated['soundPressure']:
          self.spl_filter_weighted.update(sm["soundPressure"].soundPressureWeightedDb)
          self.current_volume = self.calculate_volume(float(self.spl_filter_weighted.x))

        # Wake-word volume pin, at the SPL-assignment site so
        # warningImmediate's ramp below (max of current and
        # ramp) composes instead of fighting. QuietMode still
        # decides WHICH alerts play; this only sets the level.
        self.update_volume_pin(sm)

        self.get_audible_alert(sm)

        # Ramp up immediate warning sound over 4s
        if self.current_alert == AudibleAlert.warningImmediate:
          elapsed = time.monotonic() - self.ramp_start_time
          ramp_vol = float(np.interp(elapsed, [0, ALERT_RAMP_TIME], [self.ramp_start_volume, MAX_VOLUME]))
          self.current_volume = max(self.current_volume, ramp_vol)

        rk.keep_time()

        assert stream.active


def main():
  s = Soundd()
  s.soundd_thread()


if __name__ == "__main__":
  main()
