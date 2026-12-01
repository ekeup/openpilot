#!/usr/bin/env python3
"""Entry point for the wake-word voice client.

Run by musegadgetwakewordd under the wake-word venv's python (the
one with the musegadget package and sounddevice installed). The
supervisor passes the leased VM's ID and the wake sensitivity in
the environment rather than on the command line: openpilot's
proclogd records every process's cmdline into the device logs,
and the VM ID should not ride along there. This file's own path
is all that appears.

Everything else is the SDK's own CLI: main() here is the same
entry the `musegadget` console script runs, with the same
arguments the supervisor would have put on the command line.
"""
import os
import sys

from musegadget.cli import main

if __name__ == "__main__":
  argv = ["voice-call",
          "--vm-id", os.environ["MUSEGADGET_VM_ID"],
          "--live", "--wake-word",
          "--wake-sensitivity", os.environ.get("MUSEGADGET_WAKE_SENSITIVITY", "default")]
  sys.exit(main(argv))
