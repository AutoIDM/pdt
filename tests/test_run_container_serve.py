"""run_container.serve: what pdt's threads say reaches the terminal while a web app runs."""

import subprocess
import threading

from pdt import console, run_container


class Server:
    """A web app's server that runs one wait, during which a thread of pdt says something."""

    def __init__(self):
        self.waits = 0

    def wait(self, timeout=None):
        self.waits += 1
        if self.waits == 1:
            said = threading.Thread(target=console.note, args=("eve@example.com may not sign in",))
            said.start()
            said.join()
            raise subprocess.TimeoutExpired("run.py", timeout)
        return 0


def test_a_line_a_thread_prints_shows_while_the_server_still_runs(capsys):
    assert run_container.serve("dash", Server()) == 0
    assert "eve@example.com may not sign in" in capsys.readouterr().out
