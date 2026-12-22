"""Check the example without an LLM: a scripted model drives the same pause and resume.

Run:  cd docs/examples/user_interaction && uv run --project ../../../ python check.py
"""

import asyncio
import os

os.environ.setdefault(
    "OPENAI_API_KEY", "unused"
)  # the scripted model needs no key; the answer node is built anyway

from langchain_core.messages import AIMessage

from cuga import CugaAgent, InteractionPendingError, InteractionResume
from main import get_sales, open_table_editor, save_report, table_editor


class ScriptedModel:
    def __init__(self, replies):
        self.replies = list(replies)

    def bind_tools(self, tools, **kwargs):
        return self

    async def ainvoke(self, messages, config=None, **kwargs):
        return self.replies.pop(0)


def code(body: str) -> AIMessage:
    return AIMessage(content=f"```python\n{body}\n```")


async def main() -> None:
    model = ScriptedModel(
        [
            code("rows = await get_sales(region='emea')\nedited = await open_table_editor(rows=rows)"),
            code(
                "print(await save_report(rows=edited['rows']))\nprint(sum(r['qty'] * r['price'] for r in edited['rows']))"
            ),
            AIMessage(content="Saved. Total revenue: 155."),
        ]
    )
    agent = CugaAgent(
        tools=[get_sales, open_table_editor, save_report], model=model, auto_load_policies=False
    )

    result = await agent.invoke("Load EMEA sales, let me edit them, then save.", thread_id="check")
    pending = result.pending_interaction
    assert pending and pending.kind == "table_designer", result.answer
    try:
        await agent.invoke("something else", thread_id="check")
        raise AssertionError("a new message must be refused while an interaction is pending")
    except InteractionPendingError:
        pass

    rows = table_editor(pending.data["draft_id"])
    done = await agent.invoke(
        None,
        thread_id="check",
        resume=InteractionResume(id=pending.id, status="resolved", result={"rows": rows}),
    )
    assert done.pending_interaction is None and done.variables["edited"] == {"rows": rows}
    print("OK:", done.answer)


if __name__ == "__main__":
    asyncio.run(main())
