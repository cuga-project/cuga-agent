"""Prompt formatting for agent spawning."""

from cuga.backend.agent_spawn.options import SpawnAgentOptions, resolve_spawn_agent_options


def format_available_agents_block(
    *, function_calling: bool = False, options: SpawnAgentOptions | None = None
) -> str:
    options = options if options is not None else resolve_spawn_agent_options()
    guidance = (
        "**Ad-hoc subagent spawning is available.** When a skill or task instructs you to use a subagent, "
        "call `spawn_agent` with the full task description and context. "
        "The subagent (SubCuga) inherits all your tools and runs with a completely fresh context — "
        "no prior conversation history. Pass everything the subagent needs in the task string. "
        f"The default is `mode='{options.mode}'`. "
        "Use `mode='sync'` for a single sequential subtask. It waits and returns the subagent's result. "
        "Use `mode='async'` for independent subtasks that can run in parallel. It returns a `future_id` "
        "immediately. Start all independent subtasks before calling `get_agent_result` with each `future_id`. "
        f"The default is `share_workspace={options.share_workspace}`. "
        "Use `share_workspace=True` to share the workspace both ways: the child can read existing session "
        "files and its outputs appear in the parent workspace. Use `share_workspace=False` for an isolated "
        "empty workspace, including parallel writers that would touch the same paths. "
        "Read each result before using it in a follow-up action. Subagent answers may vary in format. "
        "Treat returned strings as opaque data."
    )
    if function_calling:
        return guidance
    return guidance + (
        " After `get_agent_result`, `print` its output in the same code block or an isolated follow-up block. "
        "When passing prior results into a new spawn task, never embed them in nested f-strings or triple quotes — "
        "build the task with concatenation and `json.dumps(...)`, e.g. "
        '`task = "Format as a markdown table. Inputs JSON: " + json.dumps({"cpu": cpu_out, "disk": disk_out})`.'
    )
