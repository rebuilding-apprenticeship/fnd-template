"""kvd: your key-value server (FND-01). This starter only parses arguments and opens the socket.

Run with: python3 src/kvd.py --port 7070 --data-dir ./data
"""

import argparse
import socket


def main() -> None:
    parser = argparse.ArgumentParser(prog="kvd")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--data-dir", required=True)
    args = parser.parse_args()

    server = socket.create_server(("127.0.0.1", args.port))
    print(f"kvd listening on 127.0.0.1:{args.port}", flush=True)
    while True:
        conn, _ = server.accept()
        # Your protocol starts here. How will you handle more than one client at a time?
        conn.close()


if __name__ == "__main__":
    main()
