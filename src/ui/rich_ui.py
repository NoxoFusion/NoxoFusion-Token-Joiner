"""rich_ui.py: Clean logging UI for NoxoFusion Token Joiner.

No ANSI cursor manipulation. Logs scroll naturally.
Live stats shown in Windows title bar (via GlobalStats in main.py).
Summary printed at stop().
"""
import atexit
import os
import sys
import time
from datetime import datetime

from rich.console import Console


BANNER = r"""
 ██╗      █████╗ ██████╗  ██████╗██╗  ██╗██╗████████╗████████╗██╗  ██╗
 ██║     ██╔══██╗██╔══██╗██╔════╝██║  ██║██║╚══██╔══╝╚══██╔══╝██║  ██║
 ██║     ███████║██████╔╝██║     ███████║██║   ██║      ██║   ███████║
 ██║     ██╔══██║██╔══██║██║     ██╔══██║██║   ██║      ██║   ██╔══██║
███████╗██║  ██║██████╔╝╚██████╗██║  ██║██║   ██║      ██║   ██║  ██║
╚══════╝╚═╝  ╚═╝╚═════╝  ╚══════╝╚═╝  ╚═╝╚═╝   ╚═╝      ╚═╝   ╚═╝  ╚═╝
                  ── by NoxoFusion ──
"""


class RichUI:
    """Clean logging. No ANSI in-place updates.

    - print_banner(): display banner
    - add_log(): print one log line with timestamp
    - add_joined(): track stats silently
    - start()/stop(): lifecycle (stop prints summary)
    """

    def __init__(self):
        self.console = Console()
        self.stats = {"joined": 0, "failed": 0, "captcha": 0, "invalid": 0, "start": 0.0}
        self._current_token = ""
        self._current_invite = ""
        self._running = False
        self._atexit_registered = False

    def print_banner(self):
        os.system('cls' if os.name == 'nt' else 'clear')
        self.console.print(BANNER, style="bold magenta")

    def start(self):
        self._running = True
        self.stats["start"] = time.time()
        if not self._atexit_registered:
            atexit.register(self._emergency_stop)
            self._atexit_registered = True

    def _emergency_stop(self):
        self._running = False

    def stop(self):
        self._running = False
        elapsed = int(time.time() - self.stats["start"])
        m, s = divmod(elapsed, 60)
        print()
        print(f"  Joined: {self.stats['joined']} | Failed: {self.stats['failed']} | Captcha: {self.stats['captcha']} | Invalid: {self.stats['invalid']} | Time: {m}m {s}s")
        print()

    def add_log(self, message: str, level: str = "info"):
        ts = datetime.now().strftime("%H:%M:%S")
        line = f"[{ts}] {message}"
        try:
            print(line)
        except UnicodeEncodeError:
            # Piped/redirected output on legacy codepages: strip non-ASCII glyphs.
            import re as _re
            print(_re.sub(r"[^\x00-\x7f]", "", line))

    def add_joined(self, server_name: str, status: str = "joined"):
        if status == "joined":
            self.stats["joined"] += 1
        elif status == "failed":
            self.stats["failed"] += 1
        elif status == "captcha":
            self.stats["captcha"] += 1
        elif status == "invalid":
            self.stats["invalid"] += 1

    def set_current_token(self, token_preview: str):
        self._current_token = token_preview

    def set_current_invite(self, invite_code: str):
        self._current_invite = invite_code
