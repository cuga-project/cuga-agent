"""A small order desk with text screens.

The application that the text-screen environment is developed and tested
against. It has what such applications usually have: a sign-on, a menu, a list
with pages, a form with checks, a screen that asks for confirmation, a line
for messages, moments when it is busy, and a notice that can cover any screen.
It is a plain state machine with no input or output of its own.

The same scenario is used for the web test application, so results on the two
kinds of environment can be compared.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

from .text_screen import Screen, ScreenField

CATALOGUE: Dict[str, int] = {"cable": 900, "mouse": 1900, "keyboard": 4900, "dock": 12900, "monitor": 18900}


@dataclass(slots=True)
class Order:
    number: str
    customer: str
    item: str
    quantity: int
    status: str = "open"

    @property
    def total(self) -> str:
        cents = CATALOGUE[self.item] * self.quantity
        return f"{cents // 100}.{cents % 100:02d}"


def sample_orders() -> List[Order]:
    return [
        Order("1180", "Noa Peretz", "monitor", 2),
        Order("1181", "Omar Haddad", "cable", 10),
        Order("1182", "Dana Levi", "keyboard", 3),
        Order("1183", "Yael Cohen", "dock", 1),
        Order("1184", "Sam Rivera", "mouse", 4, status="cancelled"),
        Order("1185", "Lena Fischer", "monitor", 1),
        Order("1186", "Ravi Shah", "keyboard", 2),
        Order("1187", "Mia Tanaka", "cable", 25),
        Order("1188", "Tom Becker", "dock", 2),
    ]


class OrderDesk:
    """The application. ``busy_ticks`` is how long it stays busy after it accepts a change.

    With ``notice_after_keys`` a notice covers the screen once that many keys have been pressed,
    the enter of the sign-on included: a surprise at a known moment.
    """

    def __init__(
        self,
        orders: Optional[List[Order]] = None,
        *,
        users: Optional[Dict[str, str]] = None,
        page_size: int = 4,
        busy_ticks: int = 0,
        signed_on: bool = False,
        notice_after_keys: Optional[int] = None,
        notice: str = "Maintenance tonight at 22:00.",
    ) -> None:
        self.orders: Dict[str, Order] = {
            o.number: o for o in (orders if orders is not None else sample_orders())
        }
        self._users = users if users is not None else {"clerk": "open-sesame"}
        self._page_size = page_size
        self.busy_ticks = busy_ticks
        self._busy = 0
        self._pending: Optional[Callable[[], None]] = None
        self._code = "MENU" if signed_on else "SIGNON"
        self._input: Dict[str, str] = {}
        self._message = ""
        self._page = 0
        self._order: Optional[str] = None
        self._notice: Optional[str] = None
        self._notice_after, self._notice_text, self._keys = notice_after_keys, notice, 0
        self.cancellations: List[
            Tuple[str, str]
        ] = []  # (order number, reason), one entry per cancellation made

    # ── What the user does ───────────────────────────────────────────────────

    def type(self, field: str, text: str) -> None:
        if field not in self._editable():
            raise KeyError(field)
        self._input[field] = text

    def press(self, key: str) -> None:
        if self._busy:
            return
        if self._notice is not None:
            # Enter takes the notice away and the screen underneath shows again, as it was.
            if key == "enter":
                self._notice = None
            return
        self._message = ""
        handler = getattr(self, f"_on_{self._code.lower()}")
        handler(key)
        self._keys += 1
        if self._keys == self._notice_after:
            self.interrupt(self._notice_text)

    def tick(self) -> None:
        if self._busy:
            self._busy -= 1
            if self._busy == 0 and self._pending is not None:
                pending, self._pending = self._pending, None
                pending()

    def sign_off(self) -> None:
        self._notice = None
        self._go("SIGNON", "Signed off")

    # ── What happens without the user ────────────────────────────────────────

    def announce(self, text: str) -> None:
        """A message appears on the screen by itself."""
        self._message = text

    def expire(self) -> None:
        """The application ends the session by itself."""
        self._busy, self._pending, self._notice = 0, None, None
        self._go("SIGNON", "Session expired")

    def interrupt(self, text: str) -> None:
        """A notice covers the screen until enter is pressed. What was typed underneath stays."""
        self._notice = text

    # ── What is shown ────────────────────────────────────────────────────────

    def screen(self) -> Screen:
        ready = self._busy == 0
        if self._notice is not None:
            lines = (self._notice, "Press enter to go on.")
            return Screen(code="NOTICE", title="Order desk: notice", lines=lines, ready=ready)
        message = self._message if ready else "Working"
        build = getattr(self, f"_show_{self._code.lower()}")
        screen: Screen = build()
        return Screen(
            code=screen.code,
            title=screen.title,
            fields=screen.fields,
            options=screen.options,
            rows=screen.rows,
            lines=screen.lines,
            message=message,
            ready=ready,
        )

    def _field(self, name: str, hidden: bool = False) -> ScreenField:
        return ScreenField(name=name, value=self._input.get(name, ""), editable=True, hidden=hidden)

    def _show_signon(self) -> Screen:
        fields = (self._field("User"), self._field("Password", hidden=True))
        return Screen(code="SIGNON", title="Order desk: sign on", fields=fields)

    def _show_menu(self) -> Screen:
        options = (("1", "List orders"), ("2", "Find an order"), ("3", "New order"), ("9", "Sign off"))
        return Screen(
            code="MENU", title="Order desk: main menu", fields=(self._field("Option"),), options=options
        )

    def _show_orders(self) -> Screen:
        numbers = sorted(self.orders)
        pages = max(1, -(-len(numbers) // self._page_size))
        start = self._page * self._page_size
        rows = tuple(
            (
                n,
                f"{self.orders[n].customer}, {self.orders[n].item} x{self.orders[n].quantity}, {self.orders[n].status}",
            )
            for n in numbers[start : start + self._page_size]
        )
        return Screen(
            code="ORDERS",
            title="Order desk: orders",
            fields=(self._field("Open order"),),
            rows=rows,
            lines=(f"Page {self._page + 1} of {pages}",),
        )

    def _show_find(self) -> Screen:
        return Screen(code="FIND", title="Order desk: find an order", fields=(self._field("Order number"),))

    def _show_order(self) -> Screen:
        order = self.orders[self._order or ""]
        shown = (
            ScreenField("Order", order.number),
            ScreenField("Customer", order.customer),
            ScreenField("Item", order.item),
            ScreenField("Quantity", str(order.quantity)),
            ScreenField("Total", order.total),
            ScreenField("Status", order.status),
            self._field("Command"),
        )
        return Screen(
            code="ORDER",
            title=f"Order desk: order {order.number}",
            fields=shown,
            lines=("Commands: C cancels the order",),
        )

    def _show_new(self) -> Screen:
        fields = (self._field("Customer"), self._field("Item"), self._field("Quantity"))
        return Screen(
            code="NEW",
            title="Order desk: new order",
            fields=fields,
            lines=("Items: " + ", ".join(sorted(CATALOGUE)),),
        )

    def _show_confirm(self) -> Screen:
        order = self.orders[self._order or ""]
        return Screen(
            code="CONFIRM",
            title="Order desk: confirm",
            fields=(self._field("Reason"), self._field("Confirm")),
            lines=(f"Cancel order {order.number} for {order.customer}?", "Type YES in Confirm to cancel it."),
        )

    # ── What each key does on each screen ────────────────────────────────────

    def _editable(self) -> Tuple[str, ...]:
        return tuple(f.name for f in self.screen().fields if f.editable)

    def _go(self, code: str, message: str = "") -> None:
        self._code, self._input, self._message = code, {}, message

    def _later(self, change: Callable[[], None]) -> None:
        """Make a change now, or after the application has been busy for a while."""
        if self.busy_ticks <= 0:
            change()
        else:
            self._busy, self._pending = self.busy_ticks, change

    def _on_signon(self, key: str) -> None:
        if key != "enter":
            self._message = "Press enter to sign on"
            return
        user = self._input.get("User", "")
        if user and self._users.get(user) == self._input.get("Password", ""):
            self._go("MENU", f"Signed on as {user}")
        else:
            self._go("SIGNON", "Sign-on failed")

    def _on_menu(self, key: str) -> None:
        if key != "enter":
            self._message = "Type an option and press enter"
            return
        option = self._input.get("Option", "").strip()
        if option == "1":
            self._page = 0
            self._go("ORDERS")
        elif option == "2":
            self._go("FIND")
        elif option == "3":
            self._go("NEW")
        elif option == "9":
            self.sign_off()
        else:
            self._go("MENU", "Unknown option")

    def _on_orders(self, key: str) -> None:
        pages = max(1, -(-len(self.orders) // self._page_size))
        if key == "escape":
            self._go("MENU")
        elif key == "page_down":
            if self._page + 1 < pages:
                self._page += 1
            else:
                self._message = "This is the last page"
        elif key == "page_up":
            if self._page > 0:
                self._page -= 1
            else:
                self._message = "This is the first page"
        else:
            self._open_order(self._input.get("Open order", "").strip(), stay="ORDERS")

    def _on_find(self, key: str) -> None:
        if key == "escape":
            self._go("MENU")
        elif key == "enter":
            self._open_order(self._input.get("Order number", "").strip(), stay="FIND")
        else:
            self._message = "Type an order number and press enter"

    def _open_order(self, number: str, *, stay: str) -> None:
        if not number:
            self._go(stay, "Type an order number")
        elif number not in self.orders:
            self._go(stay, f"No order {number}")
        else:
            self._order = number
            self._go("ORDER")

    def _on_order(self, key: str) -> None:
        order = self.orders[self._order or ""]
        if key == "escape":
            self._go("MENU")
            return
        if key != "enter":
            self._message = "Type a command and press enter"
            return
        command = self._input.get("Command", "").strip().upper()
        if command != "C":
            self._go("ORDER", "Unknown command" if command else "Type a command")
        elif order.status != "open":
            self._go("ORDER", f"Order {order.number} is already {order.status}")
        else:
            self._go("CONFIRM")

    def _on_confirm(self, key: str) -> None:
        order = self.orders[self._order or ""]
        if key == "escape":
            self._go("ORDER", "Nothing was cancelled")
            return
        if key != "enter":
            self._message = "Press enter to go on, or escape to go back"
            return
        reason = self._input.get("Reason", "").strip()
        if self._input.get("Confirm", "").strip() != "YES":
            self._go("ORDER", "Nothing was cancelled")
        elif not reason:
            self._message = "Give a reason"
        else:

            def cancel() -> None:
                order.status = "cancelled"
                self.cancellations.append((order.number, reason))
                self._go("ORDER", f"Order {order.number} cancelled. Refund {order.total}")

            self._later(cancel)

    def _on_new(self, key: str) -> None:
        if key == "escape":
            self._go("MENU")
            return
        if key != "enter":
            self._message = "Fill in the order and press enter"
            return
        customer = self._input.get("Customer", "").strip()
        item = self._input.get("Item", "").strip().lower()
        quantity = self._input.get("Quantity", "").strip()
        if not customer:
            self._message = "Customer is required"
        elif item not in CATALOGUE:
            self._message = f"Unknown item {item}" if item else "Item is required"
        # Not isdigit: a raised two is a digit as well, and int raises on it.
        elif not quantity.isdecimal() or not 1 <= int(quantity) <= 99:
            self._message = "Quantity must be a whole number from 1 to 99"
        else:

            def create() -> None:
                number = str(max(int(n) for n in self.orders) + 1)
                self.orders[number] = Order(number, customer, item, int(quantity))
                self._order = number
                self._go("ORDER", f"Order {number} created")

            self._later(create)
