import socket
import threading
import time

import toga
from toga.style import Pack

from . import pullbox_server as server

PORT = 5000


def _start_server():
    threading.Thread(target=server.cleanup_loop, daemon=True).start()
    server.app.run(host="127.0.0.1", port=PORT, threaded=True, use_reloader=False)


def _wait_for_server(timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        try:
            socket.create_connection(("127.0.0.1", PORT), timeout=0.5).close()
            return
        except OSError:
            time.sleep(0.2)


class Pullbox(toga.App):
    def startup(self):
        threading.Thread(target=_start_server, daemon=True).start()
        _wait_for_server()
        self.main_window = toga.MainWindow(title=self.formal_name)
        self.main_window.content = toga.WebView(
            url=f"http://127.0.0.1:{PORT}/", style=Pack(flex=1)
        )
        self.main_window.show()


def main():
    return Pullbox("Pullbox", "io.github.pullbox")
