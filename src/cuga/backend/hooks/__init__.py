"""Lifecycle hooks for CUGA agents (experimental).

Subclass ``AgentHooks``, override the hooks you need and pass instances to ``CugaAgent(hooks=[...])``. A hook may
observe, add text to the system prompt, block a code block or a tool call, or send the agent back before it replies.

| Hook               | Called                                   | Return value                                    |
|--------------------|------------------------------------------|-------------------------------------------------|
| session_start      | first message of a thread                | observe                                         |
| on_user_message    | each user message                        | answer → returned without running the agent     |
| before_llm_call    | each model call of the agent loop        | text appended to the system prompt (this call)  |
| after_llm_call     | each model output                        | observe                                         |
| after_plan         | before a CodeAct block runs              | message → the block is not run; model sees it   |
| before_tool_call   | before each tool call                    | message → the call fails with HookBlocked       |
| after_tool_call    | after each tool call                     | message → attached to the tool result           |
| before_reply       | before invoke() returns an answer        | message → new turn; answer → replaces the reply |
| on_task_end        | after the final answer                   | observe                                         |

A hook is a normal method or an ``async def`` method, which CUGA awaits, for example to ask a policy service::

    class PolicyHooks(AgentHooks):
        on_error = "block"  # a check that failed does not let the call through

        async def before_tool_call(self, tool, args):
            decision = await client.check(tool, args)
            return None if decision.allowed else decision.reason

Hooks run one after the other, and a tool call starts only after every ``before_tool_call`` returned. While an async
hook waits, other conversations go on; a normal method that waits stops them all. A hook sets its own time limit.
An async hook cannot run when a tool is called synchronously (``tool.invoke``): that call is blocked.

When a hook raises an error, CUGA logs it and goes on. With ``on_error = "block"``, an error in ``before_tool_call`` or
``after_plan`` stops the tool call or the code block instead.

A hook with ``asks_user = True`` can ask the user before a call runs::

    class Confirm(AgentHooks):
        asks_user = True

        async def before_tool_call(self, tool, args):
            if tool == "pay" and not await store.has_yes(current_run().thread_id, args):
                return AskUser(f"Pay {args['amount']} euros?", data={"args": args})

        async def on_user_answer(self, data, answer):
            await store.save(current_run().thread_id, data["args"], answer)

The run pauses, and the page of the server shows a card with this text. (In the SDK it is ``pending_interaction`` with the
kind ``hook_question``; resume with ``result=True`` or ``False``.) After the answer, CUGA calls ``on_user_answer`` and
tells the model to make the call again. **The hook checks that call too, so it must keep the yes** and compare the
arguments. A new message instead of an answer drops the question. In chat mode nobody can be asked, so the call is blocked.

A question can have several answers: ``AskUser("Why?", choices={"ill": "I am ill", "project": "The project moved"})``.
The card has one button for each, and ``on_user_answer`` (in the SDK, ``result``) gets the value, for example ``"ill"``.

The CUGA server loads hooks from a setting, for all its agents::

    [hooks]
    load = ["my_package.hooks:create"]  # a function or class that returns one hook or a list

The server does not start when a hook cannot be loaded. ``current_run()`` gives a hook the conversation, the signed-in
user and the agent. In the server, only the model, plan and tool hooks run, as in ``stream()``. An agent with a
supervisor or an E2B sandbox is refused, because hooks do not see its tool calls. Browser actions are not tool calls.

Each method may return ``None``, a string (the message), or a ``HookResult`` with a message, an ``answer``
(on_user_message, before_reply) and details for observers (e.g. which rule decided). ``HookRegistry`` calls all hooks and emits a ``HookEvent`` per hook call;
add a listener with ``agent.hooks.add_listener(fn)`` to stream events.

``before_llm_call`` may also return ``HookResult(ephemeral_user_message=text)``: the text is sent as a user message
at the end of that one model call, after the history. It is sent for that call only and is never saved in the
conversation. Only the instruction that ends a run whose tool budget is spent is sent after it. It is for what is
new on every call, such as the state of something the agent works on: the system prompt then stays the same from
call to call, and what is new stands where the conversation ends. A graph that has no place after the history puts
the text at the end of the system prompt.

``tool_blocked(tool, args, message)`` is not a lifecycle hook: when any hook stops a tool call, every hook is told, to
observe only, because a ``before_tool_call`` hook cannot see what the other hooks said. ``HookRegistry.FEATURES`` lists
what the registry offers beyond the nine hooks (``tool_blocked``, ``failure_report``, ``ephemeral_user_message``, ``async_hooks``, ``on_error``, ``ask_user``).

With Langfuse tracing on (``advanced_features.langfuse_tracing``), each call of a hook method that a hook implements
is one observation ``hook.<name> (<hook class>)`` in the run's trace, with the hook's arguments as input and its decision as output.
``before_tool_call`` and ``after_tool_call`` are children of the tool call they are about when CUGA writes the tool
observations (the SDK's own trace, or a ``create_sdk_tool_handler()`` handler); with a caller's stock Langfuse handler
that handler writes them, and the hook observations are children of the current observation. The observation is current
while the hook runs, so events, model calls and tool calls that the hook records with Langfuse are nested under it.

With native OpenTelemetry (``observability.tracing = "otel"``), each such call is a span ``run_hook <name>`` below the
tool call, the agent loop or the agent that it is about; see ``docs/readme/opentelemetry.md``.

For a step without a model in a Langfuse trace, use ``cuga.backend.observability.langfuse_sdk.observation``::

    with observation("lookup_account", as_type="tool", input={"id": account_id}) as obs:
        obs.update(output=lookup(account_id))
"""

from .registry import (
    HOOK_NAMES,
    AgentHooks,
    AskUser,
    HookBlocked,
    HookEvent,
    HookRegistry,
    HookResult,
    HooksCallback,
    RunInfo,
    current_run,
    wrap_provider_with_hooks,
    wrap_tools_with_hooks,
)

__all__ = [
    "HOOK_NAMES",
    "AgentHooks",
    "AskUser",
    "HookBlocked",
    "HookEvent",
    "HookRegistry",
    "HookResult",
    "HooksCallback",
    "RunInfo",
    "current_run",
    "wrap_provider_with_hooks",
    "wrap_tools_with_hooks",
]
