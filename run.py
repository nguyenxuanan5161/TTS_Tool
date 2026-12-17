import os
import socket
import threading
import webbrowser

from backend.app import create_app


def find_available_port(host: str, preferred_port: int, max_tries: int = 30) -> tuple[int, bool]:
    """Return (available_port, was_changed)."""
    for offset in range(max_tries):
        candidate = preferred_port + offset
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind((host, candidate))
                return candidate, offset > 0
            except OSError:
                continue
    raise RuntimeError(f"Không tìm được cổng trống trong khoảng {preferred_port}-{preferred_port + max_tries - 1}")


def main() -> None:
    app = create_app(start_worker=True)
    cfg = app.extensions["vbee_services"]["config"]
    logger = app.extensions["vbee_services"]["logger"]

    host = cfg.get("server", "host", "127.0.0.1") or "127.0.0.1"
    preferred_port = int(cfg.get("server", "port", 5055))
    auto_open = bool(cfg.get("server", "auto_open_browser", True))
    if os.getenv("VBEE_OPEN_BROWSER", "").lower() in ("0", "false", "no"):
        auto_open = False

    port, changed = find_available_port(host, preferred_port)
    url = f"http://{host}:{port}"

    if changed:
        msg = f"Cổng {preferred_port} đang được sử dụng. Đã tự động chuyển sang cổng khả dụng: {port}"
        print(f"[!] {msg}")
        logger.warning("Server", msg)

    print("=" * 60)
    print(f"  Vbee TTS Tool đã sẵn sàng tại: {url}")
    print("  Nhấn Ctrl+C để dừng máy chủ.")
    print("=" * 60)
    logger.success("Server", f"Máy chủ cục bộ đang lắng nghe tại {url}")

    if auto_open:
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()

    app.run(host=host, port=port, debug=False, threaded=True, use_reloader=False)


if __name__ == "__main__":
    main()
