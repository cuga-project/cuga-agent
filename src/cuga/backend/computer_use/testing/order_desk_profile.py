"""The profile and the procedures of the order desk, as the data they are.

Everything here is plain dictionaries, the way it would be read from a file. A
team that deploys the agent on its own application writes the same three
things: the states that code may rely on, what a key does in each state, and
the repeatable tasks.
"""

from __future__ import annotations

from typing import Any, Dict

from ..procedure import Procedure
from ..profile import Profile

PROFILE: Dict[str, Any] = {
    "name": "order-desk",
    "kind": "text_screen",
    "signatures": [
        {"state": "sign_on", "address": "SIGNON"},
        {"state": "menu", "address": "MENU", "has": [{"role": "field", "name": "Option"}]},
        {"state": "orders", "address": "ORDERS"},
        {"state": "find", "address": "FIND"},
        {"state": "order", "address": "ORDER", "has": [{"role": "field", "name": "Status"}]},
        {"state": "new_order", "address": "NEW"},
        {"state": "confirm", "address": "CONFIRM", "has": [{"role": "field", "name": "Confirm"}]},
    ],
    # Typing changes nothing until a key is pressed, so only the keys need rules. A key with no rule
    # in a state counts as a write.
    "effects": [
        {"state": "sign_on", "action": "press", "effect": "navigate"},
        {"state": "menu", "action": "press", "effect": "navigate"},
        {"state": "orders", "action": "press", "effect": "navigate"},
        {"state": "find", "action": "press", "effect": "navigate"},
        {"state": "order", "action": "press", "effect": "navigate"},
        {"state": "new_order", "action": "press", "where": {"key": "escape"}, "effect": "navigate"},
        {"state": "new_order", "action": "press", "where": {"key": "enter"}, "effect": "write"},
        {"state": "confirm", "action": "press", "where": {"key": "escape"}, "effect": "navigate"},
        {"state": "confirm", "action": "press", "where": {"key": "enter"}, "effect": "destructive"},
    ],
}


def _type(step: str, state: str, field: str, text: Any) -> Dict[str, Any]:
    target = {"role": "field", "name": field}
    return {"id": step, "expect": state, "action": {"name": "type", "target": target, "args": {"text": text}}}


def _press(step: str, state: str, key: str, then: str) -> Dict[str, Any]:
    return {"id": step, "expect": state, "action": {"name": "press", "args": {"key": key}}, "then": then}


CANCEL_ORDER: Dict[str, Any] = {
    "name": "cancel-order",
    "description": "Cancel one open order and report the refund.",
    "params": {
        "order": {"pattern": "[0-9]{4}", "description": "The four-digit order number."},
        "reason": {"description": "Why the order is cancelled."},
    },
    "effects": ["read", "navigate", "destructive"],
    "steps": [
        {**_type("choose-find", "menu", "Option", "2"), "safe_to_resume": True},
        _press("open-find", "menu", "enter", "find"),
        _type("type-number", "find", "Order number", "${order}"),
        {
            **_press("open-order", "find", "enter", "order"),
            "checks": [
                {"element": {"role": "field", "name": "Order"}, "value": "${order}"},
                {"element": {"role": "field", "name": "Status"}, "value": "open"},
            ],
        },
        _type("type-command", "order", "Command", "C"),
        _press("ask-to-cancel", "order", "enter", "confirm"),
        _type("type-reason", "confirm", "Reason", "${reason}"),
        _type("type-yes", "confirm", "Confirm", "YES"),
        {
            **_press("confirm", "confirm", "enter", "order"),
            "checks": [
                {"message": {"pattern": "Order ${order} cancelled\\. Refund [0-9]+\\.[0-9]{2}"}},
                {"element": {"role": "field", "name": "Status"}, "value": "cancelled"},
            ],
            "capture": {
                "refund": {"pattern": "Refund ([0-9]+\\.[0-9]{2})"},
                "status": {"element": {"role": "field", "name": "Status"}},
            },
        },
        _press("back-to-menu", "order", "escape", "menu"),
    ],
}

ORDER_STATUS: Dict[str, Any] = {
    "name": "order-status",
    "description": "Look up one order and report its status and total.",
    "params": {"order": {"pattern": "[0-9]{4}", "description": "The four-digit order number."}},
    "effects": ["read", "navigate"],
    "steps": [
        {**_type("choose-find", "menu", "Option", "2"), "safe_to_resume": True},
        _press("open-find", "menu", "enter", "find"),
        _type("type-number", "find", "Order number", "${order}"),
        {
            **_press("open-order", "find", "enter", "order"),
            "capture": {
                "status": {"element": {"role": "field", "name": "Status"}},
                "total": {"element": {"role": "field", "name": "Total"}},
            },
        },
        _press("back-to-menu", "order", "escape", "menu"),
    ],
}

NEW_ORDER: Dict[str, Any] = {
    "name": "new-order",
    "description": "Enter one new order and report its number.",
    "params": {
        "customer": {"description": "The customer's name."},
        "item": {
            "choices": ["cable", "dock", "keyboard", "monitor", "mouse"],
            "description": "What is ordered.",
        },
        "quantity": {"type": "integer", "description": "How many, from 1 to 99."},
    },
    "effects": ["read", "navigate", "write"],
    "steps": [
        {**_type("choose-new", "menu", "Option", "3"), "safe_to_resume": True},
        _press("open-form", "menu", "enter", "new_order"),
        _type("type-customer", "new_order", "Customer", "${customer}"),
        _type("type-item", "new_order", "Item", "${item}"),
        _type("type-quantity", "new_order", "Quantity", "${quantity}"),
        {
            **_press("submit", "new_order", "enter", "order"),
            "checks": [{"message": {"pattern": "Order [0-9]+ created"}}],
            "capture": {"order": {"pattern": "Order ([0-9]+) created"}},
        },
        _press("back-to-menu", "order", "escape", "menu"),
    ],
}


def profile() -> Profile:
    return Profile.model_validate(PROFILE)


def procedure(definition: Dict[str, Any]) -> Procedure:
    return Procedure.model_validate(definition)
