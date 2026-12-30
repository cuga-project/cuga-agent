"""The order desk as a program for a character terminal.

    python -m cuga.backend.computer_use.testing.order_desk_terminal

The same application as ``order_desk``, behind a real terminal: it draws its
screens with control sequences and reads keys, as full-screen terminal
programs do. Nothing but a stream of characters passes between it and
whoever operates it.

How it lays out a screen, which ``LAYOUT`` tells the terminal environment:

- the title on the first row, and the name of the screen at its right end;
- an option as ``1. List orders``, an entry of a list as ``1180 | ...``;
- a field as ``Label: value``, two columns in; what can be typed into is
  underlined, and a hidden field shows a star for every character;
- free text four columns in;
- the message on the row before the last, and ``BUSY`` on the last row while
  the application is not ready for a key;
- with ``--clock-ms``, the time on the server three rows from the bottom, which
  the program writes anew by itself as a clock does, whatever else it shows.

Keys: tab and back-tab move between the fields, control-U empties the field,
enter sends the screen, escape goes back, page up and page down turn a list.
"""

from __future__ import annotations

import argparse
import codecs
import json
import os
import select
import sys
import time
from typing import List, Optional, Tuple

from ..terminal import Layout
from .order_desk import OrderDesk
from .order_desk_tasks import held
from .text_screen import Screen

ROWS, COLUMNS, FIELD = 24, 80, 30
CLOCK_ROW = ROWS - 2  # counted from 1: the row above the message
LAYOUT = Layout(field=r"^ {2}(\S[^:|]{0,29}):\s?(.*)$")
_CSI = "\x1b["


def clock(count: int) -> str:
    """The line with the time on the server, written where it stands, with the cursor left where it was."""
    return f"\x1b7{_CSI}{CLOCK_ROW};1H    Time on the server: {count}{_CSI}K\x1b8"


def draw(screen: Screen, current: Optional[str], time_shown: Optional[int] = None) -> str:
    """The whole screen as the characters to send, with the cursor left in the current field. With
    ``time_shown`` the screen holds the line with the time on the server."""
    out = [f"{_CSI}0m{_CSI}2J{_CSI}H"]
    gap = max(2, COLUMNS - len(screen.title) - len(screen.code))
    out.append(f"{_CSI}1m{screen.title}{_CSI}0m{' ' * gap}{screen.code}")
    row = 2
    cursor: Tuple[int, int] = (ROWS, 1)

    def line(text: str) -> None:
        nonlocal row
        out.append(f"{_CSI}{row + 1};1H{text[:COLUMNS]}")
        row += 1

    for key, label in screen.options:
        line(f"  {key}. {label}")
    for key, text in screen.rows:
        line(f"  {key} | {text}")
    for text in screen.lines:
        line(f"    {text}")
    for item in screen.fields:
        value = "*" * len(item.value) if item.hidden else item.value
        label = f"  {item.name}: "
        if item.editable:
            shown = value[:FIELD].ljust(FIELD)
            if item.name == current:
                cursor = (row + 1, len(label) + min(len(value), FIELD) + 1)
            line(f"{label}{_CSI}4m{shown}{_CSI}0m")
        else:
            line(f"{label}{value}")
    out.append(f"{_CSI}{ROWS - 1};1H{screen.message[:COLUMNS]}")
    out.append(f"{_CSI}{ROWS};1H{'' if screen.ready else f'{_CSI}7m BUSY {_CSI}0m'}")
    out.append(f"{_CSI}{cursor[0]};{cursor[1]}H")
    if time_shown is not None:
        out.append(clock(time_shown))
    return "".join(out)


def keys(data: bytes, letters: Optional[codecs.IncrementalDecoder] = None) -> List[str]:
    """The keys in what arrived. A lone escape is the escape key, and a sequence that begins with one is another key.

    A letter that is not of the English alphabet arrives as two bytes or more, and is one key. ``letters``
    puts its bytes together, and keeps those of a letter that has not all arrived yet. Whoever reads what
    arrives piece by piece gives the same one with every piece.
    """
    if letters is None:
        letters = codecs.getincrementaldecoder("utf-8")("replace")
    named = {b"\x1b[Z": "back_tab", b"\x1b[5~": "page_up", b"\x1b[6~": "page_down"}
    found: List[str] = []
    at = 0
    while at < len(data):
        for sequence, name in named.items():
            if data.startswith(sequence, at):
                found.append(name)
                at += len(sequence)
                break
        else:
            byte = data[at : at + 1]
            at += 1
            if byte in (b"\r", b"\n"):
                found.append("enter")
            elif byte == b"\x1b":
                if data.startswith(b"[", at):  # a sequence this program does not know: read past it
                    at += 1
                    while at < len(data) and not 0x40 <= data[at] <= 0x7E:
                        at += 1
                    at += 1
                else:
                    found.append("escape")
            elif byte == b"\t":
                found.append("tab")
            elif byte in (b"\x7f", b"\x08"):
                found.append("backspace")
            elif byte == b"\x15":
                found.append("clear")
            elif byte in (b"\x03", b"\x04"):
                found.append("quit")
            elif byte >= b" ":
                found.extend(letters.decode(byte))  # nothing yet, where the letter has more bytes to come
    return found


class Program:
    """The application with a current field, as a terminal user has one."""

    def __init__(self, app: OrderDesk) -> None:
        self.app = app
        self._shown: Optional[str] = None
        self.current: Optional[str] = None

    def screen(self) -> Screen:
        screen = self.app.screen()
        editable = [f.name for f in screen.fields if f.editable]
        if screen.code != self._shown or self.current not in editable:
            self._shown, self.current = screen.code, (editable[0] if editable else None)
        return screen

    def take(self, key: str) -> bool:
        """One key. False when the program is to end."""
        screen = self.screen()
        editable = [f.name for f in screen.fields if f.editable]
        value = next((f.value for f in screen.fields if f.name == self.current), "")
        if key == "quit":
            return False
        if not screen.ready:
            return True  # a busy application takes no key
        if key in ("tab", "back_tab"):
            if editable and self.current in editable:
                step = 1 if key == "tab" else -1
                self.current = editable[(editable.index(self.current) + step) % len(editable)]
        elif key in ("enter", "escape", "page_up", "page_down"):
            self.app.press(key)
        elif self.current is not None:
            if key == "backspace":
                self.app.type(self.current, value[:-1])
            elif key == "clear":
                self.app.type(self.current, "")
            elif len(key) == 1:
                self.app.type(self.current, value + key)
        return True


def _note(app: OrderDesk, where: Optional[str]) -> None:
    """Write down what the application holds, for whoever started it to read afterwards."""
    if where:
        with open(where, "w", encoding="utf-8") as out:
            json.dump(held(app), out)


def run(
    app: OrderDesk,
    *,
    tick: float = 0.05,
    record: Optional[str] = None,
    sign_on_seconds: float = 0.0,
    clock_ms: Optional[int] = None,
) -> None:
    """Draw, read keys and draw again, until the line is hung up or the user quits. With ``record`` the
    changes that the application made are kept in that file, after every key. With ``sign_on_seconds`` a
    sign-on that succeeds is answered that much later, as an application does that checks a password.
    With ``clock_ms`` every screen shows the time on the server, which is written anew that often."""
    import termios
    import tty

    stdin, stdout = sys.stdin.fileno(), sys.stdout.fileno()
    before = termios.tcgetattr(stdin)
    tty.setraw(stdin)
    program = Program(app)
    letters = codecs.getincrementaldecoder("utf-8")("replace")  # one for the session: see ``keys``
    every = clock_ms / 1000 if clock_ms else None
    shown, due = 0, time.monotonic() + (every or 0.0)
    try:
        dirty = True
        while True:
            if dirty:
                time_shown = shown if every else None
                os.write(stdout, draw(program.screen(), program.current, time_shown).encode("utf-8"))
                dirty = False
            ready, _, _ = select.select([stdin], [], [], min(tick, every) if every else tick)
            if every and time.monotonic() >= due:
                shown, due = shown + 1, time.monotonic() + every
                os.write(stdout, clock(shown).encode("utf-8"))
            if not ready:
                if not app.screen().ready:
                    app.tick()  # a busy application works on, and says when it is done
                    dirty = app.screen().ready
                    _note(app, record)
                continue
            try:
                data = os.read(stdin, 4096)
            except OSError:
                break
            if not data:
                break
            for key in keys(data, letters):
                signing_on = app.screen().code == "SIGNON"
                if not program.take(key):
                    return
                if signing_on and app.screen().code != "SIGNON" and sign_on_seconds:
                    time.sleep(sign_on_seconds)
            _note(app, record)
            dirty = True
    finally:
        try:
            termios.tcsetattr(stdin, termios.TCSADRAIN, before)
            os.write(stdout, f"{_CSI}0m{_CSI}2J{_CSI}H".encode("utf-8"))
        except (OSError, termios.error):
            pass


def main(arguments: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="The order desk on a character terminal.")
    parser.add_argument("--busy-ticks", type=int, default=0, help="how long it stays busy after a change")
    parser.add_argument(
        "--notice-after-keys", type=int, default=None, help="show a notice after this many keys"
    )
    parser.add_argument("--signed-on", action="store_true", help="start at the menu")
    parser.add_argument("--record", default=None, help="a file to keep what was changed in, as JSON")
    parser.add_argument(
        "--sign-on-seconds", type=float, default=0.0, help="how long a sign-on that succeeds takes to answer"
    )
    parser.add_argument(
        "--clock-ms", type=int, default=None, help="show the time on the server, written anew this often"
    )
    args = parser.parse_args(arguments)
    app = OrderDesk(
        busy_ticks=args.busy_ticks, signed_on=args.signed_on, notice_after_keys=args.notice_after_keys
    )
    run(app, record=args.record, sign_on_seconds=args.sign_on_seconds, clock_ms=args.clock_ms)
    return 0


if __name__ == "__main__":
    sys.exit(main())
