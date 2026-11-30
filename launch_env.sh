#!/usr/bin/env bash

export OMP_NUM_THREADS=1
export MKL_NUM_THREADS=1
export NUMEXPR_NUM_THREADS=1
export OPENBLAS_NUM_THREADS=1
export VECLIB_MAXIMUM_THREADS=1

# models get lower priority than ui
# - ui is ~5ms
# - modeld is 20ms
# - DM is 10ms
# in order to run ui at 60fps (16.67ms), we need to allow
# it to preempt the model workloads. we have enough
# headroom for this until ui is moved to the CPU.
export QCOM_PRIORITY=12

if [ -z "$AGNOS_VERSION" ]; then
  export AGNOS_VERSION="19.8.1"
fi

# loggerd links against ffmpeg libraries (libavformat.so.61,
# libavcodec.so.61, libavutil.so.59) that AGNOS 19.8.1 does not ship
# system-wide; they are in the venv's ffmpeg install, so add that
# directory to the loader path inherited by every launched process.
# It is appended, not prepended: the loader only falls back to it for
# sonames the system does not provide, so it can never shadow a
# system library.
export LD_LIBRARY_PATH="${LD_LIBRARY_PATH:+$LD_LIBRARY_PATH:}/usr/local/venv/lib/python3.12/site-packages/ffmpeg/install/lib"

export STAGING_ROOT="/data/safe_staging"
