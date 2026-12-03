"""flaky: a fault-injecting proxy between your `ledger` CLI and your Ledgerlite server (FND-11, FND-12).

    python run.py flaky --upstream 8080 --port 9000 --rate 0.3
    LEDGER_URL=http://127.0.0.1:9000 ./run.sh ledger transfer --from bob --to alice --amount 1.00

With --rate 0.3, 30% of requests get one of the faults below, the rest pass through. --fault picks one
fault for every request instead. Each request is printed as it happens, with its Idempotency-Key, so you
can watch your client retry.

  drop-before   reset the connection; the server never sees the request
  drop-after    forward it, let the server answer, then reset the connection: applied, but you can't know
  503           answer 503 itself                    429  answer 429 with Retry-After: 1 itself
  slow          hold the server's answer for 300 ms  504-after  forward, then answer 504 instead

The checks use the same proxy (course/checks/harness/flaky.py). Standard library only.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "checks"))

from harness.flaky import FAULTS, Flaky  # noqa: E402


def main() -> int:
    p = argparse.ArgumentParser(prog="flaky", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--upstream", type=int, required=True, help="your server's port")
    p.add_argument("--port", type=int, default=9000, help="where flaky listens (default 9000)")
    p.add_argument("--rate", type=float, default=0.3, help="share of requests that get a fault (default 0.3)")
    p.add_argument("--fault", choices=FAULTS, help="give every request this fault")
    p.add_argument("--seed", type=int)
    a = p.parse_args()
    decide = (lambda ev: a.fault) if a.fault else None
    proxy = Flaky(a.upstream, rate=a.rate, seed=a.seed, decide=decide, listen_port=a.port)
    print(f"flaky: listening on {proxy.url}, forwarding to 127.0.0.1:{a.upstream}. Ctrl-C to stop.", flush=True)
    seen = 0
    try:
        while True:
            events = proxy.snapshot()
            for e in events[seen:]:
                up = f" -> server {e.upstream}" if e.upstream else ""
                print(f"{time.strftime('%H:%M:%S')}  {e.method} {e.path}  key={e.key}  {e.fault}{up}", flush=True)
            seen = len(events)
            time.sleep(0.1)
    except KeyboardInterrupt:
        proxy.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
