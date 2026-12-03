"""
Hook Events.

Defines the lifecycle events that hooks can intercept.
"""

from enum import Enum


class HookEvent(str, Enum):
    """
    Agent lifecycle events that can be intercepted by hooks.

    Hooks are executed at specific points in the agent workflow:
    - SESSION_START: Beginning of a new session
    - SESSION_END: End of a session
    - BEFORE_AGENT: Before agent processes a prompt
    - AFTER_AGENT: After agent generates a response
    - BEFORE_MODEL: Before sending request to LLM
    - AFTER_MODEL: After receiving response from LLM
    - BEFORE_TOOL_SELECTION: Before selecting tools for a request
    - BEFORE_TOOL: Before executing a specific tool
    - AFTER_TOOL: After a tool has been executed
    - PRE_COMPRESS: Before context window compression
    - NOTIFICATION: When a notification/permission fires
    """

    # Session lifecycle
    SESSION_START = "session_start"
    SESSION_END = "session_end"

    # Agent processing
    BEFORE_AGENT = "before_agent"
    AFTER_AGENT = "after_agent"

    # Model interaction
    BEFORE_MODEL = "before_model"
    AFTER_MODEL = "after_model"

    # Tool execution
    BEFORE_TOOL_SELECTION = "before_tool_selection"
    BEFORE_TOOL = "before_tool"
    AFTER_TOOL = "after_tool"
    # A tool call failed (after after_tool); context from hooks goes to the model
    AFTER_TOOL_FAILURE = "after_tool_failure"
    # The user is about to be asked to approve a call; a hook can answer instead
    PERMISSION_REQUEST = "permission_request"

    # Context management
    PRE_COMPRESS = "pre_compress"

    # Notifications
    NOTIFICATION = "notification"

    # The agent is about to finish a request (a hook can send it back to work)
    STOP = "stop"
    # A sub-agent finished its task
    SUBAGENT_STOP = "subagent_stop"

    @classmethod
    def from_string(cls, value: str) -> "HookEvent":
        """Create HookEvent from string value."""
        try:
            return cls(value.lower())
        except ValueError:
            raise ValueError(f"Invalid hook event: {value}")


# Exit codes for hook scripts
class HookExitCode:
    """
    Exit codes for hook scripts.

    0 = Allow (continue execution)
    2 = Block (abort execution)
    other = Warn (log warning and continue)
    """

    ALLOW = 0
    BLOCK = 2
