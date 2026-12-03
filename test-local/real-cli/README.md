# Real-CLI gate (S5 stored-call buttons)

The e2e harness swaps the Claude Agent SDK for an offline mock. This directory is the
opposite: it runs the **real** `claude_agent_sdk` and its bundled CLI against a fixture
MCP server, to measure what the CLI does to a tool call's arguments between the model,
the hooks and the server. The S5 design (`operator_proposal` stored-call buttons) makes
these measurements a precondition of the build.

- `fixture_server.py` — a stdlib stdio MCP server with one tool, `probe`, that records every
  argument object it receives to the file named by `GATE_EVIDENCE`.
- `run_gate.py` — drives five sessions (normalisation; a denied call; an `updatedInput`
  rewrite; a nonce-only rewrite; Casa's real pinned-turn hook set with two PreToolUse
  matchers on one plugin-named tool, called twice) and judges each. Case `5_helper_pad`
  is one multi-turn session on Casa's own pad in a main's client: the server and handler
  `scratchpad.attach` builds, Casa's tree hook and the one caller table given to both. The
  main, a background helper it starts and that helper continued by its id each write and
  read the pad. It reports, as pass / fail / not-observable: the main's call reaches the
  main's pad (C1); the helper's reaches that helper's own (C2), also once continued (S3);
  the hook records one id per call and the handler finds each by the id in its request's
  metadata (C4); nobody's notes turn up in another pad or reply (C5); a `disallowedTools`
  MCP tool is absent for the helper (S5); the helper's model (S6). `5b_pad_no_table`
  repeats the main's call on a client attached with no table and no tree hook, as a
  session without helpers is.

## Running it

The credential is read from **one environment variable at run time**
(`CLAUDE_CODE_OAUTH_TOKEN`, as Casa's own service exports it). Supply it from outside this
tree — for example through `op run -- …` or an inline read from your secret manager — and
run from the repository root with the Linux venv:

```bash
venv_test/bin/python test-local/real-cli/run_gate.py
```

It prints PASS/FAIL per case and writes `evidence/gate-<timestamp>.json`. The `evidence/`
directory is ignored by git: the evidence file belongs with the private review record, not
in this repository. Nothing here names a vault, an item or a secret reference.

`GATE_MODEL` overrides the model (default: Haiku), `GATE_HELPER_MODEL` case 5's helper
model (default: the `sonnet` alias), `GATE_CASES` picks cases by name (comma-separated), and
`GATE_CLI` runs every case on that Claude CLI instead of the SDK's bundled one (the evidence
records the version that ran). The run costs a handful of short turns.
