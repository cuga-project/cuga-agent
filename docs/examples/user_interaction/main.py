"""A tool pauses the run so the user can edit a table in the host application's UI (#1254).

The tool stores a draft and returns ``UserInteraction``. Its ``metadata={"user_interaction": True}`` lets it
pause the run. ``invoke()`` returns the request as ``result.pending_interaction``. The host shows its own
table editor, then resumes once with the final rows. The agent continues with exactly those rows, without
calling the tool again.

Run:  cd docs/examples/user_interaction && uv run --project ../../../ python main.py
"""

import asyncio
import uuid

from langchain_core.tools import tool

from cuga import CugaAgent, InteractionResume, UserInteraction

DRAFTS: dict = {}  # the host application's own draft store


@tool
def get_sales(region: str) -> list:
    """Return the Q4 sales rows (sku, qty, price) of a region."""
    return [{"sku": "A-1", "qty": 10, "price": 5.0}, {"sku": "B-2", "qty": 4, "price": 20.0}]


@tool
def open_table_editor(rows: list) -> UserInteraction:
    """Open the table editor so the user can review and edit rows. Returns the edited rows."""
    draft_id = f"draft-{uuid.uuid4().hex[:8]}"
    DRAFTS[draft_id] = rows  # the tool's own work runs normally before the pause
    return UserInteraction(kind="table_designer", data={"draft_id": draft_id})


open_table_editor.metadata = {"user_interaction": True}  # the opt-in: only marked tools can pause the run


@tool
def save_report(rows: list) -> str:
    """Save the final report rows."""
    return f"saved {len(rows)} rows"


def table_editor(draft_id: str) -> list:
    """Stands in for the host's UI: the user changes a quantity and saves."""
    rows = [dict(r) for r in DRAFTS[draft_id]]
    rows[0]["qty"] = 15
    return rows


async def main() -> None:
    agent = CugaAgent(tools=[get_sales, open_table_editor, save_report])
    thread_id = "user-42"

    result = await agent.invoke(
        "Load the Q4 sales for EMEA, let me edit the table, then save my edited rows and tell me the total revenue.",
        thread_id=thread_id,
    )
    while result.pending_interaction:  # a tool may ask more than once in one task
        pending = result.pending_interaction
        # After a page reload or a reconnect: pending = await agent.get_pending_interaction(thread_id)
        print(f"Paused: {pending.kind} {pending.data}")
        if pending.kind == "table_designer":
            resume = InteractionResume(
                id=pending.id, status="resolved", result={"rows": table_editor(pending.data["draft_id"])}
            )
        else:
            resume = InteractionResume(id=pending.id, status="cancelled", reason="not supported by this UI")
        result = await agent.invoke(None, thread_id=thread_id, resume=resume)

    print(result.answer)  # total revenue of the edited rows: 15*5 + 4*20 = 155


if __name__ == "__main__":
    asyncio.run(main())
