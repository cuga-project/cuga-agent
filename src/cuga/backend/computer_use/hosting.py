"""Environments inside the CUGA server.

The server runs no ``CugaAgent``. It builds a graph of its own and runs every conversation through a
loop object. ``host`` gives such a graph what an agent that is given environments gets:

- the environments' tools, on top of the tools the server already has;
- the hook that shows the current screen, the way of calling tools, and which environment each tool acts
  on, as keys that every run of the graph carries in its configuration;
- the environments' instructions, added to the graph's own;
- the approval policy, in the policy system that the graph's runs enforce. The server gives a published
  configuration a copy of the policies, so the shared store is not the place to look.

The environments are the process's, not one graph's. The server replaces a graph when a configuration is
published again, builds another when an agent is edited, and drops graphs without closing them. Every
graph of the process that is given the same environments gets the same adapters: a conversation that
waits for an approval, or whose last action has an outcome nobody knows, goes on in the graph that
replaced its own, and a graph that is dropped leaves no browser or session behind. Each graph keeps its
own policies, and a run is answered by the policies of its own graph. The server closes the environments
when it shuts down.

The server's chat page shows the screen of a conversation as it changes: ``screens`` names the ones it may
show, ``pictures`` gives them, and ``stream`` makes of them what an img element shows. The server checks
that the person asking may read the conversation.

Nothing here is imported by a server that operates no environment.
"""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import aclosing
from dataclasses import dataclass
from typing import Any, AsyncIterator, Awaitable, Dict, Iterable, List, Optional, Sequence, Tuple

from langchain_core.runnables.config import ensure_config

from cuga.backend.cuga_graph.nodes.cuga_lite.providers.base import AppDefinition
from cuga.backend.cuga_graph.nodes.cuga_lite.providers.langchain import DirectLangChainToolsProvider
from cuga.backend.hooks import HookRegistry

from .adapter import ComputerUse, RunPolicies, for_an_agent


# The key under which a run of a graph carries the policies of that graph.
_POLICIES = "computer_use_policies"
_LOG = logging.getLogger("cuga.computer_use")

# How long the sign-offs of a server that is told to stop may take, all of them together. Whoever stops
# the server gives it seconds for its whole shutdown, and a container gets ten for its stop unless its
# deployment says otherwise.
STOP_SECONDS = 4.0


class _Hooks(HookRegistry):
    """The hooks that every run of a graph with environments carries. A run begins with the environments
    made ready: where the loop opens a session and not the model, the model's first prompt holds its screen."""

    def __init__(self, hooks: List[Any], environments: List[ComputerUse]) -> None:
        super().__init__(hooks)
        self._environments = environments

    async def run_stream(self, updates: Any, thread_id: Optional[str]) -> AsyncIterator[Any]:
        if thread_id:
            for adapter in self._environments:
                await adapter.ready(thread_id)
        async with aclosing(super().run_stream(updates, thread_id)) as run:
            async for update in run:
                yield update


class _Host:
    """Stands where the agent stands for an environment. Its hooks know the conversation of the run that
    is under way, and its policies are the ones that run enforces: those of the run's own graph."""

    def __init__(self, hooks: Any) -> None:
        self.hooks = hooks

    @property
    def policies(self) -> Optional[RunPolicies]:
        """None outside a run of a graph that hosts the environments: nothing is enforced there."""
        return (ensure_config().get("configurable") or {}).get(_POLICIES)


class _OnTopOf(DirectLangChainToolsProvider):
    """The environments' tools on top of the provider the server already has.

    It is a direct provider, so the tool loop records the calls of these tools as it records the
    calls of an agent's own tools. Everything else is passed to the provider below.
    """

    APP = "computer_use"

    def __init__(self, tools: List[Any], below: Any, description: str) -> None:
        super().__init__(tools=tools, app_name=self.APP, app_descriptions={self.APP: description})
        self._below = below

    async def initialize(self) -> None:
        """``below`` is ready when this is made. What is checked here is that nothing has two meanings."""
        await super().initialize()
        own = {tool.name for tool in self.tools}
        twice = sorted(tool.name for tool in await self._below.get_all_tools() or [] if tool.name in own)
        if twice:
            raise ValueError(
                f"the server has tools with the names of an environment's tools: {', '.join(twice)}. "
                "Give the environment another prefix."
            )
        if any(app.name == self.APP for app in await self._below.get_apps() or []):
            raise ValueError(
                f"the server has an app named {self.APP}, which is the name of the environments' app"
            )

    async def get_apps(self) -> List[AppDefinition]:
        return [*(await self._below.get_apps() or []), *(await super().get_apps())]

    async def get_tools(self, app_name: str) -> List[Any]:
        if app_name == self.APP:
            return await super().get_tools(app_name)
        return await self._below.get_tools(app_name)

    async def get_all_tools(self) -> List[Any]:
        return [*(await self._below.get_all_tools() or []), *(await super().get_all_tools())]


@dataclass
class Hosted:
    """What a graph of the server holds for the environments it was given."""

    environments: List[ComputerUse]
    special_instructions: str
    run_configurable: Dict[str, Any]
    _host: _Host
    _tools: List[Any]

    def on_top_of(self, provider: Any) -> Any:
        """``provider`` with the environments' tools added, for the tool loop of the graph."""
        names = ", ".join(adapter.name for adapter in self.environments)
        return _OnTopOf(list(self._tools), provider, f"Applications operated through their screens: {names}")

    async def enforced_by(self, policy_system: Any) -> None:
        """Rely on the pauses of ``policy_system``: the one of the graph that is being built. Each
        environment's approval policy is added to it when it is not there."""
        policies = RunPolicies(policy_system)
        for adapter in self.environments:
            await adapter.attach(self._host)
            await adapter.ensure_approval_policy(policies)

    def run_configurable_for(self, policy_system: Any) -> Dict[str, Any]:
        """What every run of a graph whose runs enforce ``policy_system`` carries in its configuration."""
        return {**self.run_configurable, _POLICIES: RunPolicies(policy_system)}

    def with_instructions(self, own: Optional[str]) -> str:
        """The graph's own instructions and the environments', once."""
        if own and self.special_instructions in own:
            return own
        return "\n\n".join(part for part in (own, self.special_instructions) if part)

    async def aclose(self, *, within: Optional[float] = None) -> None:
        """Close the environments, side by side: an application that is slow to sign off takes none of
        the others' time. With ``within``, each is given that many seconds for its sign-offs."""
        await _all_of(adapter.aclose(within=within) for adapter in self.environments)


# The environments that this process hosts, by what names them.
_HOSTED: Dict[Tuple[Any, ...], Hosted] = {}


def _named_by(environments: Sequence[Any]) -> Tuple[Any, ...]:
    """What names a set of environments: an adapter by itself, a folder by its name and where it is looked
    for. An adapter is kept in the key, so no other object can come to stand for it."""
    return tuple(
        ("folder", os.fspath(one), os.getcwd()) if isinstance(one, (str, os.PathLike)) else one
        for one in environments
    )


async def host(environments: Sequence[Any], *, policy_system: Any) -> Hosted:
    """Make ``environments`` ready for a graph of the server whose runs enforce ``policy_system``.

    An environment is a ``ComputerUse`` adapter, or the folder that describes one: its path, or its
    name under ``.cuga/environments``. Every graph that is given the same environments gets the same
    ones: they are made once in the process.
    """
    from cuga.backend.cuga_graph.utils.agent_loop import ENVIRONMENT_TOOLS

    key = _named_by(environments)
    made = _HOSTED.get(key)
    if made is None:
        adapters, given = for_an_agent(environments)
        hooks = _Hooks(given["hooks"], adapters)
        made = Hosted(
            environments=adapters,
            special_instructions=given["special_instructions"] or "",
            run_configurable={
                "cuga_hooks": hooks,
                "cuga_lite_execution_mode": given["execution_mode"],
                "cuga_lite_step_discipline": given["step_discipline"],
                # Which environment each tool acts on, and its action: the chat page shows those steps as theirs.
                ENVIRONMENT_TOOLS: {
                    tool.name: (adapter.name, tool.name[len(adapter.prefix) + 1 :])
                    for adapter in adapters
                    for tool in adapter.tools()
                },
            },
            _host=_Host(hooks),
            _tools=given["tools"],
        )
        _HOSTED[key] = made  # before anything is awaited: a graph built at the same time finds it
        for adapter in adapters:
            if not adapter.keeps_its_record:
                # A server is restarted, and nothing else would tell whoever runs it what goes with it.
                _LOG.warning(
                    "%s: the record of what is done is kept in memory. A restart of the server loses it, and "
                    "with it what is not known about a change that was under way. Name a folder for it with "
                    "journal in its site.yaml.",
                    adapter.name,
                )
    await made.enforced_by(policy_system)
    return made


def _adapters() -> List[ComputerUse]:
    """Every environment that this process hosts, once."""
    found: List[ComputerUse] = []
    for made in _HOSTED.values():
        found += [adapter for adapter in made.environments if adapter not in found]
    return found


def screens(conversation: str) -> List[str]:
    """The environments whose screen a person may watch in ``conversation``: those with a session open in it
    that gives pictures. ``conversation`` is the one that a run of the graph carries."""
    names: List[str] = []
    for adapter in _adapters():
        session = adapter.sessions.get(adapter.key(conversation))
        if session is not None and callable(getattr(session.environment, "pictures", None)):
            names += [] if adapter.name in names else [adapter.name]
    return names


def pictures(conversation: str, environment: str) -> Optional[AsyncIterator[bytes]]:
    """The pictures of ``environment``'s screen in ``conversation``. None when there are none to watch."""
    for adapter in _adapters():
        watch = adapter.pictures(conversation) if adapter.name == environment else None
        if watch is not None:
            return watch
    return None


# What ``stream`` gives: pictures one after another, which an img element shows as they come.
STREAM_TYPE = "multipart/x-mixed-replace; boundary=picture"
_NEXT = b"--picture\r\nContent-Type: image/jpeg\r\n\r\n"


async def stream(pictures: AsyncIterator[bytes], *, most_per_second: float = 10.0) -> AsyncIterator[bytes]:
    """``pictures`` as the body of a reply of ``STREAM_TYPE``, until they end.

    A browser shows a picture of such a stream once the head of the next one has come. The pictures of a
    page come only when it changes, so each one is sent with the head of the next: the newest picture of a
    page that has stopped changing is shown too. When more come than ``most_per_second``, the newest is
    sent and the others are skipped.
    """
    yield _NEXT
    async with aclosing(pictures) as each:
        async for picture in each:
            yield picture + b"\r\n" + _NEXT
            await asyncio.sleep(1 / most_per_second)
    yield b"\r\n--picture--\r\n"


async def _all_of(closes: Iterable[Awaitable[None]]) -> None:
    """Every one of them side by side. One that fails does not keep the others from ending: what it
    failed with is raised when all have ended."""
    ended = await asyncio.gather(*closes, return_exceptions=True)
    for failure in ended:
        if isinstance(failure, BaseException):
            raise failure


async def close_all(*, within: Optional[float] = STOP_SECONDS) -> None:
    """Close every environment that this process hosts, and their sessions. For the server's shutdown:
    the sign-offs are given ``within`` seconds, all of them together."""
    hosted = list(_HOSTED.values())
    _HOSTED.clear()
    await _all_of(made.aclose(within=within) for made in hosted)
