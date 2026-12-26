# Chat Session and Tool Scheduling

The Chat Session and Tool Scheduling modules provide infrastructure for managing conversational interactions and tool execution during agent processing.

## Overview

This system includes:

- **Chat Session Management** - History, checkpointing, and lifecycle
- **Tool Scheduler** - Approval modes, queuing, and execution control
- **Hook System** - Lifecycle hooks for pre/post processing
- **Credential Storage** - API key and OAuth management

## Chat Sessions

### ChatSession

Manages a single conversation session:

```python
from joshu.core.chat_session import (
    ChatSession,
    ChatSessionConfig,
    ChatMessage,
)

# Create session
config = ChatSessionConfig(
    model="gpt-4o",
    system_prompt="You are a helpful assistant.",
    temperature=0.7,
)
session = ChatSession(config)

# Start session
session.start()

# Add messages
session.add_user_message("Hello!")
response = session.add_assistant_message("Hi there!")

# Get messages for API
messages = session.get_messages_for_api()
```

### ChatMessage

Messages with role-based factory methods:

```python
# Create messages
msg = ChatMessage.system("You are a coder")
msg = ChatMessage.user("Write Python code")
msg = ChatMessage.assistant("Here's the code...")
msg = ChatMessage.tool("Result", tool_call_id="xyz", name="run_code")

# Convert to API format
data = msg.to_dict()
```

### Session Checkpointing

Save and restore session state:

```python
# Create checkpoint
checkpoint = session.create_checkpoint("before_refactor")

# Make changes
session.add_user_message("Refactor the code")
session.add_assistant_message("Done!")

# Restore if needed
session.restore_checkpoint("before_refactor")

# Reset completely
session.reset()
```

### ChatHistory

Manages message history with trimming:

```python
from joshu.core.chat_session import ChatHistory

history = ChatHistory(max_messages=100)

# Add messages
history.add(ChatMessage.user("Hello"))
history.add(ChatMessage.assistant("Hi"))

# Get for API (curated or full)
messages = history.get_for_api(curated=False)

# Get last N
recent = history.get_last_n(5)
```

## Tool Scheduler

### CoreToolScheduler

Manages tool call lifecycle with approval:

```python
from joshu.core.tool_scheduler import (
    CoreToolScheduler,
    ToolSchedulerConfig,
    ApprovalMode,
)

# Configure scheduler
config = ToolSchedulerConfig(
    approval_mode=ApprovalMode.SAFE_ONLY,
    safe_tools=["read_file", "list_dir", "web_search"],
    max_output_display=2000,
)
scheduler = CoreToolScheduler(config)

# Schedule a tool call
call = scheduler.schedule(
    tool_name="execute_code",
    arguments={"code": "print('hello')"},
)

# Check if approval needed
if call.requires_approval:
    # Wait for user approval
    scheduler.approve(call.call_id)
```

### ApprovalMode

```python
class ApprovalMode(Enum):
    AUTO_APPROVE = "auto_approve"  # Approve all
    MANUAL = "manual"              # Require confirmation
    SAFE_ONLY = "safe_only"        # Auto-approve safe tools
    NEVER = "never"                # Reject all
```

### ScheduledToolCall

```python
@dataclass
class ScheduledToolCall:
    call_id: str
    tool_name: str
    arguments: Dict[str, Any]
    status: ToolCallStatus
    requires_approval: bool
    result: Optional[str]
    error: Optional[str]
```

### Output Truncation

```python
# Truncate long output
output = scheduler.truncate_output(
    output=very_long_string,
    call_id=call.call_id,  # Saves full output to temp file
)
```

## Hook System

### HookDispatcher

Register Python, shell command, script, HTTP, or prompt hooks through `joshu.hooks`:

```python
from joshu.hooks import (
    HookDispatcher,
    HookEvent,
    HookPayload,
    HookResponse,
    HookResult,
    configure_hooks_from_settings,
    get_hook_dispatcher,
)

dispatcher = get_hook_dispatcher()

# Register a Python hook
def log_tool_call(payload: HookPayload) -> HookResponse:
    print(f"Tool: {payload.data.get('tool_name')}")
    return HookResponse(action="allow")

dispatcher.register_python_hook(HookEvent.BEFORE_TOOL, log_tool_call)

# Register a shell command hook
dispatcher.register_command_hook(
    event=HookEvent.BEFORE_TOOL,
    command="python .joshu/hooks/audit.py",
    timeout=15,
)
```

### HookEvent

Available lifecycle events (defined in `joshu.hooks.events`):

```python
class HookEvent(str, Enum):
    SESSION_START = "session_start"
    SESSION_END = "session_end"
    BEFORE_AGENT = "before_agent"
    AFTER_AGENT = "after_agent"
    BEFORE_TOOL = "before_tool"
    AFTER_TOOL = "after_tool"
    AFTER_TOOL_FAILURE = "after_tool_failure"
    PERMISSION_REQUEST = "permission_request"
    PRE_COMPRESS = "pre_compress"
    NOTIFICATION = "notification"
    STOP = "stop"
    SUBAGENT_STOP = "subagent_stop"
```

### HookPayload and HookResponse

Payloads and responses exchanged with hooks:

```python
@dataclass
class HookPayload:
    event: HookEvent
    session_id: str
    data: Dict[str, Any]
    timestamp: str

@dataclass
class HookResponse:
    action: Literal["allow", "block", "modify"] = "allow"
    modified_data: Optional[Dict[str, Any]] = None
    message: Optional[str] = None
    additional_context: Optional[str] = None
    permission: Optional[str] = None      # "allow" or "ask" for before_tool
    updated_input: Optional[Dict[str, Any]] = None
```

### Dispatching Hooks

```python
payload = HookPayload(
    event=HookEvent.BEFORE_TOOL,
    session_id=session.session_id,
    data={"tool_name": "read_file", "arguments": {"path": "README.md"}},
)

result: HookResult = dispatcher.dispatch(HookEvent.BEFORE_TOOL, payload)

if result.should_block:
    reason = result.response.message if result.response else result.error
    print(f"Blocked: {reason}")
elif result.modified_data:
    data = result.modified_data
```

See [Hooks System](hooks.md) for YAML configuration, HTTP hooks, prompt hooks, and Claude Code compatibility.

## Credential Storage

`joshu.core.credentials` manages API keys saved by `/login` in `~/.joshu/.env` (`KEY=value` lines, written with `0o600` owner-only permissions where supported). Saved keys are loaded after the process environment and project `.env` (which win) and recorded so they are not passed on to child shell commands.

### Saving, Reading, and Removing API Keys

```python
from joshu.core.credentials import (
    credentials_path,
    load_environment,
    load_saved_keys,
    remove_key,
    save_key,
    saved_key,
)

# Inspect where saved credentials live (~/.joshu/.env)
env_file = credentials_path()

# Save a key and set it in os.environ for the current process
save_key("OPENAI_API_KEY", "sk-...")

# Read a saved key back from ~/.joshu/.env (None if absent)
key = saved_key("OPENAI_API_KEY")

# Forget a saved key (and unset it from os.environ if it came from the file)
removed = remove_key("OPENAI_API_KEY")
```

### Loading Environment at Startup

```python
from joshu.core.credentials import load_environment, load_saved_keys

# Load project .env (walking up from cwd) and ~/.joshu/.env,
# tracking loaded secret variables so child commands do not inherit them
load_environment()

# Or load only ~/.joshu/.env without overriding existing environment variables
load_saved_keys()
```

## Best Practices

1. **Session per conversation**: Create new session for each conversation
2. **Checkpoint before risky ops**: Save before major changes
3. **Use SAFE_ONLY mode**: Auto-approve only safe tools
4. **Register hooks early**: Set up hooks before starting sessions
5. **Truncate outputs**: Limit display size for large outputs

## See Also

- [Agent Tools](agent.md#tools) - Tool registration and execution
- [Hooks System](hooks.md) - Configuring shell, HTTP, and prompt hooks
- [Configuration](configuration.md) - System settings
