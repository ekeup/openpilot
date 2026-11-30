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

If the install does not exist yet, main() waits for it instead of
exiting: enabling the param before running setup is then harmless,
and the service starts on its own once setup lands. The process is
registered with restart_if_crash, so if the SDK exits while the param
stays on, the manager starts it again; the SDK's own reconnect loop
makes exits rare, and an unpaired service simply waits.

This module is imported by the manager at every start, so imports
stay minimal (stdlib plus swaglog) with no side effects; all work
happens in main().
"""
import os
import time

from openpilot.common.swaglog import cloudlog

MUSEGADGET_ROOT = "/data/musegadget"
RUN_AS = "comma"
INSTALL_POLL_S = 30


def main() -> None:
  cli = os.path.join(MUSEGADGET_ROOT, "venv", "bin", "musegadget")
  if not os.access(cli, os.X_OK):
    cloudlog.warning("musegadgetd: no Muse Gadget install at %s yet; waiting for setup_musegadget.sh", MUSEGADGET_ROOT)
    while not os.access(cli, os.X_OK):
      time.sleep(INSTALL_POLL_S)

  env = dict(os.environ)
  # /run and /var/lib are on the read-only root fs; keep the runtime
  # socket and all persistent state (identity, pairing, SDK token)
  # under /data, next to the install.
  env["MUSEGADGET_STATE_DIR"] = os.path.join(MUSEGADGET_ROOT, "state")
  env["MUSEGADGET_SOCKET"] = os.path.join(MUSEGADGET_ROOT, "musegadget.sock")
  env["MUSEGADGET_COMMANDS_DIR"] = os.path.join(MUSEGADGET_ROOT, "commands.d")
  env["MUSEGADGET_RUN_AS"] = RUN_AS
  env["PYTHONUNBUFFERED"] = "1"

  cloudlog.info("musegadgetd: starting Muse Gadget service from %s (commands run as %s)", MUSEGADGET_ROOT, RUN_AS)
  os.execvpe(cli, [cli, "run"], env)


if __name__ == "__main__":
  main()
