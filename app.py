"""
PowerTopo AI — One-Command Local Launcher.

Usage:
  python app.py
  python app.py --port 8765 --no-browser
"""

import argparse
import threading
import time
import webbrowser

from backend.api.server import run_server


def main() -> None:
    parser = argparse.ArgumentParser(description="PowerTopo AI Interactive Workbench")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765)")
    parser.add_argument("--no-browser", action="store_true", help="Do not automatically open web browser")
    args = parser.parse_args()

    url = f"http://{args.host}:{args.port}"
    if not args.no_browser:
        def _open():
            time.sleep(0.8)
            webbrowser.open(url)
        threading.Thread(target=_open, daemon=True).start()

    run_server(host=args.host, port=args.port)


if __name__ == "__main__":
    main()
