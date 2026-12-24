// The assistants a person may connect, and what each is given: one list, so Home and the token
// dialog show the same. The commands are the README's (docs/install.md names the same ones). Where
// the token is not known, a placeholder stands in its place.

export const TOKEN_PLACEHOLDER = "<token>";

export interface ClientDocs {
  label: string;
  url: string;
}

// A word for a POSIX shell, in single quotes, so that no character in an address or a token can end
// the word or start another command.
export function shellWord(value: string): string {
  return `'${value.replace(/'/g, `'\\''`)}'`;
}

// A TOML basic string: quotes and backslashes escaped, control characters as \u escapes.
export function tomlString(value: string): string {
  const escaped = value
    .replace(/\\/g, "\\\\")
    .replace(/"/g, '\\"')
    // eslint-disable-next-line no-control-regex
    .replace(/[\u0000-\u001f\u007f]/g, (c) => `\\u${c.charCodeAt(0).toString(16).padStart(4, "0")}`);
  return `"${escaped}"`;
}

export interface Client {
  id: string;
  label: string;
  // What the text is, said in a line above it. Null: there is nothing to copy for this client.
  lead: string | null;
  // The text to copy, or null where this client cannot reach MCParr (see `cannot`).
  text: (address: string, secret: string) => string | null;
  // One honest sentence, where there is nothing to copy.
  cannot?: string;
  // A second text for a client that needs two (a setting and a file), with its own line above.
  second?: { lead: string; label: string; text: (address: string, secret: string) => string };
  // A caution that goes with the text.
  note?: string;
  docs: ClientDocs | null;
}

export const CLIENTS: readonly Client[] = [
  {
    id: "claude-code",
    label: "Claude Code",
    lead: "Run this in a terminal:",
    text: (address, secret) =>
      `claude mcp add --transport http mcparr ${shellWord(address)} \\\n  --header ${shellWord(`Authorization: Bearer ${secret}`)}`,
    docs: { label: "Claude Code's MCP documentation", url: "https://code.claude.com/docs/en/mcp" },
  },
  {
    id: "codex",
    label: "Codex",
    lead: "Set the token in the environment Codex runs in:",
    text: (_address, secret) => `export MCPARR_TOKEN=${shellWord(secret)}`,
    second: {
      lead: "Then add this to ~/.codex/config.toml:",
      label: "config file",
      text: (address) =>
        `[mcp_servers.mcparr]\nurl = ${tomlString(address)}\nbearer_token_env_var = "MCPARR_TOKEN"`,
    },
    note: "Codex reads the token from the environment variable the file names, so it is not kept in the file.",
    docs: { label: "Codex's MCP documentation", url: "https://learn.chatgpt.com/docs/extend/mcp?surface=cli" },
  },
  {
    id: "openwebui",
    label: "Open WebUI",
    lead: "As an administrator, open Settings, then Integrations. In the Tools section, next to Connectors, click +, choose MCP, and fill in:",
    text: (address, secret) =>
      `Type:  MCP (Streamable HTTP)\nURL:   ${address}\nAuth:  Bearer\nKey:   ${secret}`,
    note: "Give it a Connection ID, click Verify Connection, then Save. Open WebUI's server makes the call, so this address must be reachable from where Open WebUI runs (inside Docker, localhost is the container itself).",
    docs: { label: "Open WebUI's MCP documentation", url: "https://docs.openwebui.com/features/tools/mcp" },
  },
  {
    id: "other",
    label: "Another client",
    lead: "Any client that speaks Streamable HTTP needs these two:",
    text: (address, secret) => `Endpoint: ${address}\nHeader:   Authorization: Bearer ${secret}`,
    docs: null,
  },
  {
    id: "stdio",
    label: "Claude Desktop (this machine)",
    lead: "A local client starts MCParr itself, so no token is needed. Add this to claude_desktop_config.json, then restart it:",
    text: () =>
      JSON.stringify(
        { mcpServers: { mcparr: { command: "docker", args: ["exec", "-i", "mcparr", "mcparr", "--stdio"] } } },
        null,
        2,
      ),
    note: "This is the form for Docker. The README has the one for uvx.",
    docs: {
      label: "Connecting local servers to Claude Desktop",
      url: "https://modelcontextprotocol.io/quickstart/user",
    },
  },
  {
    id: "cloud",
    label: "ChatGPT or a Claude connector",
    lead: null,
    text: () => null,
    cannot:
      "ChatGPT and the connectors of Claude on the web or in Claude Desktop connect from the provider's servers, which cannot reach an address on your home network, so they do not work with MCParr on a home network with a token. Use one of the clients above.",
    docs: null,
  },
];
