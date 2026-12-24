#!/usr/bin/env python3
"""Docker healthcheck: is the BBS running and connected to its radio?

server.py watches the radio and writes its verdict to the heartbeat file, along
with the time that verdict expires. A server that hangs stops renewing it.

Don't connect to the radio here. Meshtastic's TCP API keeps one client, so a
second connection disconnects the BBS.
"""

import os
import sys
import time


def check_heartbeat(path):
    """Returns (healthy, reason) for the heartbeat file at path."""
    try:
        with open(path, encoding="utf-8") as f:
            expires_at, status = f.read().strip().split("|")
        remaining = float(expires_at) - time.monotonic()
    except OSError as e:
        return False, f"cannot read the heartbeat: {e}"
    except ValueError:
        return False, f"malformed heartbeat in {path}"

    if not remaining > 0:  # also catches NaN
        return False, f"the server stopped updating its heartbeat ({status}, expired {-remaining:.0f}s ago)"
    return status == "CONNECTED", status


if __name__ == "__main__":
    healthy, reason = check_heartbeat(
        os.environ.get("BBS_HEARTBEAT_PATH", os.path.join("run", "bbs_heartbeat"))
    )
    print(f"{'Healthy' if healthy else 'Unhealthy'}: {reason}")
    sys.exit(0 if healthy else 1)
