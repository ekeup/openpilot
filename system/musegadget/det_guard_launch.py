#!/usr/bin/python3
"""Guard launcher for the Bluetooth-mode wake-word detector.

Callers always invoke this through an explicit interpreter
(/usr/bin/python3 -I -B <path>): a shebang cannot carry the -I -B
flags (the kernel passes everything after the interpreter path as
one argument), and the isolation is worth having -- no caller
environment or script directory influences the root phase.

Run as root (via sudo, from the root-owned copy of this file under
/data/musegadget-root) by the wake-word supervisor for each
detector launch while MuseGadgetBtAudioEnabled is set. It is the
capture-only sibling of snd_guard_launch.py: where that launcher
makes the comma's sound hardware UNREACHABLE for the voice
client, this one makes exactly the capture path reachable for
the detector and nothing else:

- a private mount namespace is created; a staging directory
  (/data/musegadget-root/capture-snd, root-owned, holding only
  placeholder files) gets the real capture node (pcmC0D0c) and
  control node (controlC0) bind-mounted onto its placeholders,
  and the staging directory is then bind-mounted over /dev/snd.
  The detector's /dev/snd therefore contains exactly those two
  nodes: PortAudio can enumerate and open the microphone, and
  any playback probe or open fails with ENOENT instead of racing
  soundd -- "capture-only" true by construction, not by the
  detector's good behaviour;
- PR_SET_NO_NEW_PRIVS is set before the privilege drop, so the
  detector and its descendants cannot regain anything through a
  setuid binary (sudo included);
- only then does the process drop to the comma account and exec
  the detector (the wake venv's python on the fork's
  wakeword_detect.py, both compiled in below -- nothing about
  the target comes from the caller).

The child's environment arrives as JSON on stdin (written by the
supervisor through the shim): data only, validated as str->str
with identifier keys. The launcher's own environment is sudo's
reset one plus this interpreter's -I isolation, so nothing the
caller controls executes while this process is still root.

Honest scope, same as the client guard (Claude's design review,
2026-11-30): this contains accidents and SDK bugs -- an
enumeration probe, a playback open by mistake. It is not a
boundary against hostile code running as comma: the comma
account holds passwordless sudo on this device by design, and
same-uid /proc/<pid>/root paths exist. Erik's rule is about the
gadget's audio paths, and for those this is fail-closed: any
failure here exits nonzero (70-79) before the exec, and the
supervisor never falls back to a direct launch.

Exit codes: 70 usage/stdin, 71 environment invalid, 72 namespace
or mount failed, 73 privilege drop failed, 74 pidfile failed,
75 selftest failed. A successful launch execs, so the detector's
own exit status replaces this process's.
"""

from __future__ import annotations
import ctypes
import json
import os
import pwd
import re
import signal
import sys

WAKE_PYTHON = "/data/musegadget/venv-wakeword/bin/python"
DETECT = "/data/openpilot/system/musegadget/wakeword_detect.py"
WAKE_DIR = os.path.dirname(DETECT)
CAPTURE_SND = "/data/musegadget-root/capture-snd"
CAPTURE_NODES = ("controlC0", "pcmC0D0c")
CLIENT_PIDFILE = "/data/musegadget/wakeword/det-client.pid"
RUN_AS = "comma"
MAX_ENV_BYTES = 65536
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

CLONE_NEWNS = 0x00020000
MS_BIND = 4096
MS_REC = 16384
MS_PRIVATE = 262144
PR_SET_NO_NEW_PRIVS = 38

_libc = ctypes.CDLL("libc.so.6", use_errno=True)
_libc.mount.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_ulong, ctypes.c_void_p]
_libc.mount.restype = ctypes.c_int
_libc.unshare.argtypes = [ctypes.c_int]
_libc.unshare.restype = ctypes.c_int
_libc.prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]
_libc.prctl.restype = ctypes.c_int


def _fail(code: int, message: str) -> int:
  print(f"det_guard_launch: {message}", file=sys.stderr)
  return code


def _mount(source, target, flags) -> None:
  if _libc.mount(
      source.encode() if source else None,
      target.encode(),
      None,
      flags,
      None,
  ) != 0:
    err = ctypes.get_errno()
    raise OSError(err, f"mount({source} -> {target}) failed: {os.strerror(err)}")


def _read_env() -> dict:
  raw = sys.stdin.buffer.read(MAX_ENV_BYTES + 1)
  if len(raw) > MAX_ENV_BYTES:
    raise ValueError("environment payload too large")
  env = json.loads(raw.decode("utf-8"))
  if not isinstance(env, dict):
    raise ValueError("environment payload is not an object")
  for key, value in env.items():
    if not isinstance(key, str) or not ENV_KEY_RE.match(key):
      raise ValueError(f"bad environment key: {key!r}")
    if not isinstance(value, str) or "\0" in value:
      raise ValueError(f"bad environment value for {key}")
  return env


def _prepare_namespace() -> None:
  if _libc.unshare(CLONE_NEWNS) != 0:
    err = ctypes.get_errno()
    raise OSError(err, f"unshare(CLONE_NEWNS) failed: {os.strerror(err)}")
  _mount(None, "/", MS_REC | MS_PRIVATE)
  # Bind each real node onto its staging placeholder first, then
  # the staging directory over /dev/snd: inside this namespace
  # /dev/snd holds exactly the capture and control nodes, and the
  # host's /dev/snd (and its other nodes) are untouched.
  for node in CAPTURE_NODES:
    _mount(os.path.join("/dev/snd", node), os.path.join(CAPTURE_SND, node), MS_BIND)
  # MS_REC matters: the node binds above are submounts of the
  # staging directory, and a plain bind of the directory would
  # copy only its top level -- the empty placeholder files, not
  # the devices bound onto them.
  _mount(CAPTURE_SND, "/dev/snd", MS_BIND | MS_REC)


def _drop_privileges() -> None:
  pw = pwd.getpwnam(RUN_AS)
  if _libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
    err = ctypes.get_errno()
    raise OSError(err, f"prctl(PR_SET_NO_NEW_PRIVS) failed: {os.strerror(err)}")
  try:
    groups = os.getgrouplist(RUN_AS, pw.pw_gid)
  except Exception:
    groups = [pw.pw_gid]
  os.setgroups(groups)
  os.setgid(pw.pw_gid)
  os.setuid(pw.pw_uid)
  if os.getuid() != pw.pw_uid or os.geteuid() != pw.pw_uid:
    raise OSError("still privileged after setuid")
  try:
    os.setuid(0)
    raise OSError("setuid(0) unexpectedly succeeded after the drop")
  except PermissionError:
    pass
  # The credential change above cleared the process's dumpable
  # flag (the kernel does that on any privilege transition), which
  # would make /proc/<pid> root-owned and blind the supervisor's
  # fd scan. The process is now fully unprivileged -- same uid as
  # every other gadget process, no capabilities, no-new-privs --
  # so restoring dumpable returns it to the ordinary same-uid
  # visibility every comma process has.
  if _libc.prctl(4, 1, 0, 0, 0) != 0:  # PR_SET_DUMPABLE
    raise OSError("could not restore dumpable after the drop")
  with open("/proc/self/status") as f:
    status = f.read()
  for line in status.splitlines():
    if line.startswith("CapEff:") and int(line.split()[1], 16) != 0:
      raise OSError("capabilities survived the privilege drop")
    if line.startswith("NoNewPrivs:") and line.split()[1] != "1":
      raise OSError("NoNewPrivs is not set after the drop")


def _write_pidfile() -> None:
  fd = os.open(CLIENT_PIDFILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
  try:
    os.write(fd, f"{os.getpid()}\n".encode())
    pw = pwd.getpwnam(RUN_AS)
    os.fchown(fd, pw.pw_uid, pw.pw_gid)
  finally:
    os.close(fd)


def _selftest() -> int:
  """The same namespace + drop path as a real launch, then proof:
  /dev/snd holds exactly the capture and control nodes, the
  capture node is the real ALSA device, a playback open fails
  with ENOENT (the node does not exist here -- the open is a
  name check, it cannot touch soundd), the uid is comma's, and
  escalation is closed. (Setup checks beforehand that /dev/snd
  is NON-empty in this namespace, so the test is not vacuous.)"""
  import stat as stat_mod

  try:
    _prepare_namespace()
  except OSError as e:
    return _fail(72, str(e))
  try:
    _drop_privileges()
  except (OSError, KeyError) as e:
    return _fail(73, str(e))
  try:
    if sorted(os.listdir("/dev/snd")) != sorted(CAPTURE_NODES):
      return _fail(75, f"/dev/snd inside the guard is not exactly the capture set: {sorted(os.listdir('/dev/snd'))}")
    st = os.stat("/dev/snd/pcmC0D0c")
    if not stat_mod.S_ISCHR(st.st_mode) or os.major(st.st_rdev) != 116:
      return _fail(75, "the capture node inside the guard is not the ALSA capture device")
    try:
      fd = os.open("/dev/snd/pcmC0D0p", os.O_RDWR)
      os.close(fd)
      return _fail(75, "the playback node OPENED inside the capture-only guard (BAD)")
    except OSError as e:
      if e.errno != 2:  # ENOENT is the proof; anything else is ambiguous
        return _fail(75, f"playback open failed with an unexpected error: {e}")
    # And the capture node must actually OPEN, not just exist:
    # presence + major number cannot catch a nodev/EACCES failure
    # on the bind-mounted node. O_NONBLOCK so the open never
    # waits on the device; closed immediately, nothing is read.
    # Run at install time, when nothing should hold the mic --
    # EBUSY here means the moment is wrong, and says so.
    try:
      fd = os.open("/dev/snd/pcmC0D0c", os.O_RDONLY | os.O_NONBLOCK)
      os.close(fd)
    except OSError as e:
      if e.errno == 16:  # EBUSY
        return _fail(75, "the capture node is busy (something holds the mic -- run setup with the ignition off and the wake feature off)")
      return _fail(75, f"the capture node does not open inside the guard: {e}")
    if os.getuid() != pwd.getpwnam(RUN_AS).pw_uid:
      return _fail(75, "uid is not the comma account's")
  except OSError as e:
    return _fail(75, str(e))
  print("det_guard_launch selftest: PASS (/dev/snd = capture + control only, playback absent, capture opens, uid dropped, no-new-privs set)")
  return 0


def main() -> int:
  # Bound the root phase: a hung launcher cannot be signalled by
  # the comma supervisor (EPERM), so it must not hang forever. The
  # alarm is cleared before the exec -- pending alarms survive
  # execve and would kill the detector.
  signal.alarm(30)
  if sys.argv[1:] == ["--selftest"]:
    return _selftest()
  if len(sys.argv) != 1:
    return _fail(70, "usage: det_guard_launch.py [--selftest]; the child environment arrives on stdin")
  try:
    env = _read_env()
  except (ValueError, UnicodeDecodeError) as e:
    return _fail(71, f"invalid environment payload: {e}")
  # stdin has been consumed; the detector gets /dev/null instead.
  devnull = os.open("/dev/null", os.O_RDONLY)
  os.dup2(devnull, 0)
  try:
    _prepare_namespace()
  except OSError as e:
    return _fail(72, str(e))
  try:
    _write_pidfile()
  except OSError as e:
    return _fail(74, str(e))
  try:
    _drop_privileges()
  except (OSError, KeyError) as e:
    return _fail(73, str(e))
  try:
    os.chdir(WAKE_DIR)
    os.umask(0o022)
    signal.alarm(0)
    os.execve(WAKE_PYTHON, [WAKE_PYTHON, DETECT], env)
  except OSError as e:
    return _fail(70, f"exec failed: {e}")
  return _fail(70, "execve returned")  # unreachable


if __name__ == "__main__":
  sys.exit(main())
