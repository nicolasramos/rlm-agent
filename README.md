# rlm-agent

**RLM (Recursive Language Model) for any editor** — a persistent Python kernel, a context lake, and background subagents that keep large data **out of the LLM prompt**.

One repo, one installer, per-editor adapters. RLM is the paradigm from [arXiv:2512.24601](https://arxiv.org/abs/2512.24601): the model doesn't read the data — it writes Python. A persistent kernel executes the code, variables survive between calls, and large data lives in a context lake the model queries with tools.

## Supported editors

| Editor | Adapter | Mechanism |
|---|---|---|
| **OpenCode** | `adapters/opencode/rlm.ts` | Official plugin API (`@opencode-ai/plugin`) |
| **PI (pi-mono)** | `adapters/pi/rlm.ts` | Extension API (`pi.registerTool`) |
| **Hermes Agent** | `adapters/hermes/__init__.py` | Native Python plugin (`register(ctx)`) |
| **Claude Code** | `adapters/mcp/server.py` | MCP stdio server + SessionStart/PreCompact/PostToolUse hooks |
| **Codex** | `adapters/mcp/server.py` | MCP stdio server (`[mcp_servers.rlm]`) |
| **Copilot** (VS Code + Copilot CLI) | `adapters/mcp/server.py` | MCP stdio server (`mcpServers.rlm`) |

All of them share the same `kernel/kernel.py`, the same context lake and the same state directory, so work started in one editor can be finished in another. Any other client that only has a shell gets RLM through the **`rlm` CLI** (see below).

## Install

```bash
npm i -g rlm-agent
rlm-agent-install
```

The installer is **interactive**: it detects which editors are present, lets you pick which one(s) to install to, and lets you override the install location for each.

Non-interactive (for scripts/CI):

```bash
rlm-agent-install --editor opencode                  # default location
rlm-agent-install --editor hermes --dir ~/.hermes
rlm-agent-install --editor claude                    # MCP server + hooks + CLAUDE.md rule
rlm-agent-install --editor codex                     # MCP server + config.toml entry + AGENTS.md rule
rlm-agent-install --editor copilot --project ~/code/my-repo   # MCP registration + repo instructions
```

`--editor` accepts several editors in one run only interactively; for scripts run it once per editor. Re-running is safe: every config edit is idempotent and everything it writes is wrapped in a marked block.

### What gets installed

- **OpenCode** → `~/.config/opencode/plugins/rlm.ts` + `rlm-kernel/kernel.py` (the plugin injects the RLM usage rule into the system prompt)
- **PI** → `~/.pi/agent/extensions/rlm.ts` + `rlm-kernel/kernel.py` + `AGENTS.md` (the usage rule, loaded as global context)
- **Hermes** → `~/.hermes/plugins/rlm/` (plugin + kernel + manifest), auto-enabled in `config.yaml`, plus the **`rlm-usage` skill** → `~/.hermes/skills/agent-workflow/rlm-usage/` (the decision rule that tells the agent *when* to use RLM — without it the plugin only describes the tools)
- **Claude Code** → `~/.claude/rlm/` (MCP server + kernel + hook shim), `mcpServers.rlm` registered with `claude mcp add --scope user`, the usage rule appended to `~/.claude/CLAUDE.md`, and `SessionStart` + `PreCompact` hooks merged into `~/.claude/settings.json`
- **Codex** → `~/.codex/rlm/` (MCP server + kernel), `[mcp_servers.rlm]` added to `~/.codex/config.toml` (via `codex mcp add` when the CLI is present), the usage rule in `~/.codex/AGENTS.md`
- **Copilot** → `~/.copilot/rlm/` (MCP server + kernel), `mcpServers.rlm` in `~/.copilot/mcp-config.json` (portable format, read by Copilot CLI and the Agent Host), the usage rule in `<project>/.github/copilot-instructions.md`

Restart the editor (or `/reset` in Hermes) to activate.

The installer only reports activation when it could register the server, and for Claude Code and Codex that registration is done by the editor's own CLI (`claude mcp add --scope user`, `codex mcp add`) — copying files into `~/.claude/` or `~/.codex/` activates nothing on its own. When the CLI is missing or refuses, the run ends with `✗ <editor> is NOT active` and the exact command to execute, instead of a restart hint that would do nothing. When the CLI accepts but does not list the server afterwards, you get a `⚠` telling you to confirm with `<editor> mcp list`.

## Update

```bash
rlm-agent-update
```

Checks the npm registry for a newer version, reinstalls the package, and re-copies the adapter files to every detected editor (default install locations). If you used a custom `--dir` at install time, re-run `rlm-agent-install` manually after updating.

## Tools

| Tool | What it does | RLM aspect |
|---|---|---|
| `ipython` | Execute Python in a **persistent kernel**. Variables, imports, functions and results survive across calls. `%%bash` for shell, `%cd` for persistent cwd, top-level `await`, timeouts. | Programmatic execution |
| `rlm` | Spawn a **background subagent** and get an admission handle immediately. Results arrive later via `rlm_result`. Editor-native adapters only. | Recursive subagents |
| `rlm_list` / `rlm_result` | Manage children: list, read results. Editor-native adapters only. | Recursive subagents |
| `rlm_snapshot` / `rlm_restore` | Persist / reload the kernel namespace to disk. Survives compaction and restarts. | Durable state |
| `rlm_store` | Store large data in the **context lake** (per-project, persistent). Stored data is NOT in the prompt. | Context folding |
| `rlm_get` / `rlm_search` / `rlm_find` | Retrieve from the lake: by key, by regex, by text — snippets only, on demand. | Context folding |
| `rlm_stats` / `rlm_forget` | Lake statistics and cleanup. | Context folding |
| `rlm_inspect` | Report kernel variables, snapshot path and lake size without executing code. | Durable state |

Plus hooks: automatic kernel snapshot + variable summary injected into the **compaction prompt** (Hermes via `register_context_engine`; OpenCode via the compaction hook; Claude Code via the `PreCompact` hook shim), RLM usage instructions in the **system prompt** (or `CLAUDE.md` / `AGENTS.md` / `copilot-instructions.md`), and kernel cleanup on session end. Claude Code also gets the **watch guard** on `PostToolUse`: a tool output above `RLM_GUARD_THRESHOLD_CHARS` (default 200,000) is stored in the lake and comes back to the model as a digest under 4,000 characters carrying its key.

### Subagents in MCP clients

Claude Code, Codex and Copilot reach RLM through one MCP server, and an MCP server **cannot spawn editor-native subagents**. Those three therefore get the kernel, the lake and snapshot/restore, but not `rlm` / `rlm_list` / `rlm_result`. For recursive work, use the editor's own subagent feature and hand it lake keys ("the data is in key `logs/2026-11-27`, read it with `rlm_get`").

## Any other agent: the `rlm` CLI

`npm i -g rlm-agent` also puts `rlm` on the PATH. It drives the **same kernel and the same lake** from a shell, so an editor without MCP, a cron job or an agent that only runs commands gets RLM too:

```bash
rlm exec -c "import pandas as pd; df = pd.read_csv('big.csv'); len(df)"
echo "print(41 + 1)" | rlm exec
rlm sh "grep -c ERROR app.log"          # the same as a %%bash cell
rlm store logs/build --file build.log --tags build,ci
rlm search "ERROR|FATAL"
rlm get logs/build | head -50
rlm inspect
rlm mcp                                  # run the MCP server from the same entry point
```

The persistent namespace needs a process that outlives one command, so `exec` talks to a small broker daemon per project over a Unix socket in `~/.rlm/run/`. It starts on first use, exits after `RLM_IDLE_TIMEOUT` seconds (default 3600) without traffic, and `rlm stop` closes it immediately. Lake commands (`store`, `get`, `search`, `find`, `stats`, `forget`) never need the daemon.

Exit codes: `0` ok, `1` the cell raised (the error text is printed), `2` usage or transport error.

The installer also copies `rlm.py` next to the MCP server of every MCP-based editor, so `python3 ~/.claude/rlm/rlm.py exec -c "..."` works even without a global install.

## State and the context lake

```
~/.rlm/
├── lake/<project-hash>.jsonl       # one lake per project, shared by every editor
└── state/<project-hash>/
    ├── summary.json                # kernel variable summary (read by the Claude Code hooks)
    └── kernel-state.pkl            # kernel snapshot (rlm_snapshot, autosnapshotted every 60 s)
```

Override the root with `RLM_HOME`; point one lake elsewhere with `RLM_LAKE_FILE`; pin the interpreter with `RLM_KERNEL_PYTHON`; disable autosnapshot with `RLM_AUTOSNAPSHOT_SECONDS=0`.

**Permissions.** The lake and the kernel snapshot hold your namespace in clear text — every token or credential that reached a cell ends up on disk there. Inside the state root (`~/.rlm/`, or `~/.hermes/rlm-state/` for Hermes) everything RLM creates is tightened explicitly instead of inheriting the ambient umask: directories `0700`, files `0600`, broker socket `0600`. The first run in a process also tightens state an older version left loose.

Outside the state root the rule is the opposite, and it is deliberate: **RLM never changes the mode of a path it did not create.** `RLM_LAKE_FILE` can point at a directory RLM does not own (a shared lake, a volume mount) and `lake/` can hold a symlink into someone else's tree, so chmodding there would re-permission files belonging to other users. There RLM only *creates and writes content*: a lake file it creates is born `0600`, and a path that already existed keeps the mode and the nature it had. `rlm forget` rewrites an existing lake **in place** instead of renaming a temp file over it, so a symlink stays a symlink and a `0644` lake stays `0644`. The same guard applies inside the root: a hardlink that shares an inode with a name outside it is never chmodded either. If you point `RLM_LAKE_FILE` at a shared directory, making it private is your side of the deal.

## Architecture

```
rlm-agent/
├── kernel/kernel.py        # shared persistent Python kernel (JSON-lines over stdio)
├── kernel/rlm_client.py    # shared kernel client + context lake (used by the MCP adapter)
├── adapters/
│   ├── opencode/rlm.ts     # OpenCode plugin
│   ├── pi/rlm.ts           # PI extension
│   ├── hermes/             # Hermes plugin (__init__.py + plugin.yaml)
│   └── mcp/                # MCP stdio server for Claude Code / Codex / Copilot
│       ├── server.py       # JSON-RPC over stdio, stdlib only
│       ├── claude_hook.py  # SessionStart + PreCompact hook shim
│       └── instructions.md # the usage rule installed as global instructions
├── install.js              # interactive installer
└── package.json
```

```
Editor (OpenCode / PI / Hermes)          Editor (Claude Code / Codex / Copilot)
  └─ adapter (rlm.ts / __init__.py)        └─ MCP client ──stdio JSON-RPC──► adapters/mcp/server.py
       ├─ ipython ──► kernel.py subprocess       ├─ ipython ──► kernel.py subprocess
       ├─ rlm ─────► background subagent          ├─ rlm_store/get/search/find/stats/forget ──► lake
       ├─ rlm_store/... ──► context lake          ├─ rlm_snapshot/restore ──► ~/.rlm/state
       └─ compaction hook → snapshot + summary    └─ hooks read ~/.rlm/state summary.json
```

## Limitations

- **No programmatic subagents in Claude Code, Codex or Copilot.** `rlm`, `rlm_list` and
  `rlm_result` are editor-native tools, and only the OpenCode, PI and Hermes adapters expose them.
  An MCP server cannot spawn an agent inside the editor that hosts it, so those three get the
  kernel, the lake and snapshot/restore — nothing more. For recursive work there, use the editor's
  own subagent/task feature and hand it lake keys ("the data is in key `logs/build`, read it with
  `rlm_get`").
- **The output guard is not implemented for Codex.** Claude Code folds an oversized tool result
  through its `PostToolUse` hook: the full text goes to the lake and the model receives a short
  digest with the key. Codex has a hooks feature as well, but it is **not verified** that a Codex
  hook can replace a tool's output before the model sees it, so nothing is promised here: on Codex
  a large tool result reaches the prompt in full. Store it yourself with `rlm_store` and read it
  back with `rlm_get`. OpenCode, PI and Hermes keep their own guard.
- **One kernel per project, shared by every editor.** The namespace lives in a broker daemon under
  `~/.rlm/run/` that outlives any single client — that is what lets a session keep its variables
  when the editor recycles the MCP server. The flip side is that two editors open on the same
  project share one namespace, variable names included. `rlm stop` closes the broker.

## Why RLM?

LLM agents degrade as context grows: cost rises linearly, performance drops ("context rot"), and every turn re-sends the same data. RLM treats context as **variables** instead of stuffing everything into the prompt:

```
Traditional:  Context (huge) → prompt → LLM → 💀 context rot, cost explosion
RLM:          Context → kernel / lake (external) → LLM calls tools to get only what it needs → ✅
```

Measured (2026-09-06): finding `NEEDLE-7A3F` in a 5,000-line log (~130K tokens) — small local models **cannot** process it in the prompt (prompt too long), but with RLM they succeed with **72–75 tokens in under 5 seconds**. Frontier models can, but pay 125K tokens/request; RLM does the same task in 387–1,374 tokens (a 90–1,700× reduction).

## Development

```bash
python3 tests/test_kernel.py        # shared kernel
python3 tests/test_mcp_server.py    # MCP server + Claude Code hook shim (real stdio round-trips)
python3 adapters/mcp/server.py      # the server itself; speaks JSON-RPC on stdin/stdout
```

## License

MIT
