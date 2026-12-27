"""Sandbox entrypoint for predicted-forex-week-01 (Arunika Forex Quality).

The grader sandbox runs offline with no secrets; the only scored
artifact is the bind file, so this copies PREDICTED.json from the
repository mount to the output directory byte for byte. The live
trading bot is bot.py, which runs on the entrant's own machine.
"""

import os
import shutil


def main():
    source = "/bot/PREDICTED.json"
    if not os.path.exists(source):
        source = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "PREDICTED.json")
    os.makedirs("/output", exist_ok=True)
    shutil.copyfile(source, "/output/PREDICTED.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
