"""Single-key console input that cooperates with asyncio.

Keys are read on a background thread (msvcrt on Windows, line-based stdin
elsewhere) and either answer a pending prompt or go to the hotkey queue.
"""
from __future__ import annotations

import asyncio
import sys
import threading

ENTER = "\r"
ESC = "\x1b"
CTRL_C = "\x03"


class Console:
    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._keys: asyncio.Queue[str] = asyncio.Queue()
        self._answer: asyncio.Future[str] | None = None
        self._ask_lock = asyncio.Lock()

    def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        threading.Thread(target=self._read_keys, name="console-keys", daemon=True).start()

    def _read_keys(self) -> None:
        if sys.platform == "win32" and sys.stdin.isatty():
            import msvcrt
            while True:
                ch = msvcrt.getwch()
                if ch in ("\x00", "\xe0"):   # function/arrow key prefix: skip its second code
                    msvcrt.getwch()
                    continue
                self._loop.call_soon_threadsafe(self._deliver, ch)
        else:
            for line in sys.stdin:
                for ch in line.rstrip("\n") or ENTER:
                    self._loop.call_soon_threadsafe(self._deliver, ch)

    def _deliver(self, ch: str) -> None:
        if self._answer is not None and not self._answer.done() and ch != CTRL_C:
            self._answer.set_result(ch)
        else:
            self._keys.put_nowait(ch)

    async def next_key(self) -> str:
        return await self._keys.get()

    async def ask(self, prompt: str, choices: str, default: str | None = None) -> str | None:
        """Show prompt and wait for one of the (case-insensitive) choice keys.

        Enter picks the default; Esc returns None.
        """
        choices = choices.upper()
        async with self._ask_lock:
            print(prompt, end=" ", flush=True)
            try:
                while True:
                    self._answer = asyncio.get_running_loop().create_future()
                    ch = (await self._answer).upper()
                    if ch == ENTER and default:
                        ch = default.upper()
                    if ch == ESC:
                        print("(cancelled)")
                        return None
                    if ch in choices:
                        print(ch)
                        return ch
            finally:
                self._answer = None
