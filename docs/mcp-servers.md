# MCP Server Integration

Model Context Protocol (MCP) servers extend Joshu's capabilities by integrating external tools and resources. MCP servers act as a bridge, allowing the LLM to discover and execute tools beyond built-in functionalities.

## Quick Start

### Add an MCP Server

```bash
# Add a stdio-based server
joshu mcp add filesystem --command "npx" --args "-y @modelcontextprotocol/server-filesystem /data"

# Add an HTTP-based server
joshu mcp add github --url "https://api.example.com/mcp" --transport http
```

### List Servers

```bash
joshu mcp list
```

### Connect and Discover Tools

```bash
joshu mcp connect
joshu mcp discover
```

## Configuration

### Config File

Add MCP servers to `~/.joshu/config.yaml`:

```yaml
mcp_enabled: true
mcp_discovery_on_startup: true

mcp_servers:
  filesystem:
    command: "npx"
    args: ["-y", "@modelcontextprotocol/server-filesystem", "/data"]
    transport: "stdio"

  github:
    url: "https://api.example.com/mcp"
    transport: "http"
    include_tools:
      - "search_repositories"
    exclude_tools:
      - "delete_repository"
```

### Using `mcp.json` (Claude Desktop Compatible)

Joshu also supports the standard `mcp.json` format used by Claude Desktop. Create this file at:
- `config/mcp.json` (in your project)
- `~/.joshu/mcp.json` (user-level)
- `./mcp.json` (current directory)

```json
{
  "mcpServers": {
    "github": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-github"],
      "env": {
        "GITHUB_PERSONAL_ACCESS_TOKEN": "${GITHUB_TOKEN}"
      }
    },
    "filesystem": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-filesystem", "/data"]
    }
  }
}
```

**Environment Variable Expansion:** Use `${VAR_NAME}` syntax in `env` values. Variables are expanded from your environment (including `.env` files).

### Configuration Options

| Option | Type | Default | Description |
|--------|------|---------|-------------|
| `mcp_enabled` | boolean | `true` | Enable MCP integration |
| `mcp_discovery_on_startup` | boolean | `true` | Auto-discover tools on startup |
| `mcp_servers` | dict | `{}` | Server configurations |

### Server Configuration

| Field | Type | Description |
|-------|------|-------------|
| `transport` (or `type`) | string | `stdio`, `http` (streamable HTTP) or `sse` (older HTTP+SSE); a server with only a `url` is `http` |
| `command` | string | Command for stdio transport |
| `args` | list | Command arguments |
| `url` | string | URL for HTTP transport |
| `headers` | dict | HTTP headers sent to the server; `${VAR}` is replaced by the environment variable |
| `headers_helper` | string | Command that prints a JSON object of more headers (run at connect, 15 s limit) |
| `oauth` | dict | For `joshu mcp login`: `client_id` (when the server doesn't offer client registration) and `scopes` |
| `enabled` | boolean | Enable/disable server |
| `timeout` | integer | Connection timeout (seconds) |
| `include_tools` | list | Whitelist of tool names |
| `exclude_tools` | list | Blacklist of tool names |

## CLI Commands

| Command | Description |
|---------|-------------|
| `joshu mcp list` | List all configured servers |
| `joshu mcp add <name>` | Add a new server |
| `joshu mcp remove <name>` | Remove a server |
| `joshu mcp status [name]` | Show server status |
| `joshu mcp connect [name]` | Connect to server(s) |
| `joshu mcp disconnect [name]` | Disconnect from server(s) |
| `joshu mcp discover` | Discover available tools |
| `joshu mcp login <name> [--no-browser]` | Log in to a remote server with OAuth |
| `joshu mcp logout <name>` | Forget the saved login |

## OAuth login

Remote servers that need a login answer 401. `joshu mcp login <name>` follows
the MCP authorization spec: it finds the server's authorization server
(protected resource metadata, then the authorization server's metadata),
registers Joshu as a client when the server allows it (otherwise set
`oauth.client_id`), and opens the browser on the login page. The browser comes
back to a local port on 127.0.0.1, and the code is exchanged with PKCE (S256)
and the `resource` parameter. `--no-browser` prints the URL instead (open it
on the same machine: the redirect goes to 127.0.0.1).

Tokens are saved in `~/.joshu/mcp-auth/<name>.json` (readable only by you
where the system allows it), sent as `Authorization: Bearer`, refreshed when
they expire, and only for the URL they were issued for. A configured
`Authorization` header wins over them. `/mcp` and `joshu mcp status` show
whether you are logged in; `joshu mcp logout <name>` removes the tokens.

## Transport Types

### Stdio (Default)

Spawns a subprocess and communicates via stdin/stdout:

```yaml
myserver:
  transport: "stdio"
  command: "python"
  args: ["-m", "my_mcp_server"]
  env:
    API_KEY: "${MY_API_KEY}"
```

### HTTP

Connects to a remote MCP server over HTTP:

```yaml
myserver:
  transport: "http"
  url: "https://api.example.com/mcp"
  timeout: 60
  headers:
    Authorization: "Bearer ${MYSERVER_TOKEN}"
```

Joshu asks for MCP protocol version 2025-06-18 and uses the version the
server answers. The session id the server gives (`Mcp-Session-Id`) and the
protocol version are sent with every later request, and the session is ended
(DELETE) when Joshu disconnects.

`transport: "sse"` is the older HTTP+SSE transport: Joshu opens the event
stream, posts requests to the endpoint the server names and reads the
replies from the stream. A server that doesn't open such a stream is used
over streamable HTTP instead.

## Prompts and resources

Besides tools, MCP servers can offer prompts and resources:

- **Prompts** become slash commands named `/server:prompt`. Arguments are
  `key=value` pairs, or plain words that fill the prompt's arguments in order
  (the last one takes the rest of the line):

  ```
  /github:review_pr 123 security
  /github:review_pr number=123 focus=security
  ```

- **Resources** are attached by writing `@server:uri` in a message; the
  resource's content is added for the model:

  ```
  summarize @notes:todo://this-week
  ```

`/mcp` lists each server's tools, prompts and resources. Typing `/` shows the
prompts in the command menu.

## Security

- Tool names are sanitized to prevent conflicts
- Reserved tool names (`web_search`, etc.) cannot be overridden
- Schema validation prevents malformed tool definitions
- Use `include_tools`/`exclude_tools` to control available tools

## Example: GitHub Server

```yaml
mcp_servers:
  github:
    command: "npx"
    args: ["-y", "@modelcontextprotocol/server-github"]
    transport: "stdio"
    env:
      GITHUB_TOKEN: "${GITHUB_TOKEN}"
    include_tools:
      - "search_repositories"
      - "get_file_contents"
      - "create_issue"
```

## Troubleshooting

### Server Not Connecting

1. Check server is enabled: `joshu mcp status <name>`
2. Verify command exists: Run the command manually
3. Check logs: run with `-v` (`joshu interactive -v`) for debug output

### Tools Not Discovered

1. Ensure server is connected: `joshu mcp connect`
2. Check include/exclude filters in config
3. Run `joshu mcp discover` to see available tools

### Connection Timeout

Increase timeout in server config:

```yaml
myserver:
  timeout: 60  # seconds
```

## See Also

- [Agent Tools](agent.md#tools)
- [Configuration Guide](configuration.md)
