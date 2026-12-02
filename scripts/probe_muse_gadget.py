"""Send one synthetic message to the owner's Muse through a paired Linux gadget."""

import argparse
import secrets
import subprocess
import sys
import uuid


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    session_id = str(uuid.uuid4())
    marker = "MLAI-MUSE-" + secrets.token_hex(12)
    print(f"Side chat {session_id} · expected reply {marker}", flush=True)
    try:
        result = subprocess.run(
            ["musegadget", "send-user-msg", "--session-id", session_id, "--wait", "90", "-"],
            input=f"Reply with exactly {marker}. Use no tools.".encode("ascii"),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=130,
            check=False,
        )
    except FileNotFoundError:
        print("Muse Gadget SDK CLI unavailable. Run this on the paired Linux gadget.")
        return 2
    except (subprocess.TimeoutExpired, OSError):
        print("Delivery unconfirmed. Check the side chat in Muse before another probe.")
        return 1
    if result.returncode != 0:
        print("No complete reply confirmed. Check Muse and the local gadget service.")
        return 1
    if result.stdout.strip() != marker.encode("ascii"):
        print("The complete reply did not match the marker.")
        return 1
    print("Muse returned the expected reply in the test side chat.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
