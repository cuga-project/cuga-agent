"""The profile and the procedures of the web order desk, as the data they are.

The same three tasks as on the text-screen order desk. A state is a page,
recognised by its address. A link only leads somewhere; a button sends a form,
and the rules say which forms change data.
"""

from __future__ import annotations

from typing import Any, Dict

from ..procedure import Procedure
from ..profile import Profile

_SITE = "https?://[^/]+"


def _at(path: str) -> Dict[str, str]:
    return {"pattern": _SITE + path}


def _links(state: str) -> Dict[str, Any]:
    return {"state": state, "action": "click", "target": {"role": "link"}, "effect": "navigate"}


def _button(state: str, name: str, effect: str) -> Dict[str, Any]:
    return {"state": state, "action": "click", "target": {"role": "button", "name": name}, "effect": effect}


def _enter(state: str, effect: str) -> Dict[str, Any]:
    return {"state": state, "action": "press", "where": {"key": "enter"}, "effect": effect}


PROFILE: Dict[str, Any] = {
    "name": "web-order-desk",
    "kind": "web",
    "signatures": [
        {"state": "sign_on", "address": _at("/signon")},
        {"state": "menu", "address": _at("/menu")},
        {"state": "orders", "address": _at("/orders(\\?.*)?")},
        {"state": "find", "address": _at("/find")},
        {"state": "order", "address": _at("/orders/[0-9]+")},
        {"state": "confirm", "address": _at("/orders/[0-9]+/cancel")},
        {"state": "new_order", "address": _at("/new")},
    ],
    # A click with no rule counts as a write, and so does a key. "Sign off" has no rule on purpose.
    "effects": [
        _links("menu"),
        _links("orders"),
        _button("orders", "Apply", "navigate"),
        {"state": "orders", "action": "choose", "effect": "read"},
        _links("find"),
        _button("find", "Find", "navigate"),
        _enter("find", "navigate"),
        _links("order"),
        _links("confirm"),
        _button("confirm", "Cancel the order", "destructive"),
        _enter("confirm", "destructive"),
        _links("new_order"),
        _button("new_order", "Create order", "write"),
        _enter("new_order", "write"),
    ],
}


def _click(step: str, state: str, role: str, name: str, then: str) -> Dict[str, Any]:
    target = {"role": role, "name": name}
    return {"id": step, "expect": state, "action": {"name": "click", "target": target}, "then": then}


def _type(step: str, state: str, field: str, text: Any) -> Dict[str, Any]:
    target = {"role": "field", "name": field}
    return {"id": step, "expect": state, "action": {"name": "type", "target": target, "args": {"text": text}}}


CANCEL_ORDER: Dict[str, Any] = {
    "name": "cancel-order",
    "description": "Cancel one open order and report the refund.",
    "params": {
        "order": {"pattern": "[0-9]{4}", "description": "The four-digit order number."},
        "reason": {"description": "Why the order is cancelled."},
    },
    "effects": ["read", "navigate", "destructive"],
    "steps": [
        {**_click("open-find", "menu", "link", "Find an order", "find"), "safe_to_resume": True},
        _type("type-number", "find", "Order number", "${order}"),
        {
            **_click("open-order", "find", "button", "Find", "order"),
            "checks": [
                {"element": {"role": "field", "name": "Order"}, "value": "${order}"},
                {"element": {"role": "field", "name": "Status"}, "value": "open"},
            ],
        },
        _click("ask-to-cancel", "order", "link", "Cancel this order", "confirm"),
        _type("type-reason", "confirm", "Reason", "${reason}"),
        _type("type-yes", "confirm", "Confirm", "YES"),
        {
            **_click("confirm", "confirm", "button", "Cancel the order", "order"),
            "checks": [
                {"message": {"pattern": "Order ${order} cancelled\\. Refund [0-9]+\\.[0-9]{2}"}},
                {"element": {"role": "field", "name": "Status"}, "value": "cancelled"},
            ],
            "capture": {
                "refund": {"pattern": "Refund ([0-9]+\\.[0-9]{2})"},
                "status": {"element": {"role": "field", "name": "Status"}},
            },
        },
        _click("back-to-menu", "order", "link", "Menu", "menu"),
    ],
}

ORDER_STATUS: Dict[str, Any] = {
    "name": "order-status",
    "description": "Look up one order and report its status and total.",
    "params": {"order": {"pattern": "[0-9]{4}", "description": "The four-digit order number."}},
    "effects": ["read", "navigate"],
    "steps": [
        {**_click("open-find", "menu", "link", "Find an order", "find"), "safe_to_resume": True},
        _type("type-number", "find", "Order number", "${order}"),
        {
            **_click("open-order", "find", "button", "Find", "order"),
            "capture": {
                "status": {"element": {"role": "field", "name": "Status"}},
                "total": {"element": {"role": "field", "name": "Total"}},
            },
        },
        _click("back-to-menu", "order", "link", "Menu", "menu"),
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
        {**_click("open-form", "menu", "link", "New order", "new_order"), "safe_to_resume": True},
        _type("type-customer", "new_order", "Customer", "${customer}"),
        _type("type-item", "new_order", "Item", "${item}"),
        _type("type-quantity", "new_order", "Quantity", "${quantity}"),
        {
            **_click("submit", "new_order", "button", "Create order", "order"),
            "checks": [{"message": {"pattern": "Order [0-9]+ created"}}],
            "capture": {"order": {"pattern": "Order ([0-9]+) created"}},
        },
        _click("back-to-menu", "order", "link", "Menu", "menu"),
    ],
}


def profile() -> Profile:
    return Profile.model_validate(PROFILE)


def procedure(definition: Dict[str, Any]) -> Procedure:
    return Procedure.model_validate(definition)
