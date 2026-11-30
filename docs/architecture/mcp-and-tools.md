---
last_reviewed: 2026-11-13
---

# The MCP surface and the tool boundary

> Code is the source of truth. This file is a map; when it and the code disagree, the code wins.

## Scope

How tools reach an agent and what stands between a tool call and its execution: the
in-process casa-framework MCP server each session is built with, where authorization
actually happens, and the optional MCP servers the environment switches on. It does not
cover individual tools, nor the MCP protocol itself.

## Mental model

**Each session's casa-framework tools come from one in-process MCP server built from its
own grants.** `create_casa_tools` builds the server for one session from the tool table,
keeping only the tools that session's grants name, so the tools an agent sees are the tools
its session can call. No route outside the process reaches the tool table: the internal Unix
socket serves the administrative and broker routes, not tool calls.
A delegated client, and a background job's session, also has a second in-process server,
`casa-pad`, built for that client alone ([`scratchpad.md`](scratchpad.md)).

**The agent-level allowlist is a constraint on the agent, not a boundary at the tool.** The
declared tool list is enforced *upstream*, by the SDK's own permission machinery and by
hooks, before a call reaches a handler; the code-mandatory guard hooks and tool-local gates
are separate from the list and keep denying regardless of the session's permission mode.
Individual tools may still refuse individual operations. Those are tool-local gates, not a
universal authorization check.

**Hook policies are their own surface with their own document.** Per-agent hook policies,
how a hooks document is built at load and what a mistyped parameter does live in
[`architecture/hook-resolution.md`](hook-resolution.md) (INV-MCP-007).

**A specialist engagement's tool surface has a code-owned ceiling on top of its grant.**
A third-party specialist bundle may legitimately have granted itself a privileged
casa-framework tool before the install-time ceiling existed, and that grant is pinned on
its engagement record — so the central tool wrapper every casa tool passes through refuses
any casa tool outside the consumer-safe ceiling whenever the bound record is a
specialist.

**A guest run gets no casa-framework server at all.** A friend's summons of a specialist in
a group runs on options built apart (`tools._build_guest_options`): `mcp_servers` is empty, so
no Casa tool exists there, and the only tools offered are the specialist's plugin tools its
author marked for guests ([`guest-summons.md`](guest-summons.md), INV-GUEST-002).

## Contracts & invariants

**INV-MCP-002**: The internal endpoint is reachable only from inside the container, over a Unix socket with restricted permissions.

This bounds who *outside* the container can reach the socket (nothing). Inside it, the
socket file is mode `0600`, and its `/admin/*` family is further gated on the connecting
peer's credentials ([`architecture/http-surface.md`](http-surface.md)).

What it does not cover: a process already running as root inside the container, which the
socket's permissions do not constrain.

**INV-MCP-003**: An agent's casa-framework MCP surface exposes only the tools its grants name.

The server is built per session from the grants that session resolves; a session whose
grants name the whole server (`mcp__casa-framework`) is given the whole table.

What it does not cover: being offered is not being permitted to do everything — tool-local
gates and the specialist ceiling (INV-MCP-009) still apply on top.

**INV-MCP-015**: A specialist session build that grants a casa-framework tool in code — an engagement's or a job's launch grants, the inbox tools, `start_job`, `guest_access`, `stop_work`, a main's `send_message` — also mounts the casa-framework server, whatever server list the role declares.

`_build_specialist_options` adds the server to its own copy of the role's server list
whenever it grants one of those tools, so a role declaring `mcp_servers: []` still gets a
server that lists them; the role's configuration is not changed. Without it the grants
reached the session's allowed list with no server behind them, and a job run told the
operator it could not work because its progress and completion tools were missing.

`guest_access` is granted in code to every specialist build that is neither an engagement nor a
job (`tools._guest_grants`; [`guest-summons.md`](guest-summons.md)). The resident has it from
its shipped role files instead, for listing and revoking the groups specialists answer in.
`stop_work` is granted in code under the same condition (`tools._stop_work_grants`;
[`plugin-stop.md`](plugin-stop.md)), so the operator can ask a specialist in its own chat to
stop his work; the resident has it from its role files. `send_message` is granted in code to a
specialist's main alone (`tools._send_message_grants`; [`role-trees.md`](role-trees.md)), so
it posts in its own chat whatever turn is running.

What it does not cover: a casa-framework tool the role's own configuration lists while
declaring no casa-framework server. That pairing is the role's configuration to keep
consistent; the build adds the server only for what it grants itself.

**INV-MCP-009**: A specialist engagement's casa-tool dispatch is bounded by the consumer-safe ceiling, whatever its record grants.

Enforced in the one wrapper every casa tool passes through at registry definition — the
same choke point as the context-rebuild fence — so it covers every casa tool by
construction. The ceiling is the install-time allowlist unioned with the launch-mandatory
grants, `report_job_progress` and `ask_operator`, which a job engagement's session is granted
([`background-jobs.md`](background-jobs.md)); when the bound engagement record's kind is
specialist and the tool is outside it, the call is refused before the handler runs. This is
the layer that revokes a forbidden grant PINNED on a record before the install and load
ceilings existed — a session's server is built from the record's grants faithfully, so
without this a pre-ceiling self-granted spawn tool would still dispatch.

What it does not cover: unbound callers (residents and ephemeral delegations, the
configurator's runs among them — their surface is bounded by the loaded, clamped config), and non-casa tools (CC built-ins are the CLI layer's to
gate). The terminal-binding completion tool bypasses the wrapper but is itself inside the
ceiling.

**INV-MCP-016**: Every Claude CLI session Casa starts hard-denies the CLI's cross-session tools `ListAgents` and `PushNotification`, and every one that is not a role's main also hard-denies `SendMessage` and refuses inbound messages from other CLI sessions, whatever the agent's own tool configuration says; only the two builders of an agent's own chat, and only for a main, leave `SendMessage`, `Agent` and `Task` undenied and accept inbound messages.

The pinned CLI offers these tools by default and none of them prompts, so the fail-closed
tool gate never sees a call; `SendMessage` reaches every CLI session the same OS user runs
on the machine, which here is every agent. `CROSS_SESSION_TOOLS` in `claude_runtime.py` is
merged into the disallowed list of every options build but a main's, and each of those
passes `crossSessionInbound: "refuse"` through `--settings`. A source sweep pins the exact set of
options constructions and refuses one whose deny list or settings bypasses the shared
helpers; the main-session variants (`main_session_disallowed`, `main_session_settings`) are
accepted only at `Agent._build_options` and `tools._build_specialist_options`, on the branch
their `main` argument selects. A role's main — an agent's pooled Telegram chat with the
configured operator — exchanges messages with the mains its lists allow and starts helpers of
its own role, under the checks in [`role-trees.md`](role-trees.md). The builders add a
main's tools (`role_tree.MAIN_BUILTINS`: `Agent`, `SendMessage`, `TaskStop`) to what a main
is offered, and to no other session's offer — the same agent's voice, scheduled, webhook and
delegated sessions included. Outside a main, a built-in is offered when the role's own
`tools.allowed` names it (`claude_runtime.builtin_tools`): `TaskStop`, which stops a
background task of the session's own, is offered there only when the role grants it, and
`SendMessage` is denied whatever the role grants. Agent-to-agent work outside a main goes
through Casa's delegation.

What it does not cover: `Agent` and `Task` are denied in code on every specialist build that
is not a main (`tools._with_subagent_spawn_disallowed`) and on a plugin job's; a resident's
other sessions are not offered `Agent` unless its own configuration grants it, and its shipped
role files deny both.

**INV-MCP-014**: Every Claude CLI session Casa starts also hard-denies the pinned CLI's self-scheduling built-ins `ScheduleWakeup`, `CronCreate`, `CronDelete`, `CronList`, `Monitor` and `RemoteTrigger`, whatever the agent's own tool configuration says.

`ScheduleWakeup` and `CronCreate` queue prompts in the CLI's own scheduler, outside
Casa's, without asking for permission. A wake-up is not inert: the pinned CLI runs an
unprompted turn at the due time while its process lives, and a warm client or an
engagement can mistake that turn for the next turn's reply. `SELF_SCHEDULING_TOOLS` in `claude_runtime.py` is merged by the same helper
as `CROSS_SESSION_TOOLS`, a main's builds included, so the sweep above covers it too. `Monitor` (gated by a CLI flag)
and `RemoteTrigger` (claude.ai remote sessions only) may be absent from a given session's
surface, and are denied regardless. The names are
those of the pinned CLI, and a CLI upgrade must re-check them: the CLI accepts a disallowed
name it does not offer, so a misspelt name fails silently. An agent schedules through
Casa's `set_reminder`.

The same helper also denies `ShareOnboardingGuide`, `OUTBOUND_SHARE_TOOLS` in
`claude_runtime.py`. The pinned CLI offers it by default; it uploads an onboarding guide
file from the working directory to a claude.ai share link under the session's login,
without a permission prompt.

Every Claude CLI session Casa starts also names the built-in tools it is offered, and never takes the CLI's default set: none for a session that calls no built-in, and for an agent the file tools, `Skill` when it loads skills, `ToolSearch`, and the built-ins its own tool configuration grants.

Left to its default, the pinned CLI offers a session every built-in it ships. Most are
developer tools no agent here can use, each tool's definition is sent with every request,
and a CLI upgrade adds to the set without a line changing in Casa, which is how the tools
of the two invariants above arrived. So every options build passes `tools`:
`builtin_tools` in `claude_runtime.py` for an agent, an empty list for a one-shot. The
file tools (`Read`, `Write`, `Edit`, `Glob`, `Grep`) are always named, because the CLI
runs the read-only ones without asking and `acceptEdits` does the same for the writing
ones inside the working directory; a role that should not have one denies it. A grant
names its built-in before any `(pattern)`, so `Bash(git status *)` names `Bash`. A built-in
that is neither a file tool nor granted is not offered. For one that asks permission, such
as `WebSearch`, nothing is lost: without the grant the fail-closed callback refused the
call. One the CLI runs without asking is no longer reachable, which is the intent for the
developer tools. The deny lists still apply on top, and the same source sweep refuses an
options construction whose `tools` is neither an empty list nor `builtin_tools(...)`.

The same reasoning covers the skills the CLI ships with. They are made for software work at
a terminal, and a session that loads skills lists them beside the installed plugins' skills
at every start. The settings every session is started with (`cli_session_settings`) carry
`disableBundledSkills`, which no caller can override, so a session lists plugin skills only.

## Failure behavior

**An unknown tool name.** Resolution fails and the call is refused; nothing is invoked.

**A tool raises.** The failure is returned as the tool's result rather than propagating
out of the session, so a failing tool is a result, not a broken connection.

## Extension points

**A new tool** is added to the tool table, which is what every session's server is built
from. Adding it there makes it dispatchable; making it *reachable* by a given agent is a separate question
of that agent's declared tools.

**A new constraint on tool use** should be placed deliberately. A check in the tool runs for
every caller; a check in the agent's declared list constrains only that agent. If the intent
is "nothing may do this", the tool is the place.

## Source & test map

<!-- BEGIN SOURCEMAP -->
<!-- generated by scripts/verify_docs.py --write-nav; do not hand-edit -->

**Source**
- `casa/rootfs/opt/casa/tools.py::init_tools`
- `casa/rootfs/opt/casa/tools.py::create_casa_tools`
- `casa/rootfs/opt/casa/tools.py::select_casa_tools`

**Tests**
- `tests/test_role_scoped_mcp.py`
- `tests/test_specialist_tool_ceiling.py`
- `tests/test_cross_session_tools.py`
- `tests/test_specialist_casa_server_attach.py`

**Related**
- [`architecture/plugins.md`](../architecture/plugins.md)
- [`architecture/hook-resolution.md`](../architecture/hook-resolution.md)
- [`architecture/http-surface.md`](../architecture/http-surface.md)
- [`architecture/role-trees.md`](../architecture/role-trees.md)
<!-- END SOURCEMAP -->
