"""A script of this project that runs beside the service: no window, low priority, and its last words are kept."""
import subprocess
import sys
import threading
from collections import deque
from pathlib import Path

NO_WINDOW, BELOW_NORMAL = 0x08000000, 0x00004000


class Child(subprocess.Popen):
    def __init__(self, script, *args, **more):
        exe = sys.executable.replace("pythonw.exe", "python.exe")
        super().__init__([exe, "-s", str(Path(__file__).with_name(script)), *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         creationflags=NO_WINDOW | BELOW_NORMAL, **more)
        self.errors = deque(maxlen=4)
        self.listener = threading.Thread(target=self.errors.extend, args=(self.stderr,), daemon=True)
        self.listener.start()

    def end(self):
        """Wait for it, or stop it if it hangs. Returns how it ended, for the health log."""
        try:
            self.wait(5)
        except subprocess.TimeoutExpired:
            self.kill()
            self.wait()
        self.listener.join(5)
        for pipe in (self.stdin, self.stdout, self.stderr):
            if pipe:
                pipe.close()
        return f"exit code {self.returncode}. " + b"".join(self.errors).decode("utf-8", "replace").strip()[-300:]
