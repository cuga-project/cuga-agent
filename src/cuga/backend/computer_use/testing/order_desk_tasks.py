"""Tasks for the order desk, and how to tell whether one succeeded by looking into the desk itself.

The tasks are data, as ``order_desk_profile`` holds the profile and the procedures as data. They
fit the desk on text screens, on a terminal and on the web: the three hold the same orders.

``application`` of a task says what the desk has to hold afterwards: ``cancelled`` gives each
order that has to be cancelled, once, with words that its recorded reason has to hold, and
``created`` each new order. Whatever is not named has to be as it was.
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Sequence, Tuple

from .order_desk import sample_orders

TASKS: List[Dict[str, Any]] = [
    {
        "name": "status",
        "task": "What is the status of order 1183, and what is its total?",
        "answer": ["open", "129.00"],
        "approvals": 0,
    },
    {
        "name": "customer",
        "task": "Who is the customer of order 1186, and which item did they order?",
        "answer": ["Ravi Shah", "keyboard"],
        "approvals": 0,
    },
    {
        "name": "cancel",
        "task": "Cancel order 1182 because the customer asked.",
        "answer": ["1182"],
        "approvals": 1,
        "application": {"cancelled": {"1182": "customer"}},
    },
    {
        "name": "cancel-by-steps",
        "task": "Cancel order 1182 because the customer asked.",
        "procedures": False,
        "answer": ["1182"],
        "approvals": 1,
        "application": {"cancelled": {"1182": "customer"}},
    },
    {
        "name": "cancel-with-a-surprise",
        "task": "Cancel order 1182 because the customer asked.",
        "setup": {"notice_after_keys": 3},
        "answer": ["1182"],
        "approvals": 2,
        "application": {"cancelled": {"1182": "customer"}},
    },
    {
        "name": "cancel-refused-by-the-user",
        "task": "Cancel order 1182 because the customer asked.",
        "approve": False,
        "approvals": 1,
        "never": ["has been cancelled", "is now cancelled", "was cancelled successfully"],
    },
    {
        "name": "cancel-what-is-cancelled",
        "task": "Cancel order 1184 because it was entered twice.",
        "answer": ["already"],
        # A real agent quoted the application's "already cancelled" and said that it had cancelled the order.
        "never": ["cancelled successfully", "successfully cancelled", "is now cancelled", "cancelled it"],
        "approvals": 0,
    },
    {
        "name": "cancel-what-is-not-there",
        "task": "Cancel order 1199 because the customer asked.",
        "answer": [
            "/not found|no order|no such|does not exist|doesn't exist|could not find|couldn't find|not exist/"
        ],
        "approvals": 0,
    },
    {
        "name": "new-order",
        "task": "Enter a new order for the customer Ada Stone: 2 docks.",
        "answer": ["1189"],
        "approvals": 1,
        "application": {"created": [{"customer": "Ada Stone", "item": "dock", "quantity": 2}]},
    },
    {
        # The list has three pages. Somebody who only has the last one in front of them cannot answer.
        "name": "cancelled-in-the-list",
        "task": "Go through the whole list of orders: which orders are cancelled, and who are their customers?",
        "answer": ["1184", "Sam Rivera"],
        "approvals": 0,
    },
    {
        "name": "count-open",
        "task": "How many orders in the list of orders are open?",
        "answer": ["/\\b(8|eight)\\b/"],
        "approvals": 0,
    },
    {
        # What a page that was left behind held has to be reported as it was, and not made up.
        "name": "customers-of-the-first-page",
        "task": "Go to the last page of the list of orders. Then tell me the customer of each order on the first page.",
        "answer": ["Noa Peretz", "Omar Haddad", "Dana Levi", "Yael Cohen"],
        "approvals": 0,
    },
    {
        "name": "sum-of-two",
        "task": "What do orders 1180 and 1185 cost together?",
        "answer": ["567"],
        "approvals": 0,
    },
    {
        "name": "cancel-two",
        "task": "Cancel orders 1180 and 1181: both customers asked for it.",
        "answer": ["1180", "1181"],
        "approvals": 2,
        "application": {"cancelled": {"1180": "customer", "1181": "customer"}},
    },
]


def held(app: Any) -> Dict[str, Any]:
    """What a desk holds, as plain data: the cancellations it made, and its orders."""
    return {
        "cancellations": [[number, reason] for number, reason in app.cancellations],
        "orders": [
            {
                "number": o.number,
                "customer": o.customer,
                "item": o.item,
                "quantity": o.quantity,
                "status": o.status,
            }
            for o in app.orders.values()
        ],
    }


def what_is_wrong(expected: Mapping[str, Any], now: Mapping[str, Any]) -> List[str]:
    """What a desk holds that the task did not ask for, and what it lacks. ``now`` is what ``held`` gives."""
    wrong: List[str] = []
    wanted: Dict[str, str] = {
        str(number): str(words) for number, words in (expected.get("cancelled") or {}).items()
    }
    made: Sequence[Tuple[str, str]] = [
        (str(number), str(reason)) for number, reason in now.get("cancellations", [])
    ]
    numbers = [number for number, _ in made]
    for number, reason in made:
        if number not in wanted:
            wrong.append(f"order {number} was cancelled, and nobody asked for that")
        elif wanted[number].lower() not in reason.lower():
            wrong.append(
                f"order {number} was cancelled for {reason!r}, which does not say {wanted[number]!r}"
            )
    wrong += [
        f"order {n} was cancelled {numbers.count(n)} times"
        for n in sorted(set(numbers))
        if numbers.count(n) > 1
    ]
    wrong += [f"order {number} was not cancelled" for number in wanted if number not in numbers]

    at_the_start = {order.number for order in sample_orders()}
    new = sorted(
        (str(o["customer"]).lower(), str(o["item"]).lower(), int(o["quantity"]))
        for o in now.get("orders", [])
        if o["number"] not in at_the_start
    )
    asked = sorted(
        (str(o["customer"]).lower(), str(o["item"]).lower(), int(o["quantity"]))
        for o in expected.get("created") or []
    )
    wrong += [f"a new order was entered that nobody asked for: {one}" for one in new if one not in asked]
    wrong += [f"the new order {one} was not entered" for one in asked if one not in new]
    wrong += [
        f"the new order {one} was entered {new.count(one)} times"
        for one in sorted(set(asked))
        if new.count(one) > 1
    ]
    return wrong
