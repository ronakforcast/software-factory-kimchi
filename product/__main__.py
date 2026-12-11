"""Run the loopback control plane with python3 -m product."""

import argparse
from pathlib import Path
import threading
import webbrowser

from .db import DEFAULT_DB_PATH
from .server import DEFAULT_PORT, create_server


def _open_browser(url):
    try:
        webbrowser.open(url)
    except Exception:
        # A missing or broken browser must not stop the local server.
        pass


def main():
    parser = argparse.ArgumentParser(description="Serve Kimchi Factory on localhost")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="HTTP port (default: %(default)s)")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH, help="Path to the SQLite database")
    parser.add_argument("--no-browser", action="store_true", help="Do not open a browser on startup")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    with create_server(port=args.port, db_path=args.db) as server:
        server.start_engine()
        host, port = server.server_address
        url = f"http://{host}:{port}/"
        print(f"Kimchi Factory: {url}", flush=True)
        if not args.no_browser:
            threading.Thread(target=_open_browser, args=(url,), daemon=True).start()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
