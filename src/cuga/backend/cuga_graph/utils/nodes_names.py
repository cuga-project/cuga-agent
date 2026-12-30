"""
Constants file containing all hardcoded node names and action IDs used in the agent graph.
"""


# Node Names
class NodeNames:
    """Constants for node names in the agent graph."""

    END = "__end__"
    SUGGEST_HUMAN_ACTIONS = "SuggestHumanActions"
    CUGA_LITE = "CugaLite"
    CUGA_SUPERVISOR = "CugaSupervisor"
    CUGA_BROWSER = "CugaBrowser"
    ENTRY_ROUTER = "EntryRouter"
    WAIT_FOR_RESPONSE = "WaitForResponse"
    CHAT_AGENT = "ChatAgent"
    FINAL_ANSWER_AGENT = "FinalAnswerAgent"
    MEMORY_AGENT = "MemoryAgent"


# Action IDs
class ActionIds:
    """Constants for human-in-the-loop action IDs."""

    FLOW_APPROVE = "flow_approve"
    NEW_FLOW_APPROVE = "new_flow_approve"
    CONSULT_WITH_HUMAN = "consult_with_human"
    TOOL_APPROVAL = "tool_approval"
    AGENT_APPROVAL = "agent_approval"
    USER_INTERACTION = "user_interaction"  # a tool paused the run for the host application's UI


# Message Prefixes
class MessagePrefixes:
    """Constants for message content prefixes."""

    ANSWER_PREFIX = "\n\nAnswer: "
