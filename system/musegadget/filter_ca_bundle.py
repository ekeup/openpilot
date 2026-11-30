#!/usr/bin/env python3
"""Write the Muse Gadget service's CA bundle: the system bundle minus
the roots the SDK distrusts.

The SDK refuses to connect while the system trust store trusts a
compromised root (musegadget.tls.COMPROMISED_ROOTS), and AGNOS's
ca-certificates still ships one. The root filesystem is read-only, so
the store cannot be updated in place. Instead the daemon points
OpenSSL at this filtered bundle via SSL_CERT_FILE (with an empty
SSL_CERT_DIR): the system bundle as it stands, minus the distrusted
roots. The daemon regenerates it whenever the system bundle changes,
so trust keeps following the system store.

Run with the SDK venv's python (by setup_musegadget.sh and by
musegadgetd), so the drop list is the pinned SDK's own
musegadget.tls.distrusted_name and moves with the pin.
Usage: filter_ca_bundle.py <output path>
"""
import os
import ssl
import sys
import tempfile
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding

from musegadget import tls


def main() -> int:
  if len(sys.argv) != 2:
    print("usage: filter_ca_bundle.py <output path>", file=sys.stderr)
    return 2
  out = Path(sys.argv[1])

  # The source is the system store. An inherited SSL_CERT_FILE (the
  # daemon's environment carries one, pointing at our own output)
  # must not redirect the read to the filtered bundle itself.
  os.environ.pop("SSL_CERT_FILE", None)
  os.environ.pop("SSL_CERT_DIR", None)
  cafile = ssl.get_default_verify_paths().cafile
  if not cafile:
    print("filter_ca_bundle: OpenSSL reports no default CA file", file=sys.stderr)
    return 1

  certs = x509.load_pem_x509_certificates(Path(cafile).read_bytes())
  kept, dropped = [], []
  for cert in certs:
    name = tls.distrusted_name(cert.public_bytes(Encoding.DER))
    if name:
      dropped.append(name)
    else:
      kept.append(cert.public_bytes(Encoding.PEM))

  if not kept:
    print("filter_ca_bundle: filtering would empty the bundle; refusing", file=sys.stderr)
    return 1

  # Atomic write: a truncated bundle would pass an existence check
  # while quietly trusting fewer roots.
  with tempfile.NamedTemporaryFile(dir=out.parent, delete=False) as tmp:
    tmp.write(b"".join(kept))
    tmp_path = Path(tmp.name)
  os.chmod(tmp_path, 0o644)
  os.replace(tmp_path, out)

  print(f"filter_ca_bundle: kept {len(kept)} roots, dropped {len(dropped)} distrusted: "
        f"{', '.join(sorted(set(dropped))) or 'none'}")
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
