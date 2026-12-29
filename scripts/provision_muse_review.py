"""Write only password hashes to a private web-only env file outside the checkout."""
import argparse
import base64
import getpass
import os
from pathlib import Path
import sys
import tempfile
import warnings

from django.contrib.auth.hashers import PBKDF2PasswordHasher


def encode_passwords(passwords):
    """Encode Django's salted hash strings so Compose cannot expand dollar signs."""
    if (len(passwords) != 2 or passwords[0] == passwords[1]
            or any(not 24 <= len(p) <= 128 or not p.isascii() or not p.isprintable() or " " in p for p in passwords)):
        raise ValueError("Provide two distinct 24–128 character passwords without whitespace.")
    hasher = PBKDF2PasswordHasher()
    encoded = ":".join(hasher.encode(p, hasher.salt()) for p in passwords)
    return base64.b64encode(encoded.encode("ascii")).decode("ascii")


def install(passwords, path):
    if not path.is_absolute() or path.resolve().is_relative_to(Path(__file__).resolve().parents[1]):
        raise ValueError("Choose an absolute path outside the checkout.")
    encoded = encode_passwords(passwords)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.parent.stat().st_uid != os.geteuid() or path.parent.stat().st_mode & 0o077:
        raise ValueError("Use an owner-only directory.")
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as output:
        try:
            output.write(f"MLAI_MCP_MUSE_REVIEW_PASSWORDS={encoded}\n")
            output.flush()
            os.replace(output.name, path)
        finally:
            Path(output.name).unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--stdin", action="store_true", help="Read two lines from a protected pipe.")
    args = parser.parse_args()
    try:
        if args.stdin:
            if sys.stdin.isatty():
                raise ValueError("Use a protected pipe or omit --stdin.")
            passwords = sys.stdin.read(512).splitlines()
        else:
            warnings.simplefilter("error", getpass.GetPassWarning)
            passwords = [getpass.getpass(f"Test password {label}: ") for label in ("A", "B")]
        install(passwords, args.output)
    except (OSError, ValueError, EOFError, getpass.GetPassWarning):
        sys.exit("Could not provision the two distinct test logins. Check input and private output directory.")
