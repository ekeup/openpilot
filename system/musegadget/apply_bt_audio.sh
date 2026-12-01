#!/bin/sh
# Fixed-path, no-argument entry to the Bluetooth audio apply.
# Setup installs this wrapper, a copy of btaudio.py, the guard
# launcher and an empty-snd directory under /data/musegadget-root
# (root-owned), and the supervisors invoke THIS path via sudo --
# never a file from the live tree, so a branch checkout cannot
# change what runs as root. The apply itself (phone-class
# presentation + bluealsa hfp-ag) is idempotent and verified by
# read-back; see btaudio.py.
exec /usr/bin/python3 -I -B /data/musegadget-root/btaudio.py --apply
