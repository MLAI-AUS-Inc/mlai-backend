"""Check Linux memory headroom before a code release adds the second web slot."""

import sys
import time
from pathlib import Path


# Allow 1.25 GiB for four additional web workers during the handoff
# plus 768 MiB for scheduler and startup bursts.
# Swap can absorb colder pages but cannot replace all available RAM.
MIN_AVAILABLE_KIB = 1024 * 1024
MIN_COMBINED_KIB = 2 * 1024 * 1024


def read_headroom():
    """Return reclaimable RAM and unused swap (KiB), rejecting incomplete readings."""
    values = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        name, _, rest = line.partition(":")
        if name in {"MemAvailable", "SwapFree"}:
            amount, unit = rest.split()
            if not amount.isdecimal() or unit != "kB" or name in values:
                raise ValueError("invalid memory reading")
            values[name] = int(amount)
    return values["MemAvailable"], values["SwapFree"]


def main():
    """Wait up to one minute for transient load to pass, then leave the serving slot alone."""
    for attempt in range(13):
        try:
            ram, swap = read_headroom()
        except (OSError, KeyError, ValueError):
            print("Cannot verify handoff capacity from /proc/meminfo. Refusing to add a web slot.", file=sys.stderr)
            return 1
        if ram >= MIN_AVAILABLE_KIB and ram + swap >= MIN_COMBINED_KIB:
            print(f"Web handoff headroom: {ram // 1024} MiB available RAM, {swap // 1024} MiB free swap.")
            return 0
        if attempt < 12:
            time.sleep(5)
    print(f"Insufficient web handoff capacity: {ram // 1024} MiB available RAM, {swap // 1024} MiB free swap. "
          "Need 1024 MiB available RAM and 2048 MiB combined. Check host pressure before retrying.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
