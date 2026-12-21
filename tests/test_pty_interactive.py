"""Pseudo-terminal tests for the real interactive terminal UI (POSIX only).

Windows has no stdlib pty module, so these tests run on Linux and macOS. They
drive the real ``heads`` process through a pty: prompt editing, approval keys,
the context display, and exit with Ctrl+D.
"""

from __future__ import annotations

import json
import os
import select
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from tests.helpers import FakeOpenAIServer, text_chunks, tool_chunks

PROJECT_ROOT = Path(__file__).resolve().parents[1]


@unittest.skipIf(os.name == "nt", "POSIX pty is not available on Windows")
class PtyInteractiveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.home = self.root / "home"
        self.repo.mkdir()
        self.home.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def write_config(self, base_url: str, redraw: bool = True) -> None:
        config = {
            "provider": "openai",
            "model": "fake-model",
            "base_url": base_url,
            "api_key": "sk-test",
            "mode": "ask",
            "ui": {
                "color": False,
                "redraw": redraw,
                "spinner": False,
                "logo": False,
                "mouse": False,
                "banner": True,
                "show_usage": False,
            },
            "agent": {"parallel_tools": False},
        }
        (self.home / "config.json").write_text(json.dumps(config), encoding="utf-8")

    def run_session(self, redraw: bool) -> tuple[int, str, list[dict]]:
        import pty

        script = [
            tool_chunks("write", {"path": "note.txt", "content": "hello from pty"}),
            text_chunks("done from pty"),
        ]
        master, slave = pty.openpty()
        try:
            import fcntl
            import struct
            import termios

            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))
        except (ImportError, OSError):
            pass
        output = bytearray()
        pending = bytearray()
        try:
            with FakeOpenAIServer(script) as server:
                self.write_config(server.base_url, redraw=redraw)
                env = dict(os.environ)
                env.update(
                    {
                        "HEADS_HOME": str(self.home),
                        "TERM": "xterm-256color",
                        "PYTHONPATH": str(PROJECT_ROOT),
                    }
                )
                proc = subprocess.Popen(
                    [sys.executable, "-m", "heads", "--cwd", str(self.repo)],
                    cwd=str(self.repo),
                    stdin=slave,
                    stdout=slave,
                    stderr=slave,
                    env=env,
                    close_fds=True,
                )
                os.close(slave)
                slave = -1

                def read_some(timeout: float = 0.2) -> bool:
                    ready, _, _ = select.select([master], [], [], timeout)
                    if not ready:
                        return False
                    try:
                        data = os.read(master, 8192)
                    except OSError:
                        return False
                    if not data:
                        return False
                    output.extend(data)
                    pending.extend(data)
                    return True

                def expect(text: str, timeout: float = 20.0) -> None:
                    deadline = time.monotonic() + timeout
                    marker = text.encode("utf-8")
                    while time.monotonic() < deadline:
                        index = pending.find(marker)
                        if index != -1:
                            del pending[: index + len(marker)]
                            return
                        if proc.poll() is not None:
                            read_some(0.05)
                            index = pending.find(marker)
                            if index != -1:
                                del pending[: index + len(marker)]
                                return
                            self.fail(f"process exited before {text!r}; output:\n{output.decode('utf-8', 'replace')}")
                        read_some(0.2)
                    self.fail(f"timed out waiting for {text!r}; output:\n{output.decode('utf-8', 'replace')}")

                def send(data: bytes) -> None:
                    os.write(master, data)
                    time.sleep(0.1)

                expect("> ")
                if redraw:
                    # Type a typo, backspace it, then submit with Enter.
                    send(b"write a notex\x7f\r")
                else:
                    send(b"write a note\n")
                expect("Allow once")
                # The approval menu can still be settling on a slow runner;
                # give it a moment, then retry "y" if the write never starts.
                time.sleep(0.5)
                send(b"y")
                deadline = time.monotonic() + 30.0
                while True:
                    if pending.find(b"done from pty") != -1:
                        break
                    if time.monotonic() >= deadline:
                        self.fail(
                            "timed out waiting for 'done from pty'; output:\n"
                            + output.decode("utf-8", errors="replace")
                        )
                    if pending.find(b"Allow once") != -1:
                        send(b"y")
                        deadline = time.monotonic() + 15.0
                    read_some(0.2)
                expect("done from pty")
                expect("> ")
                send(b"/context\r" if redraw else b"/context\n")
                expect("context")
                expect("Ctrl+G or click the status line to reopen")
                if redraw:
                    # In raw mode Ctrl+D can be swallowed by macOS ptys, so
                    # exit via two Ctrl+C keystrokes instead. The line reader
                    # handles them without pty EOF.
                    send(b"\x03")
                    time.sleep(0.3)
                    send(b"\x03")
                else:
                    send(b"\x04")
                try:
                    expect("session saved:", timeout=10.0)
                except AssertionError:
                    pass
                code = proc.wait(timeout=30)
                requests = list(server.requests)
        finally:
            if slave != -1:
                try:
                    os.close(slave)
                except OSError:
                    pass
            try:
                os.close(master)
            except OSError:
                pass
            if "proc" in locals() and proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        return code, output.decode("utf-8", errors="replace"), requests

    def test_raw_mode_prompt_editing_approval_context_and_exit(self):
        code, text, requests = self.run_session(redraw=True)
        self.assertEqual(code, 0, text)
        self.assertNotIn("Traceback", text)
        self.assertTrue((self.repo / "note.txt").exists())
        self.assertEqual((self.repo / "note.txt").read_text(encoding="utf-8"), "hello from pty")
        first_messages = requests[0]["messages"]
        user_text = [message["content"] for message in first_messages if message["role"] == "user"][-1]
        self.assertEqual(user_text, "write a note")
        self.assertIn("used", text)
        self.assertIn("messages", text)

    def test_plain_mode_prompt_approval_context_and_exit(self):
        code, text, requests = self.run_session(redraw=False)
        self.assertEqual(code, 0, text)
        self.assertNotIn("Traceback", text)
        self.assertTrue((self.repo / "note.txt").exists())
        self.assertEqual((self.repo / "note.txt").read_text(encoding="utf-8"), "hello from pty")
        self.assertIn("context", text)
        self.assertIn("session saved:", text)


if __name__ == "__main__":
    unittest.main()
