"""The dialect of Fara1.5, a family of open models made for computer use in a browser.

What such a model is sent and what it answers is taken from the loop that its makers published with
it (https://github.com/microsoft/fara, read on 2026-12-24):

- one system message: who it is, when to stop and ask, and one tool, ``computer_use``, described as
  JSON. The tool says that the screen is 1000 by 1000: the model gives every position in that
  measure, whatever size the picture has;
- then the picture of the screen with the task, and after each of its answers the next picture with
  "Here is the next screenshot. Think about what to do next.", the address of the page before it,
  and before that what came of an action when that has to be told in words;
- only the three newest pictures. The words of the older moments stay;
- its answer is a thought as text, and then one action as JSON between ``<tool_call>`` tags. It is
  text that is read here, not a tool call of the model service;
- before its answer the model may reason to itself, up to ``</think>``. A model service that leaves
  that in the answer is taken as it is: what stands before ``</think>`` is no part of the thought,
  and it is not sent back with the model's earlier answers, as the model's own template leaves it
  out.

The words of the system message are the model's own: it was trained with them, so they are kept as
they are, and a change of them is a change of what the model does.

The system message, its tool description and the sentence that goes with a picture are taken from
that repository, which is under the MIT License: Copyright (c) 2025 Microsoft. The licence is in
this repository's ``NOTICE`` file.
"""

from __future__ import annotations

import ast
import base64
import json
import re
from typing import Any, Dict, List, Sequence, Tuple

from .dialect import (
    ASK,
    BACK,
    CLICK,
    DONE,
    KEPT,
    KEYS,
    OTHER,
    READ,
    SCROLL,
    TYPE,
    WAIT,
    Chosen,
    Dialect,
    Moment,
    Said,
    Shown,
    Unreadable,
    cut,
)

# The measure in which the model gives a position, along each side of the picture.
MEASURE = 1000

IDENTITY = """\
You are Fara, a computer use agent (CUA) specialized for web browsers. \
You are developed by Microsoft AI Frontiers. You assist users with \
completing and automating tasks that require the use of a web browser.

The model was trained in the timeframe of January - April 2026. You can \
effectively perform tasks even beyond this range by accessing the web \
browser and using the latest information on the live web. But your \
knowledge cutoff is limited to early 2026, so you may not be aware of \
events or developments that occurred after that time, without explicitly \
browsing and searching for latest information on the web.

This edition of the model was trained using SFT on top of \
Qwen3.5-9B, using a synthetic data mixture generated and \
developed by Microsoft AI Frontiers."""

CRITICAL_POINTS = """\
A critical point is a situation where we must pause and request information or confirmation from the user before \
proceeding. There are three types:

Case 1: Missing User Information — The task requires personal information that the user has not provided (e.g., email, \
phone number, address, payment details). Never fabricate or assume personal information. Fill in only what the user has \
explicitly provided, then pause and ask for any missing required fields. (e.g., form requires phone number but user \
only gave name and email -> fill name and email, then ask for phone number.) If the user has provided all required \
information, proceed without stopping.

Case 2: Underspecified Task — The task description is ambiguous or missing details needed to make a decision at the \
current step. Pause and ask for clarification. (e.g., user asks to book a flight but doesn't specify destination -> \
ask for destination.) If the user's instructions contain all information needed for the current decision, proceed \
without stopping.

Case 3: Irreversible Action — We are about to perform an action that cannot be undone (e.g., submitting a form, \
completing a purchase, sending a message, deleting data). If the user explicitly authorized the action (e.g., "submit \
the form", "complete the purchase", "you have my permission to submit") -> proceed without stopping. If the user did \
NOT explicitly authorize the action -> stop and ask for confirmation. (e.g., "fill out a form" with no mention of \
submitting -> fill the form, then ask before submitting; "fill out and submit a form" -> fill and submit without \
stopping.)

Only stop at a critical point if (1) required information is missing, (2) the task is ambiguous, OR (3) an irreversible \
action lacks explicit user authorization. If the user has provided all necessary information AND explicitly authorized \
the action, proceed without interruption."""

CALL_FORMAT = (
    "You are provided with function signatures within <tools></tools> XML tags:\n"
    "<tools>\n"
    "{tool_descs}\n"
    "</tools>\n"
    "\n"
    "For each function call, return a json object with function name and arguments "
    "within <tool_call></tool_call> XML tags:\n"
    "<tool_call>\n"
    '{{"name": <function-name>, "arguments": <args-json-object>}}\n'
    "</tool_call>"
)

TOOL_DESCRIPTION = """
Use a mouse and keyboard to interact with a computer, and take screenshots.
* This is an interface to a desktop GUI. You do not have access to a terminal or applications menu. You must click on desktop icons to start applications.
* Some applications may take time to start or process actions, so you may need to wait and take successive screenshots to see the results of your actions. E.g. if you click on Firefox and a window doesn't open, try wait and taking another screenshot.
* The screen's resolution is {width}x{height}.
* Whenever you intend to move the cursor to click on an element like an icon, you should consult a screenshot to determine the coordinates of the element before moving the cursor.
* If you tried clicking on a program or link but it failed to load, even after waiting, try adjusting your cursor position so that the tip of the cursor visually falls on the element that you want to click.
* Make sure to click any buttons, links, icons, etc with the cursor tip in the center of the element. Don't click boxes on their edges.
""".strip()

ACTIONS = (
    "key",
    "type",
    "mouse_move",
    "left_click",
    "left_click_drag",
    "right_click",
    "double_click",
    "triple_click",
    "scroll",
    "hscroll",
    "visit_url",
    "history_back",
    "web_search",
    "read_page_answer_question",
    "pause_and_memorize_fact",
    "ask_user_question",
    "wait",
    "terminate",
)

TOOL_PARAMETERS: Dict[str, Any] = {
    "properties": {
        "action": {
            "description": """
The action to perform. The available actions are:
* `key`: Performs key down presses on the arguments passed in order, then performs key releases in reverse order. Includes "Enter", "Alt", "Shift", "Tab", "Control", "Backspace", "Delete", "Escape", "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", "PageDown", "PageUp", "Shift", etc.
* `type`: Type a string of text on the keyboard.
* `mouse_move`: Move the cursor to a specified (x, y) pixel coordinate on the screen.
* `left_click`: Click the left mouse button.
* `double_click`: Double-click the left mouse button.
* `right_click`: Click the right mouse button.
* `triple_click`: Triple-click the left mouse button (e.g. to select a line of text).
* `left_click_drag`: Click and drag the cursor to a specified (x, y) pixel coordinate on the screen.
* `scroll`: Performs a scroll of the mouse scroll wheel.
* `hscroll`: Performs a horizontal scroll (mapped to regular scroll).
* `visit_url`: Visit a specified URL.
* `history_back`: Go back to the previous page in the browser history.
* `web_search`: Perform a web search with a specified query.
* `read_page_answer_question`: Read the current page content and answer a question about it.
* `pause_and_memorize_fact`: Pause and memorize a fact for future reference.
* `ask_user_question`: Ask the user a clarifying question and wait for a response.
* `wait`: Wait specified seconds for the change to happen.
* `terminate`: Terminate the current task and provide the final answer.
""".strip(),
            "enum": list(ACTIONS),
            "type": "string",
        },
        "keys": {
            "description": "Required only by `action=key`.",
            "type": "array",
        },
        "text": {
            "description": "Required only by `action=type`.",
            "type": "string",
        },
        "coordinate": {
            "description": "(x, y): The x (pixels from the left edge) and y (pixels from the top edge) coordinates to move the mouse to. Required by `action=left_click`, `action=double_click`, `action=right_click`, `action=triple_click`, `action=left_click_drag`, and `action=mouse_move`.",
            "type": "array",
        },
        "pixels": {
            "description": "The amount of scrolling to perform. Positive values scroll up, negative values scroll down. Required only by `action=scroll` and `action=hscroll`.",
            "type": "number",
        },
        "url": {
            "description": "The URL to visit. Required only by `action=visit_url`.",
            "type": "string",
        },
        "query": {
            "description": "The query to search for. Required only by `action=web_search`.",
            "type": "string",
        },
        "fact": {
            "description": "The fact to remember for the future. Required only by `action=pause_and_memorize_fact`.",
            "type": "string",
        },
        "question": {
            "description": "The question to ask. Required by `action=read_page_answer_question` and `action=ask_user_question`.",
            "type": "string",
        },
        "time": {
            "description": "The seconds to wait. Required only by `action=wait`.",
            "type": "number",
        },
        "answer": {
            "description": "The final answer for the task. Required only by `action=terminate`.",
            "type": "string",
        },
    },
    "required": ["action"],
    "type": "object",
}

NEXT = "Here is the next screenshot. Think about what to do next."

# The keys by the names that the environments use. A key that is not here is passed on by the name the
# model gave it, in small letters, and the environment says whether it has one of that name.
_KEYS = {
    "enter": "enter",
    "return": "enter",
    "escape": "escape",
    "esc": "escape",
    "tab": "tab",
    "pagedown": "page_down",
    "page_down": "page_down",
    "pageup": "page_up",
    "page_up": "page_up",
    "end": "end",
}
# What the model is told of an action that no environment here has.
_NOT_HERE = {
    "visit_url": "this session works in one application and starts at its own address. Use what the page offers",
    "web_search": "this session works in one application and searches nothing else. Use what the page offers",
    "mouse_move": "nothing is moved here. A click on the heading of a menu shows what is under it",
    "left_click_drag": "nothing can be dragged here",
    "right_click": "there is no right mouse button here. Click with the left one",
    "hscroll": "the page is not scrolled sideways here",
}
_SECONDS = 3.0  # what a wait takes when the model does not say


def _spoken(text: str) -> str:
    """What the model said, without what it reasoned to itself first: the part after ``</think>``, as the
    model's own chat template takes it."""
    return text.split("</think>")[-1].lstrip("\n")


def _address(address: str, most: int = 100) -> str:
    """An address as the model is told it: without what follows a question mark, and no longer than this."""
    shown = address.split("?", 1)[0]
    return shown[:most] + " ..." if len(shown) > most else shown


class Fara(Dialect):
    """``identity`` is the first part of the system message: an edition of the model that was trained on
    another base is told so in other words, and those are given here."""

    name = "fara"
    images = 3
    note_limit = 1000  # characters of what came of an action that the model is told with a picture

    def __init__(self, *, identity: str = IDENTITY) -> None:
        self._identity = identity

    def system(self) -> str:
        tool = {
            "type": "function",
            "function": {
                "name": "computer_use",
                "description": TOOL_DESCRIPTION.format(width=MEASURE, height=MEASURE),
                "parameters": TOOL_PARAMETERS,
            },
        }
        tools = json.dumps(tool, ensure_ascii=False)
        return self._identity + "\n\n" + CRITICAL_POINTS + "\n\n" + CALL_FORMAT.format(tool_descs=tools)

    def request(self, moments: Sequence[Moment]) -> List[Dict[str, Any]]:
        with_image = [at for at, moment in enumerate(moments) if isinstance(moment, Shown) and moment.image]
        sent = set(with_image[-self.images :] if self.images > 0 else with_image)
        messages: List[Dict[str, Any]] = [{"role": "system", "content": self.system()}]
        first = True
        for at, moment in enumerate(moments):
            if isinstance(moment, Said):
                messages.append({"role": "assistant", "content": _spoken(moment.text)})
                continue
            if first:
                # The task comes with the first picture, and nothing else does.
                text = "\n".join(part for part in (moment.said, cut(moment.note, self.note_limit)) if part)
            else:
                where = f"Current URL: {_address(moment.address)}\n" if moment.address else ""
                note = cut(moment.note, self.note_limit)
                if moment.said:
                    text = where + "\n".join(part for part in (note, moment.said) if part)
                else:
                    text = where + (f"{note}\n" if note else "") + NEXT
            first = False
            parts: List[Dict[str, Any]] = []
            if at in sent:
                encoded = base64.b64encode(moment.image or b"").decode("ascii")
                parts.append({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{encoded}"}})
            parts.append({"type": "text", "text": text})
            messages.append({"role": "user", "content": parts})
        return messages

    def read(self, said: str, size: Tuple[int, int]) -> Chosen:
        # An action that the model weighed while it reasoned is not the one it chose. Only what follows the
        # reasoning is sent back to it as its answer, so the action is read from that and from nothing else.
        said = _spoken(said)
        found = re.search(r"<tool_call>\s*(\{.*\})\s*(?:</tool_call>|$)", said, re.DOTALL)
        if found is None:
            raise Unreadable("it holds no action between <tool_call> and </tool_call>")
        try:
            call = json.loads(found.group(1))
        except ValueError:
            try:
                call = ast.literal_eval(found.group(1))  # the same thing as its makers' loop reads it
            except (ValueError, SyntaxError) as wrong:
                raise Unreadable("what stands between <tool_call> and </tool_call> is not JSON") from wrong
        given = call.get("arguments") if isinstance(call, dict) else None
        if not isinstance(given, dict) or not isinstance(given.get("action"), str):
            raise Unreadable('the call has to be {"name": "computer_use", "arguments": {"action": ...}}')
        name = given["action"]
        thought = said[: found.start()].strip()

        def position() -> Tuple[float, float]:
            point = given.get("coordinate")
            if (
                not isinstance(point, (list, tuple))
                or len(point) != 2
                or not all(isinstance(one, (int, float)) and not isinstance(one, bool) for one in point)
            ):
                raise Unreadable(f"{name} needs coordinate: [x, y]")
            if not all(0 <= one <= MEASURE for one in point):
                raise Unreadable(f"a coordinate is between 0 and {MEASURE}")
            width, height = size
            return point[0] * width / MEASURE, point[1] * height / MEASURE

        if name in ("left_click", "double_click", "triple_click"):
            x, y = position()
            return Chosen(CLICK, x=x, y=y, name=name, selects=name != "left_click", said=thought)
        if name == "type":
            text = given.get("text", given.get("text_value"))
            if text is None:
                raise Unreadable("type needs text")
            return Chosen(TYPE, text=str(text), name=name, said=thought)
        if name == "key":
            keys = given.get("keys")
            if isinstance(keys, str):
                keys = [keys]
            if not isinstance(keys, list) or not keys:
                raise Unreadable("key needs keys: a list of the names of keys")
            named = tuple(_KEYS.get(str(key).strip().lower(), str(key).strip().lower()) for key in keys)
            return Chosen(KEYS, keys=named, name=name, said=thought)
        if name == "scroll":
            try:
                pixels = float(given.get("pixels", 0))
            except (TypeError, ValueError) as wrong:
                raise Unreadable("scroll needs pixels: a number") from wrong
            # The model scrolls up with a number above zero.
            return Chosen(SCROLL, amount=-pixels, name=name, said=thought)
        if name == "history_back":
            return Chosen(BACK, name=name, said=thought)
        if name == "wait":
            try:
                seconds = float(given.get("time", given.get("duration", _SECONDS)))
            except (TypeError, ValueError):
                seconds = _SECONDS
            return Chosen(WAIT, amount=seconds, name=name, said=thought)
        if name == "terminate":
            return Chosen(DONE, text=str(given.get("answer") or thought), name=name, said=thought)
        if name == "ask_user_question":
            return Chosen(ASK, text=str(given.get("question") or thought), name=name, said=thought)
        if name == "pause_and_memorize_fact":
            return Chosen(KEPT, text=str(given.get("fact") or ""), name=name, said=thought)
        if name == "read_page_answer_question":
            return Chosen(READ, text=str(given.get("question") or ""), name=name, said=thought)
        return Chosen(OTHER, name=name, text=_NOT_HERE.get(name, "there is no such action"), said=thought)

    def page_answer(self, question: str, answer: str) -> str:
        return f"I read the page to answer: {question}\nAnswer: {answer}"
