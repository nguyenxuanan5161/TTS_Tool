"""Local-only launcher for Vbee Semi-Auto Token Harvester (127.0.0.1:5066)."""

import os
import threading
import webbrowser

from harvester.app import create_harvester_app


def main() -> None:
    port = int(os.getenv("HARVESTER_PORT", "5066"))
    host = "127.0.0.1"
    url = f"http://{host}:{port}"
    app = create_harvester_app()

    print("=" * 64)
    print(f"  Vbee Token Harvester (Local) dang chay tai: {url}")
    print("  Chi chay cuc bo tren may ca nhan - khong ket noi toi VPS.")
    print("  Nhan Ctrl+C de dung.")
    print("=" * 64)

    if os.getenv("HARVESTER_OPEN_BROWSER", "1").lower() not in ("0", "false", "no"):
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()

    app.run(host=host, port=port, debug=False, threaded=True, use_reloader=False)


if __name__ == "__main__":
    main()
