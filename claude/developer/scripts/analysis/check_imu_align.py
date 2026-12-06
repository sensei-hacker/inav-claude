#!/usr/bin/env python3
"""Fail if an IMU driver sets gyroAlign from busDev->param without also
setting accAlign from it.

Usage: check_imu_align.py [path/to/inav/src/main/drivers/accgyro]

Exit status 1 and a list of drivers when any gyro-only driver is found.
Drivers that legitimately set a fixed alignment (e.g. accgyro_fake.c) do
not read busDev->param and are not checked.
"""
import re
import sys
from pathlib import Path

GYRO = re.compile(r"\bgyroAlign\s*=\s*[^;]*busDev->param")
ACC = re.compile(r"\baccAlign\s*=\s*[^;]*busDev->param")


def main() -> int:
    root = Path(sys.argv[1] if len(sys.argv) > 1 else "inav/src/main/drivers/accgyro")
    if not root.is_dir():
        print(f"not a directory: {root}", file=sys.stderr)
        return 2

    bad = []
    for path in sorted(root.glob("*.c")):
        text = path.read_text(errors="replace")
        if GYRO.search(text) and not ACC.search(text):
            bad.append(path.name)

    for name in bad:
        print(f"{name}: sets gyroAlign from busDev->param but not accAlign")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
