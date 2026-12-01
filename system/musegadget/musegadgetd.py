#!/usr/bin/env python3
"""Launcher for the Muse Gadgets Linux SDK service (musegadget).

The SDK (facebookincubator/muse-gadget-sdk) normally installs under
/opt/musegadget with a systemd unit and state in /var/lib/musegadget.
AGNOS has a read-only root filesystem, so on this device the SDK is
anchored under /data/musegadget instead (installed once by
system/musegadget/setup_musegadget.sh) and supervised by the manager
through this process, gated on the MuseGadgetEnabled param.

The service process runs as the manager's own user. Commands Muse
sends are dropped by the SDK to the unprivileged comma account via
MUSEGADGET_RUN_AS, never run as the service account. Everything under
/data/musegadget is owned by comma, so the state dir stays readable
and writable whichever of root or comma the manager runs as.

Two startup gates are checked here instead of letting the SDK hit
them itself, because the manager restarts a dead process and the
SDK's refusal exit (78) would loop:
- No install yet: wait for setup_musegadget.sh to land. Enabling the
  param before running setup is then harmless.
- Trust store: the SDK refuses to connect while the system store
  trusts a compromised root, and AGNOS's store does. The daemon
  points OpenSSL at a filtered bundle next to the install
  (SSL_CERT_FILE / SSL_CERT_DIR), regenerating it with
  filter_ca_bundle.py whenever the system bundle is newer, and
  pre-checks it with the SDK's own tls check -- waiting and logging
  rather than execing into the refusal if anything is unusable,
  including a broken venv (whose failure is reported, not raised).

The process is registered with restart_if_crash, so if the SDK exits
while the param stays on, the manager starts it again; the SDK's own
reconnect loop makes exits rare, and an unpaired service simply waits.

This module is imported by the manager at every start, so imports
stay minimal (stdlib plus swaglog) with no side effects; all work
happens in main().
"""
import os
import ssl
import subprocess
import time

from openpilot.common.swaglog import cloudlog

MUSEGADGET_ROOT = "/data/musegadget"
RUN_AS = "comma"
POLL_S = 30

TRUST_CHECK = "from musegadget import tls; raise SystemExit(tls.trust_store_problem() or 0)"


def gadget_env() -> dict:
  env = dict(os.environ)
  # /run and /var/lib are on the read-only root fs; keep the runtime
  # socket and all persistent state (identity, pairing, SDK token)
  # under /data, next to the install.
  env["MUSEGADGET_STATE_DIR"] = os.path.join(MUSEGADGET_ROOT, "state")
  env["MUSEGADGET_SOCKET"] = os.path.join(MUSEGADGET_ROOT, "musegadget.sock")
  env["MUSEGADGET_COMMANDS_DIR"] = os.path.join(MUSEGADGET_ROOT, "commands.d")
  env["MUSEGADGET_RUN_AS"] = RUN_AS
  env["PYTHONUNBUFFERED"] = "1"
  # The filtered trust store (see filter_ca_bundle.py). It leaks to
  # the commands Muse sends, which is fine: it is the correct store.
  env["SSL_CERT_FILE"] = os.path.join(MUSEGADGET_ROOT, "ca-bundle.crt")
  env["SSL_CERT_DIR"] = os.path.join(MUSEGADGET_ROOT, "ca-dir")
  return env


def _last_line(text: str) -> str:
  lines = [line for line in text.strip().splitlines() if line.strip()]
  return lines[-1] if lines else ""


def _refresh_bundle(env: dict, python: str) -> str | None:
  """Regenerate the filtered CA bundle if it is missing or the system
  bundle is newer. Returns a problem string, or None when fresh."""
  bundle = env["SSL_CERT_FILE"]
  source = ssl.get_default_verify_paths().cafile
  try:
    if os.path.isfile(bundle) and (source is None or os.path.getmtime(bundle) >= os.path.getmtime(source)):
      return None
  except OSError:
    pass  # fall through and try to regenerate
  script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "filter_ca_bundle.py")
  clean_env = {k: v for k, v in env.items() if not k.startswith("SSL_CERT")}
  try:
    regen = subprocess.run([python, script, bundle], env=clean_env, capture_output=True, text=True, timeout=60)
  except (OSError, subprocess.TimeoutExpired) as e:
    return f"CA bundle refresh could not run: {e}"
  if regen.returncode != 0:
    return f"CA bundle refresh failed: {_last_line(regen.stderr)}"
  cloudlog.info("musegadgetd: %s", _last_line(regen.stdout))
  return None


def startup_problem(env: dict) -> str | None:
  cli = os.path.join(MUSEGADGET_ROOT, "venv", "bin", "musegadget")
  if not os.access(cli, os.X_OK):
    return f"no Muse Gadget install at {MUSEGADGET_ROOT} yet; run system/musegadget/setup_musegadget.sh"
  python = os.path.join(MUSEGADGET_ROOT, "venv", "bin", "python")

  problem = _refresh_bundle(env, python)
  if problem is not None:
    return problem

  try:
    check = subprocess.run([python, "-c", TRUST_CHECK], env=env, capture_output=True, text=True, timeout=60)
  except (OSError, subprocess.TimeoutExpired) as e:
    return f"trust store check could not run: {e}"
  if check.returncode != 0:
    return f"trust store not usable: {_last_line(check.stderr)}"
  return None


def _maybe_apply_bt_audio() -> None:
  """Best-effort Bluetooth audio apply (phone-class presentation
  + bluealsa hfp-ag), once at this service's start, when
  MuseGadgetBtAudioEnabled is set. Never gates the service: the
  wake supervisor verifies the result itself before launching and
  retries the apply from its own gate. Skipped while a guarded
  wake client is alive -- the apply may restart bluetoothd, which
  would drop the client's hands-free link mid-listen."""
  try:
    from openpilot.common.params import Params
    raw = Params().get("MuseGadgetBtAudioEnabled")
    if isinstance(raw, bytes):
      raw = raw.decode("utf-8", "replace")
    if not (isinstance(raw, str) and raw.strip() == "1"):
      return
    from openpilot.system.musegadget import btaudio
    client_pidfile = os.path.join(MUSEGADGET_ROOT, "wakeword", "bt-client.pid")
    try:
      with open(client_pidfile) as f:
        pid = int(f.read().strip())
      with open(f"/proc/{pid}/cmdline", "rb") as f:
        if "wakeword_voice_call" in f.read().decode("utf-8", "replace"):
          cloudlog.info("musegadgetd: bluetooth audio apply skipped; a guarded voice client is running")
          return
    except (OSError, ValueError):
      pass
    out = subprocess.run(["sudo", "-n", btaudio.ROOT_APPLY], capture_output=True, text=True, timeout=180)
    for line in (out.stdout + out.stderr).strip().splitlines():
      if line.strip():
        cloudlog.info("musegadgetd: %s", line.strip())
    if out.returncode != 0:
      cloudlog.warning("musegadgetd: bluetooth audio apply failed rc=%s; the wake supervisor will retry", out.returncode)
  except Exception:
    cloudlog.exception("musegadgetd: bluetooth audio apply attempt failed; continuing")


def main() -> None:
  _maybe_apply_bt_audio()
  env = gadget_env()
  last_problem = None
  while (problem := startup_problem(env)) is not None:
    if problem != last_problem:
      cloudlog.warning("musegadgetd: waiting: %s", problem)
      last_problem = problem
    time.sleep(POLL_S)

  cli = os.path.join(MUSEGADGET_ROOT, "venv", "bin", "musegadget")
  cloudlog.info("musegadgetd: starting Muse Gadget service from %s (commands run as %s)", MUSEGADGET_ROOT, RUN_AS)
  os.execvpe(cli, [cli, "run"], env)


if __name__ == "__main__":
  main()
