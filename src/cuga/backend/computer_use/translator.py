"""A model made for computer use, standing where the agent's model stands.

Such a model is sent pictures of a screen and answers with one action of its own at a position in the
picture. It calls no tool. CUGA asks two things of its model: ``bind_tools(tools)``, and
``ainvoke(messages, config)`` on what that returns. A ``Translator`` is given a model of that kind and
answers both. On each call it

1. finds the conversation of the run, as the tools do;
2. reads from CUGA's messages what the user asked and what came of the last tool call;
3. asks the environment for a picture of the screen as it is now;
4. sends the picture model the task, the picture and the model's own earlier answers, in the words of
   its dialect;
5. reads the one action in its answer, and turns the position in it into the element that is there;
6. gives CUGA a tool call of the environment's own, or the answer for the user.

From there on nothing differs from a model that calls tools: the tool checks the action against the
screen, the gate decides, a person is asked, and the record is written.

What code does here and no model does:

- **Never a click at a bare position.** A position is the element at it, or it is nothing: the model is
  told that nothing that can be acted on is there, and is shown the screen again.
- **The call for an approval.** When a tool says that an action needs the user's approval, the next call
  is the confirm tool with the request and its summary as they were given. No model copies them.
- **Where typing goes.** A click on a field sends nothing to the application: it says where the cursor
  is, and what is typed next is put into that field with the environment's own action. So filling in
  a form is, for the gate and the record, what it is with every model.
- **The list of a choice.** A browser opens the list of a choice in a box of its own, which is in no
  picture of the page. A click on a choice sends nothing: the list is drawn into the next picture, as
  a browser shows it, and a click on one of its rows chooses that option with the environment's own
  action.
- **What is not there.** An action that no environment has, such as visiting another address, is
  answered in words, and nothing is sent.

The translator keeps, for each conversation, what the picture model was shown and what it said: that
is what such a model is sent again with every picture. It is kept in memory. A conversation that it
no longer holds, after a restart, goes on from CUGA's own messages: the task, and in words what was
done for it so far.

To CUGA it is a chat model like any other. What CUGA asks of its model beside the next step, such as
a summary of a long conversation, is passed on to the picture model as it is: that model is the
agent's model for those too.
"""

from __future__ import annotations

import asyncio
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from typing import Any, Dict, List, Optional, Sequence, Tuple

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import ConfigDict, Field, PrivateAttr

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
from .picture import Box, Picture, enlarged, rows_of_a_list, size_of, with_a_list
from .render import render
from .sessions import SessionKey

NOTHING_THERE = "Nothing that can be acted on is at that point."
MOVED = "The screen moved after the picture was taken, so nothing was done. Here it is as it is now."
NO_CURSOR = "Nothing holds the cursor: click the field to type into first."
NO_PICTURE_TO_CLICK = "No picture of this screen is shown, so nothing can be clicked on it."
# A real model pressed Control and L, to type an address, and Control and F, to search the page: its own
# browser has both. Told only that one key at a time can be pressed, it pressed them again.
ONE_KEY = (
    "Keys that are pressed together are not available here, and the browser has no address bar and no search "
    "of its own here: use what the page shows. One key at a time can be pressed, such as Enter. Typing "
    "replaces what a field holds."
)
LIST_CLOSED = "The list is closed."
NO_KEYS_IN_A_LIST = "Keys do not move through a list here: open it, and click an option or type it."
NOT_SCROLLED = "Nothing was scrolled: scroll by an amount other than zero."
LAST = (
    "No more actions can be taken for this request. End now: say what was done, what was found, and what "
    "is left to do."
)
NOT_APPROVED = "The last action was not taken: the user did not approve it."
GAVE_NONE = "The model gave no action that could be taken."
_MOST_MOMENTS = 80  # of one conversation that are kept: the task, and the newest ones
_PAGE = 20000  # characters of a page's text that the model is given to answer a question of its own from
_SCREEN = 1500  # characters of a screen that is told in words, because no picture of it can be shown
_LONGEST_WAIT = 10.0


def _in(picture: Picture, sent: Tuple[int, int], chosen: Chosen) -> Chosen:
    """``chosen`` with its position in the picture of the environment. The model answered in the picture
    that it was sent, which may be a larger one."""
    if chosen.x is None or chosen.y is None or sent == (picture.width, picture.height):
        return chosen
    return replace(chosen, x=chosen.x * picture.width / sent[0], y=chosen.y * picture.height / sent[1])


def _text(message: Any) -> str:
    """What a message says, whether it came as text or in parts."""
    content = getattr(message, "content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            part if isinstance(part, str) else str(part.get("text", "")) if isinstance(part, dict) else ""
            for part in content
        )
    return "" if content is None else str(content)


# What CUGA's loop puts after a message of the user, for a model that calls tools: the results of earlier
# tool calls, under this heading.
_VARIABLES = "\n\n## Available Variables\n\n"


def _cugas_own() -> Tuple[str, Tuple[str, ...]]:
    """What CUGA's loop writes into a conversation by itself, as a message of the user: what it says when
    no tool call is left, and what it says to a model whose reply it could not use."""
    try:
        from cuga.backend.cuga_graph.nodes.cuga_agent_core.graph.graph_nodes import EMPTY_RESPONSE_CORRECTION
        from cuga.backend.cuga_graph.nodes.cuga_agent_core.graph.shared_nodes import (
            TOOL_BUDGET_EXHAUSTED_INSTRUCTION,
        )
        from cuga.backend.cuga_graph.nodes.cuga_lite.adapter.graph_adapter import FC_MODE_VIOLATION_CORRECTION
    except ImportError:  # another version of CUGA keeps them elsewhere: nothing is taken for its own then
        return "", ()
    return TOOL_BUDGET_EXHAUSTED_INSTRUCTION, (EMPTY_RESPONSE_CORRECTION, FC_MODE_VIOLATION_CORRECTION)


def _watched_as(run_manager: Any) -> Optional[dict]:
    """What a call that is passed on is made with, so that whoever watches this model's calls sees that
    one too: its tokens are counted, and it is in the trace."""
    watching = getattr(run_manager, "inheritable_handlers", None)
    return {"callbacks": list(watching)} if watching else None


def _a_message(answer: Any) -> AIMessage:
    """What a model answered, as the message that CUGA takes: a model that is no chat model of LangChain's
    may answer with an object of its own."""
    return answer if isinstance(answer, AIMessage) else AIMessage(content=_text(answer))


def _as_the_user_said_it(text: str) -> str:
    """A message of the user without what CUGA's loop put after it."""
    return text.split(_VARIABLES, 1)[0]


def _went_through(reply: str) -> bool:
    """Whether a tool's reply says that what was asked for was done: there is nothing to tell of it that
    the next picture does not show."""
    return reply.startswith(("Done", "Shown", "Already shown"))


@dataclass
class _Asked:
    """What CUGA's messages of one call say."""

    task: str  # what the user said last
    fresh: bool  # the conversation ends with it: nothing was done for it yet
    reply: Optional[str]  # what the tool that was called last answered, when the conversation ends with that
    done: List[str]  # the tool calls since the user spoke last, each with its reply, in words
    last: bool  # no tool call is left for this request: only an answer


@dataclass
class _Talk:
    """What the translator keeps of one conversation."""

    moments: List[Moment] = field(default_factory=list)
    known: bool = False  # a request of this conversation was taken in here
    said: str = ""  # what the user said that the model has not been shown yet
    note: str = ""  # what came of the last action, to tell with the next picture
    cursor: Optional[str] = None  # the id of the element that the model put the cursor into
    opened: Optional[str] = None  # the id of the choice whose list the model opened
    rows: List[Tuple[str, Box]] = field(default_factory=list)  # that list, as the last picture showed it
    confirming: bool = False  # the last tool call was the one that asks the user to approve
    looked: bool = False  # the last tool call was the one that opens the session
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class _Bound:
    """What ``bind_tools`` returns: the translator, for a model call that may end in a tool call."""

    def __init__(self, owner: "Translator") -> None:
        self._owner = owner

    async def ainvoke(self, messages: Sequence[Any], config: Optional[dict] = None) -> AIMessage:
        return await self._owner.chosen(messages, config)


class Translator(BaseChatModel):
    """``picture_model`` reads pictures and speaks ``dialect``. ``use`` is the environment it operates.

    ``asks`` is how often the picture model may be asked within one call of CUGA: an answer that is not
    an action of the environment, such as a click where nothing is, is told to it with the screen, and
    it is asked again: eight times at most, since a real model takes several such steps in a row, as
    when it opens the list of a choice, closes it and opens it again. ``conversations`` is how many
    conversations are kept in memory at once.
    ``scale`` is how many times larger than the environment gave it a picture is sent to the model: 1,
    as by default, sends it as it is. A model that reads small text wrong at the size of a window is
    sent a larger one. A position that it answers is in the picture that it was sent, and is brought
    back to the picture of the environment before anything is asked of it.
    ``asked`` counts how often the picture model was asked, in all.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    # Not in what the model prints of itself: a trace prints that for every call.
    picture_model: Any = Field(repr=False)
    use: Any = Field(repr=False)
    dialect: Any = Field(repr=False)
    asks: int = 8
    conversations: int = 64
    scale: float = 1.0
    asked: int = 0
    _talks: "OrderedDict[SessionKey, _Talk]" = PrivateAttr(default_factory=OrderedDict)

    def __init__(
        self,
        picture_model: Any,
        use: Any,
        dialect: Dialect,
        *,
        asks: int = 8,
        conversations: int = 64,
        scale: float = 1.0,
    ) -> None:
        super().__init__(
            picture_model=picture_model,
            use=use,
            dialect=dialect,
            asks=max(1, asks),
            conversations=max(1, conversations),
            scale=scale,
        )

    @property
    def _use(self) -> Any:
        return self.use

    @property
    def _dialect(self) -> Dialect:
        return self.dialect

    @property
    def _llm_type(self) -> str:
        return "computer-use-translator"

    @property
    def model_name(self) -> str:
        """The name of the model behind the translator, for whoever asks the agent's model for its name."""
        inner = self.picture_model
        return str(
            getattr(inner, "model_name", None) or getattr(inner, "model_id", None) or type(inner).__name__
        )

    # ── What CUGA asks of a model ────────────────────────────────────────────

    def bind_tools(self, tools: Sequence[Any], *, tool_choice: Any = None) -> _Bound:
        """What CUGA calls with tools bound. The tools are the agent's, and so the environment's: they are
        called by the names that the adapter gives them, whatever ``tool_choice`` says. It is another
        object than the translator: CUGA takes a model that gives itself back for one that could not be
        given tools."""
        return _Bound(self)

    async def _agenerate(
        self, messages: List[Any], stop: Optional[List[str]] = None, run_manager: Any = None, **kwargs: Any
    ) -> ChatResult:
        """A call without tools. CUGA makes one when no tool call is left for the request: the model is then
        told to end, and what it says is the answer. Any other such call is not about the application, and
        is the picture model's to answer: its arguments are a provider's own, and are passed on."""
        config = _watched_as(run_manager)
        if self._read(messages).last:
            said = await self.chosen(messages, config, last=True)
        else:
            said = _a_message(await self.picture_model.ainvoke(messages, config=config, stop=stop, **kwargs))
        return ChatResult(generations=[ChatGeneration(message=said)])

    def _generate(
        self, messages: List[Any], stop: Optional[List[str]] = None, run_manager: Any = None, **kwargs: Any
    ) -> ChatResult:
        """The same without waiting, for a caller that does not wait: only what is passed on."""
        config = _watched_as(run_manager)
        said = _a_message(self.picture_model.invoke(messages, config=config, stop=stop, **kwargs))
        return ChatResult(generations=[ChatGeneration(message=said)])

    def with_structured_output(self, schema: Any, **kwargs: Any) -> Any:
        """An answer in a given form is not about the application either: the picture model's to give, with
        whatever its provider takes for it."""
        return self.picture_model.with_structured_output(schema, **kwargs)

    async def chosen(
        self, messages: Sequence[Any], config: Optional[dict], *, last: bool = False
    ) -> AIMessage:
        """The next thing to do in the conversation of the run that calls: one tool call, or the answer."""
        key, instead = self._use._conversation()  # noqa: SLF001 - the conversation, as the tools find it
        if key is None:
            return AIMessage(content=instead)
        asked = self._read(messages)
        talk = self._talk(key)
        async with talk.lock:
            return await self._next(key, talk, asked, config, last=last or asked.last)

    # ── One call ─────────────────────────────────────────────────────────────

    async def _next(
        self, key: SessionKey, talk: _Talk, asked: _Asked, config: Optional[dict], *, last: bool
    ) -> AIMessage:
        use = self._use
        if asked.reply is not None and not last:
            pending = use.pending(key.conversation)
            if pending is not None and pending.id in asked.reply:
                # The tool asks for the user's approval. The request and its summary go on as they were given.
                talk.confirming, talk.looked = True, False
                return self._call(use.confirm_tool, request=pending.id, summary=pending.summary)
        if asked.fresh or not talk.known:
            # The user spoke: the task, what they answered, or what they ask next. Or the conversation is
            # no longer held here, in the middle of a request: it goes on from what CUGA holds of it.
            talk.said, talk.note = asked.task, ""
            if asked.fresh and talk.confirming:
                talk.note = NOT_APPROVED  # a run that the user refused ends there: the next message is theirs
            if not asked.fresh and asked.done:
                talk.said += "\n\nSo far, for this request:\n" + "\n".join(f"- {one}" for one in asked.done)
            if not talk.known and use._secrets:  # noqa: SLF001
                names = ", ".join(sorted(use._secrets))  # noqa: SLF001
                talk.said += f"\n\nTo type a stored secret, type secret:NAME in place of its value. Known names: {names}."
        elif asked.reply is not None and not _went_through(asked.reply):
            talk.note = asked.reply
        looked, talk.looked = talk.looked and not asked.fresh, False
        talk.known, talk.confirming = True, False

        note = talk.note
        for _ in range(self.asks):
            if use.stepper.view(key) is None:
                # No session is open. A model that calls tools opens it with the tool to look, and so it is
                # opened here: once. Where that did not open it, its reply says why.
                if use.model_looks and not last and not looked:
                    talk.looked = True
                    return self._call(use.look_tool)
                why = asked.reply if looked and asked.reply else None
                return self._answer(why or use._screen_text(key.conversation).partition("\n")[2])  # noqa: SLF001
            picture = await self._picture(key)
            if picture is None:
                return self._answer((await use.stepper.look(key)).text)
            if last:
                note = "\n".join(part for part in (note, LAST) if part)
            picture = self._with_its_list(talk, picture)
            sent = self._show(key, talk, talk.said, note, picture)
            talk.said = talk.note = ""
            answer = await self.picture_model.ainvoke(self._dialect.request(talk.moments), config=config)
            self.asked += 1
            words = _text(answer)
            talk.moments.append(Said(words))
            try:
                chosen = _in(picture, sent, self._dialect.read(words, sent))
            except Unreadable as wrong:
                note = f"Your last answer could not be read: {wrong}. Answer with one action."
                continue
            if chosen.kind in (DONE, ASK):
                return self._answer(chosen.text)
            if last:
                # It was told that nothing can be done any more. What it thought is what there is to say.
                return self._answer(chosen.said)
            taken = await self._taken(key, talk, chosen, picture, config)
            if isinstance(taken, AIMessage):
                return taken
            note = taken
        return self._answer(f"{GAVE_NONE} It was told last: {note}" if note else GAVE_NONE)

    async def _taken(
        self, key: SessionKey, talk: _Talk, chosen: Chosen, picture: Picture, config: Optional[dict]
    ) -> Any:
        """What an action of the model comes to: a tool call for CUGA, or what the model is told in its
        place, with the screen."""
        use, screen = self._use, picture.observation
        specs = use.stepper.specs

        def call(action: str, **arguments: Any) -> Any:
            if action not in specs:
                return f"There is no such action here: {chosen.name}."
            return self._call(f"{use.prefix}_{action}", **arguments)

        # A list that the last picture showed open is closed by whatever comes next, as in a browser.
        was_open, rows = talk.opened, talk.rows
        talk.opened, talk.rows = None, []
        if chosen.kind == CLICK:
            if picture.image is None or chosen.x is None or chosen.y is None:
                return NO_PICTURE_TO_CLICK
            for option, row in rows:
                if row.holds(chosen.x, chosen.y):
                    return call("choose", element=was_open, option=option)
            if rows:
                # A click beside an open list closes the list and does nothing else, as in a browser:
                # what the click was aimed at stood in a picture with the list drawn over it.
                return LIST_CLOSED
            element = await use.stepper.at(key, chosen.x, chosen.y)
            if element is None:
                return NOTHING_THERE
            place = picture.places.get(element.id)
            if place is None or not place.holds(chosen.x, chosen.y):
                return MOVED
            if element.editable and element.role == "choice":
                talk.cursor = talk.opened = element.id
                _, left_out = rows_of_a_list(place, element.options, (picture.width, picture.height))
                more = (
                    f" {left_out} more options have no room in it: type the one you want." if left_out else ""
                )
                return f'The list of "{element.name}" is open: click the option you want, or type it.{more}'
            if element.editable and element.role == "field":
                # Nothing is sent: what is typed next is put into this field by the environment's own action.
                # A checkbox can be changed too, and is no field to type into: a click on it is a click.
                talk.cursor = element.id
                return f'The cursor is in the field "{element.name}". Type what belongs there.'
            if chosen.selects:
                return f"{chosen.name} is not available here: click once."
            talk.cursor = None
            return call("click", element=element.id)
        if chosen.kind == TYPE:
            held = [talk.cursor, picture.cursor]
            target = next((screen.element(one) for one in held if one and screen.element(one)), None)
            if target is None or not target.editable or target.role not in ("field", "choice"):
                return NO_CURSOR
            if target.role == "choice":
                return call("choose", element=target.id, option=chosen.text)
            return call("type", element=target.id, text=chosen.text)
        if chosen.kind == KEYS:
            if rows:
                # A key closes the list and goes no further. The keys that move through such a list in a
                # browser are not followed here: an option is clicked, or typed.
                only_closes = chosen.keys == ("escape",)
                return LIST_CLOSED if only_closes else f"{LIST_CLOSED} {NO_KEYS_IN_A_LIST}"
            if len(chosen.keys) != 1:
                return ONE_KEY
            stands_for = picture.keys.get(chosen.keys[0])
            if stands_for is not None:
                return call("click", element=stands_for)  # as a key answers a box of a browser
            if chosen.keys[0] == "tab":
                # The key that moves on to the next field. The field that the model clicked no longer
                # holds the cursor after it: the application says where its cursor is, with the next picture.
                talk.cursor = None
            return call("press", key=chosen.keys[0])
        if chosen.kind == SCROLL:
            # An amount of nothing, or one that is no number, goes neither way: it was taken for up.
            if chosen.amount > 0:
                return call("press", key="page_down")
            if chosen.amount < 0:
                return call("press", key="page_up")
            return NOT_SCROLLED
        if chosen.kind == BACK:
            return call("back")
        if chosen.kind == WAIT:
            seconds = max(0.0, min(float(chosen.amount), _LONGEST_WAIT))
            if use.model_looks:
                return self._call(use.look_tool, wait_seconds=seconds)
            await use.stepper.look(key, wait=seconds)
            return ""
        if chosen.kind == KEPT:
            return ""  # what it noted stands in what it said, and that is sent to it again
        if chosen.kind == READ:
            state = use.stepper.view(key)
            page = render(screen, state=state[1] if state else None, limit=_PAGE).text
            answer = await self.picture_model.ainvoke(
                self._dialect.page_question(page, chosen.text), config=config
            )
            self.asked += 1
            return self._dialect.page_answer(chosen.text, _text(answer).strip() or "(no answer)")
        if chosen.kind == OTHER:
            return f"{chosen.name} is not available here: {chosen.text}."
        return f"There is no such action here: {chosen.name or chosen.kind}."

    # ── The parts ────────────────────────────────────────────────────────────

    async def _picture(self, key: SessionKey) -> Optional[Picture]:
        """The screen now with an image of it. Where the environment gave none, the screen as a look reads
        it, without an image. None when there is no screen to show at all."""
        taken = await self._use.stepper.picture(key)
        if taken is not None:
            return taken
        looked = await self._use.stepper.look(key)
        if looked.observation is None:
            return None
        return Picture(looked.observation, withheld="no picture of this screen could be made")

    def _with_its_list(self, talk: _Talk, picture: Picture) -> Picture:
        """``picture`` with the list of the choice that the model opened drawn into it. The list is no part
        of the page: the model is shown it, and the rows are kept for the click that comes."""
        talk.rows = []
        choice = picture.observation.element(talk.opened) if talk.opened else None
        place = picture.places.get(choice.id) if choice is not None else None
        if picture.image is None or choice is None or place is None:
            return picture
        image, talk.rows, _ = with_a_list(picture.image, place, choice.options, choice.value)
        return replace(picture, image=image)

    def _show(self, key: SessionKey, talk: _Talk, said: str, note: str, picture: Picture) -> Tuple[int, int]:
        """Note what the model is sent now, and keep the pictures of the newest moments only. Returns how
        wide and how high the picture is that it is sent."""
        screen = picture.observation
        if picture.image is None:
            state = self._use.stepper.view(key)
            words = cut(render(screen, state=state[1] if state else None, limit=_SCREEN).text, _SCREEN)
            keys = " ".join(
                f'The key {key} stands for "{screen.element(one).name}".'
                for key, one in picture.keys.items()
                if screen.element(one) is not None
            )
            told = (
                f"No picture of this screen can be shown: {picture.withheld or 'none could be made'}. "
                f"{keys + ' ' if keys else ''}In words, the screen is:\n{words}"
            )
            note = "\n".join(part for part in (note, told) if part)
        elif not screen.stable:
            note = "\n".join(
                part for part in (note, "The screen had not settled when this picture was taken.") if part
            )
        if talk.cursor is not None and screen.element(talk.cursor) is None:
            talk.cursor = None  # the field that held the cursor is not on the screen any more
        image, size = picture.image, (picture.width, picture.height)
        if image is not None and self.scale != 1:
            image = enlarged(image, self.scale)
            size = size_of(image)
        talk.moments.append(Shown(said=said, note=note, image=image, address=screen.address))
        kept = 0
        for at in range(len(talk.moments) - 1, -1, -1):
            moment = talk.moments[at]
            if isinstance(moment, Shown) and moment.image is not None:
                kept += 1
                if kept > max(self._dialect.images, 1):
                    talk.moments[at] = replace(moment, image=None)
        if len(talk.moments) > _MOST_MOMENTS:
            del talk.moments[1 : len(talk.moments) - _MOST_MOMENTS + 1]  # the task stays
        return size

    def _talk(self, key: SessionKey) -> _Talk:
        talk = self._talks.get(key)
        if talk is None:
            talk = self._talks[key] = _Talk()
        self._talks.move_to_end(key)
        while len(self._talks) > self.conversations:
            self._talks.popitem(last=False)
        return talk

    def _call(self, tool: str, **arguments: Any) -> AIMessage:
        call = {"name": tool, "args": arguments, "id": f"call_{uuid.uuid4().hex[:16]}", "type": "tool_call"}
        return AIMessage(content="", tool_calls=[call])

    def _answer(self, text: str) -> AIMessage:
        """The answer for the user: what ends the model's turn. What is fenced as code in it would be taken
        by CUGA's loop for code that the model wants run."""
        return AIMessage(content=(text or GAVE_NONE).replace("```", "'''"))

    def _read(self, messages: Sequence[Any]) -> _Asked:
        """What the user asked and what came of the last tool call, from CUGA's messages of one call. The
        system message, the screen in words and what CUGA says by itself are for a model that reads them."""
        no_calls_left, corrections = _cugas_own()
        marks = (f"## The application ({self._use.name})", f"## The application now ({self._use.name})")
        body = [message for message in messages if not isinstance(message, SystemMessage)]
        last = False
        while body and isinstance(body[-1], HumanMessage):
            text = _text(body[-1])
            if no_calls_left and text == no_calls_left:
                last = True
            elif not any(mark in text for mark in marks):
                break
            body.pop()
        body = [m for m in body if not (isinstance(m, HumanMessage) and _text(m) in corrections)]
        task = ""
        done: List[str] = []
        calls: Dict[str, str] = {}
        for message in body:
            if isinstance(message, HumanMessage):
                task, done, calls = _as_the_user_said_it(_text(message)), [], {}
            elif isinstance(message, ToolMessage):
                called = calls.pop(str(getattr(message, "tool_call_id", "")), None) or str(
                    message.name or "a tool"
                )
                done.append(f"{called}: {cut(_text(message), 300)}")
            elif isinstance(message, AIMessage):
                for call in message.tool_calls or []:
                    given = ", ".join(f"{name}={value!r}" for name, value in (call.get("args") or {}).items())
                    calls[str(call.get("id"))] = f"{call.get('name')}({given})"
        reply = _text(body[-1]) if body and isinstance(body[-1], ToolMessage) else None
        fresh = bool(body) and isinstance(body[-1], HumanMessage)
        return _Asked(task=task, fresh=fresh, reply=reply, done=done, last=last)
