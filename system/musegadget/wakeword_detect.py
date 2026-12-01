#!/usr/bin/env python3
"""Capture-only wake-word detector for Bluetooth audio mode.

In Bluetooth audio mode (MuseGadgetBtAudioEnabled) the wake word
is NOT detected by the voice client. Detection over the car's
hands-free channel is dead -- the offline narrowband test killed
it at the first degradation stage (300-3400 Hz bandpass alone:
zero fires at every sensitivity) -- so detection happens here, on
the comma's own wideband microphone, and only the CALL rides
Bluetooth (through the existing guarded chain in
musegadgetwakewordd). This process is the split: it listens, and
on a confirmed detection it exits with a distinct code; the
supervisor then launches the guarded call client without
--wake-word, and relaunches this detector when the call ends.

Capture-only by construction, not by intention. The SDK's voice
client holds capture AND playback from process start (its
LiveAudio probes and opens both directions), which is what killed
micd and soundd at ignition-on on the onroad build. This front-end
opens exactly one RawInputStream -- but PortAudio's own device
enumeration probes PCMs in both directions at init, so "opens
only capture" is not true of a bare process either. The detector
therefore runs inside det_guard_launch.py's mount namespace,
where /dev/snd contains ONLY the capture node (pcmC0D0c) and the
control node: a playback probe or open fails with ENOENT instead
of racing soundd. The startup assertions below verify that shape
and refuse to run anywhere else.

Composition, not patching: the detector is the SDK's own
WakeWordDetector fed by its own WakeWordInput over a hand-rolled
async frame source -- the classes WakeWordInput's docstring
reserves for the caller ("The caller owns the detector and audio
device"). The detector is built exactly as the CLI builds it
(model_path=None, the sensitivity from the environment), and its
native 24->16 kHz resampler is preferred by WakeWordInput the
same way. Constructor signatures are asserted at startup so an
SDK drift fails loudly here instead of silently changing
behaviour. Nothing in this process imports the CLI or constructs
LiveAudio.

False wakes are expensive in this design: each confirmed one
opens a real hands-free call in the car. Two mitigations, neither
an SDK patch:

- A confirmation window. After the detector fires, the following
  CONFIRM_TAIL_S of audio (after the pre-roll, which holds the
  wake phrase itself) must look like speech -- enough frames over
  an RMS floor. This rejects transient-triggered wakes (a door
  slam that resembles the phrase, followed by quiet). It cannot
  reject a television talking; that is what the rate limiter is
  for.
- A rate limiter in the supervisor (musegadgetwakewordd):
  unconfirmed detections are counted there, and too many in a
  window disarm the feature for a latch period.

The tuning constants live in the block below, in one place;
Erik's false-wake budget decision sets their final values.

Exit codes: 42 = confirmed wake (start the call), 43 = detector
fired but the confirmation window rejected it, 3 = the guard
assertions failed (a launch-chain failure), 1 = any other error,
130 = interrupted. The supervisor classifies them; see
musegadgetwakewordd.
"""

from __future__ import annotations
import asyncio
import inspect
import os
import queue
import struct
import sys
import threading
import time

EXIT_WAKE = 42
EXIT_UNCONFIRMED = 43
EXIT_GUARD = 3
EXIT_ERROR = 1

SAMPLE_RATE = 24000
FRAME_SAMPLES = 960  # 40 ms, the SDK's frame (voice_call.FRAME_SAMPLES)
FRAME_BYTES = FRAME_SAMPLES * 2

# ----------------------------------------------------------------
# False-wake tuning. Erik's budget decision (uncommanded call
# openings he will tolerate) sets these; the confirmation gate
# rejects detections whose following second is not speech-like.
CONFIRM_TAIL_S = 1.0            # post-pre-roll audio examined
CONFIRM_FRAME_RMS = 500.0       # absolute int16 RMS floor for a "speech" frame
CONFIRM_FLOOR_MULT = 2.5        # ...or this multiple of the pre-roll noise floor, if higher
CONFIRM_THRESHOLD_CAP = 1500.0  # the relative term never raises the threshold past this:
                                # if the driver is mid-conversation the pre-roll's floor
                                # estimate is itself speech, and an uncapped multiple
                                # would lock out every real wake
CONFIRM_MIN_SPEECH_RATIO = 0.10  # fraction of tail frames over the threshold. PROVISIONAL,
                                # calibrated 2026-12-01 against the only real-voice sample
                                # available (n=1: the on-device mic test clip, phrase RMS
                                # ~590; a repeated phrase as the tail scores 0.16, silence
                                # and blip tails 0.00). Thin margin, and the gate fails
                                # CLOSED on quiet real speech (a softer speaker can fall
                                # under the 500 floor entirely). It is not validated
                                # against driving noise. Every detection logs its floor,
                                # threshold and ratio precisely so this gets
                                # recalibrated from field data. The gate's job is only
                                # to separate "speech-like energy continues" from
                                # "nothing followed the blip"; the supervisor's
                                # suspect-call budget is the substantive backstop.
DETECTOR_STALL_S = 30.0         # no capture frame for this long = a dead mic path; exit 1
# ----------------------------------------------------------------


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


def _has_ancestor(target: int) -> bool | None:
  """True when target is in this process's ppid chain, False
  when the chain provably ends without it, None when the chain
  could not be read (act on False, never on None)."""
  cur = os.getpid()
  for _ in range(8):
    try:
      with open(f"/proc/{cur}/stat", "rb") as f:
        data = f.read()
      ppid = int(data[data.rfind(b")") + 2:].split()[1])
    except (OSError, IndexError, ValueError):
      return None
    if ppid == target:
      return True
    if ppid <= 1:
      return False
    cur = ppid
  return False


def _supervisor_gone(pid: int, starttime: int) -> bool:
  """Definitive evidence that the supervisor is gone: its /proc
  entry is absent, its starttime no longer matches (the pid was
  recycled), or it is provably not an ancestor anymore. A
  transient read failure is NOT evidence."""
  if not os.path.exists(f"/proc/{pid}"):
    return True
  seen = _proc_starttime(pid)
  if seen is not None and seen != starttime:
    return True
  return _has_ancestor(pid) is False


def _start_lifeline() -> str | None:
  """Watch the supervisor and exit if it vanishes. PDEATHSIG
  died at the guard launcher's setuid sudo exec, so -- exactly
  as in wakeword_voice_call.py -- this poll is a load-bearing
  guarantee in Bluetooth mode: a detector that cannot watch its
  supervisor must not run at all."""
  pid_raw = os.environ.get("MUSEGADGET_SUPERVISOR_PID", "")
  start_raw = os.environ.get("MUSEGADGET_SUPERVISOR_STARTTIME", "")
  if not pid_raw.isdigit() or not start_raw.isdigit():
    return "no supervisor lifeline values in the environment"
  pid, starttime = int(pid_raw), int(start_raw)
  if _supervisor_gone(pid, starttime):
    return "the supervisor is already gone or recycled"

  def _watch() -> None:
    while True:
      time.sleep(2)
      try:
        gone = _supervisor_gone(pid, starttime)
      except Exception:  # noqa: BLE001 -- a bad tick must not kill the watch
        gone = False
      if gone:
        os._exit(71)

  threading.Thread(target=_watch, daemon=True, name="supervisor-lifeline").start()
  return None


def _guard_problem() -> str | None:
  """The capture-only namespace shape, verified before any SDK
  import: /dev/snd holds exactly the capture and control nodes,
  the process is unprivileged, and no-new-privs is set. Anything
  else means the guard launcher did not run (or ran wrong), and
  a bare detector on the comma's hardware is exactly what this
  design exists to prevent. One honest caveat on "capture-only":
  the control node is required for the capture device to open
  at all, and it also carries mixer ioctls (a same-uid process
  could in principle touch mixer levels). No playback or
  capture STREAM node other than the mic exists in the
  namespace, which is the property the design depends on."""
  if os.environ.get("MUSEGADGET_BT_AUDIO") != "1":
    return "MUSEGADGET_BT_AUDIO is not set; the detector only runs in bluetooth audio mode"
  try:
    entries = sorted(os.listdir("/dev/snd"))
  except OSError as e:
    return f"/dev/snd is not listable inside the guard: {e}"
  if entries != ["controlC0", "pcmC0D0c"]:
    return f"/dev/snd inside the guard must hold exactly the capture and control nodes, found: {entries}"
  if os.geteuid() == 0:
    return "running as root inside the guard; the privilege drop did not happen"
  try:
    with open("/proc/self/status") as f:
      for line in f:
        if line.startswith("NoNewPrivs:") and line.split()[1] != "1":
          return "NoNewPrivs is not set inside the guard"
  except OSError as e:
    return f"cannot verify NoNewPrivs inside the guard: {e}"
  return None


class CaptureSource:
  """Async frame source over a sounddevice.RawInputStream on the
  default input -- the comma microphone. Mirrors LiveAudio's
  capture choices (24 kHz native, else 48 kHz through the SDK's
  Pcm48To24 decimator) but opens NO output stream and never
  constructs LiveAudio. The PortAudio callback pushes whole
  960-sample frames into a bounded queue; overflow drops the
  oldest frame and counts it, LiveAudio's capture policy."""

  def __init__(self) -> None:
    import sounddevice as sd

    rate = None
    for candidate in (SAMPLE_RATE, 48000):
      try:
        sd.check_input_settings(device=None, channels=1, dtype="int16", samplerate=candidate)
        rate = candidate
        break
      except (sd.PortAudioError, ValueError):
        continue
    if rate is None:
      raise OSError("the default microphone supports neither 24 kHz nor 48 kHz capture")

    self._decimator = None
    if rate != SAMPLE_RATE:
      from musegadget.voice_audio import Pcm48To24
      self._decimator = Pcm48To24()
    self._pending = bytearray()
    self._queue: queue.Queue = queue.Queue(maxsize=64)
    self.dropped = 0
    self.last_frame_at = time.monotonic()
    self._closed = False
    self._stream = sd.RawInputStream(samplerate=rate, blocksize=FRAME_SAMPLES * rate // SAMPLE_RATE,
                                     channels=1, dtype="int16", callback=self._callback)
    self._stream.start()
    # Ready marker: the supervisor publishes "armed" only once
    # this exists -- capture is actually open, not just exec'd.
    ready_file = os.environ.get("MUSEGADGET_DET_READY_FILE")
    if ready_file:
      try:
        with open(ready_file, "w") as f:
          f.write(str(os.getpid()))
      except OSError:
        pass

  def _callback(self, indata, frames, timing, status) -> None:
    data = bytes(indata)
    if self._decimator is not None:
      data = self._decimator.feed(data)
    self._pending += data
    while len(self._pending) >= FRAME_BYTES:
      frame = bytes(self._pending[:FRAME_BYTES])
      del self._pending[:FRAME_BYTES]
      self.last_frame_at = time.monotonic()
      try:
        self._queue.put_nowait(frame)
      except queue.Full:
        try:
          self._queue.get_nowait()
          self.dropped += 1
        except queue.Empty:
          pass
        try:
          self._queue.put_nowait(frame)
        except queue.Full:
          pass

  async def frames(self):
    while True:
      data = await asyncio.to_thread(self._queue.get)
      if data is None:
        return
      yield data

  def __aiter__(self):
    return self.frames()

  async def aclose(self) -> None:
    self.close()

  def close(self) -> None:
    if self._closed:
      return
    self._closed = True
    try:
      self._stream.stop()
      self._stream.close()
    except Exception:  # noqa: BLE001
      pass
    try:
      self._queue.put_nowait(None)
    except queue.Full:
      pass


def _frame_rms(frame: bytes) -> float:
  count = len(frame) // 2
  if count == 0:
    return 0.0
  samples = struct.unpack(f"<{count}h", frame[:count * 2])
  return (sum(s * s for s in samples) / count) ** 0.5


async def _confirmed(listener) -> bool:
  """The confirmation window: skip the pre-roll (it holds the
  wake phrase itself, so its energy proves nothing), then
  require the next CONFIRM_TAIL_S of audio to be speech-like.
  A stream that ends inside the window is not a confirmation --
  a broken mic path must not open calls; the caller bounds the
  whole window with wait_for, so a stall is a non-confirmation
  too, never a hang.

  The speech threshold is relative: the absolute CONFIRM_FRAME_
  RMS floor, or CONFIRM_FLOOR_MULT times the pre-roll's noise
  floor (its lower-quartile frame RMS), whichever is higher --
  in a loud cabin an absolute floor would pass everything.
  Honest scope: this rejects transient-triggered detections
  (a click, a door slam, a phrase-shaped blip followed by
  quiet). Continuous speech -- a talking TV -- passes it; the
  supervisor's suspect-call budget is the backstop for that.
  Every detection logs its floor, threshold and tail ratio so
  the constants can be calibrated from real drives."""
  skip = listener.preroll_bytes
  tail_target = int(CONFIRM_TAIL_S * SAMPLE_RATE) * 2
  preroll_rms: list[float] = []
  tail: list[bytes] = []
  tail_bytes = 0
  try:
    async for frame in listener:
      if skip > 0:
        take = min(skip, len(frame))
        skip -= take
        if take == len(frame):
          preroll_rms.append(_frame_rms(frame))
          continue
        frame = frame[take:]
        if not frame:
          continue
      tail.append(frame)
      tail_bytes += len(frame)
      if tail_bytes >= tail_target:
        break
  except Exception:  # noqa: BLE001 -- any read failure is a non-confirmation
    return False
  if tail_bytes < tail_target:
    return False
  floor = 0.0
  if preroll_rms:
    ordered = sorted(preroll_rms)
    floor = ordered[len(ordered) // 4]
  threshold = max(CONFIRM_FRAME_RMS, min(floor * CONFIRM_FLOOR_MULT, CONFIRM_THRESHOLD_CAP))
  tail_rms = [_frame_rms(frame) for frame in tail]
  speech = sum(1 for rms in tail_rms if rms >= threshold)
  ratio = speech / len(tail) if tail else 0.0
  print(f"wakeword_detect: confirmation: floor={floor:.0f} threshold={threshold:.0f} "
        f"tail_ratio={ratio:.2f} tail_max_rms={max(tail_rms) if tail_rms else 0:.0f}", file=sys.stderr)
  return ratio >= CONFIRM_MIN_SPEECH_RATIO


def _check_sdk_surface() -> str | None:
  """Drift guard: the composition relies on the SDK classes'
  constructor shapes. If a future SDK changes them, fail loudly
  at startup instead of listening wrong."""
  try:
    from musegadget.wakeword import WakeWordDetector
    from musegadget.wakeword_input import WakeWordInput
  except Exception as e:  # noqa: BLE001
    return f"the SDK wake-word classes are not importable: {e}"
  det_params = list(inspect.signature(WakeWordDetector.__init__).parameters)
  if det_params[1:3] != ["model_path", "sensitivity"]:
    return f"WakeWordDetector's constructor drifted: {det_params}"
  input_params = list(inspect.signature(WakeWordInput.__init__).parameters)
  if input_params[1:3] != ["source", "detector"] or "realtime" not in input_params:
    return f"WakeWordInput's constructor drifted: {input_params}"
  return None


async def _run() -> int:
  import warnings

  from musegadget.wakeword import ResearchWakeWordWarning, WakeWordDetector
  from musegadget.wakeword_input import WakeWordInput

  sensitivity = os.environ.get("MUSEGADGET_WAKE_SENSITIVITY", "default")
  if sensitivity not in ("low", "default", "high"):
    print(f"wakeword_detect: unknown sensitivity {sensitivity!r}; using default", file=sys.stderr)
    sensitivity = "default"

  # Built exactly as the CLI builds it: bundled model, the
  # sensitivity from the environment. WakeWordInput prefers the
  # detector's native resampler, as it does on the CLI path.
  with warnings.catch_warnings():
    warnings.simplefilter("ignore", ResearchWakeWordWarning)
    detector = WakeWordDetector(model_path=None, sensitivity=sensitivity)
  source = CaptureSource()
  listener = WakeWordInput(source, detector, realtime=True)
  try:
    # Frame-arrival watchdog: a silently dead mic path must fail
    # (exit 1, the supervisor backs off and retries), never hang
    # armed-but-deaf forever.
    async def _stall_watch() -> None:
      while True:
        await asyncio.sleep(5)
        if time.monotonic() - source.last_frame_at > DETECTOR_STALL_S:
          return

    wait_task = asyncio.ensure_future(listener.wait())
    stall_task = asyncio.ensure_future(_stall_watch())
    try:
      done, _pending = await asyncio.wait({wait_task, stall_task}, return_when=asyncio.FIRST_COMPLETED)
    finally:
      for task in (wait_task, stall_task):
        if not task.done():
          task.cancel()
      # Await the cancellations before the finally block's
      # aclose(): cancel() only schedules, and aclose on a
      # listener whose wait is still mid-flight raises and would
      # skip the SDK's own cleanup.
      await asyncio.gather(wait_task, stall_task, return_exceptions=True)
    if wait_task not in done:
      print(f"wakeword_detect: no capture frame for {DETECTOR_STALL_S:.0f}s; the mic path has stalled", file=sys.stderr)
      return EXIT_ERROR
    detected = wait_task.result()
    if not detected:
      print("wakeword_detect: capture ended without a detection", file=sys.stderr)
      return EXIT_ERROR
    try:
      confirmed = await asyncio.wait_for(_confirmed(listener), timeout=CONFIRM_TAIL_S + 3.0)
    except asyncio.TimeoutError:
      confirmed = False
    if confirmed:
      print("wakeword_detect: wake word confirmed", file=sys.stderr)
      return EXIT_WAKE
    print("wakeword_detect: detection not confirmed (no speech in the confirmation window)", file=sys.stderr)
    return EXIT_UNCONFIRMED
  finally:
    try:
      await listener.aclose()
    except Exception:  # noqa: BLE001
      pass
    source.close()
    try:
      detector.close()
    except Exception:  # noqa: BLE001
      pass


def main() -> int:
  problem = _guard_problem()
  if problem is not None:
    print(f"wakeword_detect: refusing to start: {problem}", file=sys.stderr)
    return EXIT_GUARD
  problem = _start_lifeline()
  if problem is not None:
    print(f"wakeword_detect: refusing to start: {problem}", file=sys.stderr)
    return EXIT_GUARD
  problem = _check_sdk_surface()
  if problem is not None:
    print(f"wakeword_detect: refusing to start: {problem}", file=sys.stderr)
    return EXIT_ERROR
  try:
    return asyncio.run(_run())
  except KeyboardInterrupt:
    return 130
  except Exception as e:  # noqa: BLE001 -- the supervisor classifies exits; keep the log to the class
    print(f"wakeword_detect: failed ({type(e).__name__})", file=sys.stderr)
    return EXIT_ERROR


if __name__ == "__main__":
  _rc = main()
  # os._exit, not sys.exit: asyncio.run's teardown joins the
  # default executor, and a stray blocked queue.get worker could
  # stall the exit for minutes -- a detector that has DECIDED
  # (wake, unconfirmed, error) but cannot exit would wedge the
  # supervisor's handoff silently. The decision is the contract;
  # nothing after it needs cleanup.
  sys.stdout.flush()
  sys.stderr.flush()
  os._exit(_rc)
