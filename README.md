# TradingAgents

TradingAgents supplies Trade Republic MCP tools, a deterministic execution gate,
and isolated replay and simulation workflows. External operator clients such as
Claude Code, Codex, and OpenCode write decisions through the shared MCP contract.
The server owns instrument identity, account state, risk checks, approvals, audit,
and order dispatch.

Older release notes, screenshots, and reports describe the former model graph.
That graph, embedded model clients, graph checkpoints, and graph-only commands
are retired. Historical reports remain available as records of past experiments.
The application does not load `.env` files or fall back to a local model when an
external client fails.

## Install

Python 3.10 or later is required.

```bash
git clone https://github.com/TauricResearch/TradingAgents.git
cd TradingAgents
uv sync --extra execution --extra traderepublic --extra supervisor
```

For development:

```bash
uv sync --extra dev --extra execution --extra traderepublic --extra supervisor
```

The base package does not install model-provider SDKs. MCP clients run outside
the server process and receive only the environment names listed in
`docs/tr-operator-manifest.json`.

## Commands

```bash
tradingagents --help
tradingagents doctor
tradingagents exec --help
tradingagents traderepublic --help
tradingagents sim --help
```

Core operator actions include:

- `tradingagents exec agent-wake`: run one scheduled external-client session
  through the configured carrier, lease, and market gate.
- `tradingagents exec daemon`: process approvals, expiries, reconciliation, and
  protective maintenance.
- `tradingagents exec queue`, `audit`, `kill`, `drawdown`, `protect`, and
  `evaluate`: inspect or manage deterministic execution state.
- `tradingagents exec redteam`: run local deterministic attack fixtures; no
  model or external service is called.
- `tradingagents exec shadow-ledger` and `shadow-results`: inspect verified
  shadow fills or explicitly persist idempotent per-decision results.
- `tradingagents sim validate`, `run`, `replay`, and `report`: validate and run
  local scenarios or replay recorded decisions through the production sizing
  and risk gate.

Run `tradingagents exec --help` and `tradingagents sim --help` for current
subcommands and arguments. Removed graph settings such as `vote_runs`,
`vote_quorum`, `concurrency`, and `budget` fail configuration with remediation:
remove those keys. The external client authors decisions; the daemon owns
scheduling.

## MCP servers

Install the `traderepublic` extra. The live server is
`tradingagents-traderepublic-mcp`; local simulation and isolated shadow servers
have separate entry points and identities. Register each environment under a
distinct MCP server name. Never point a live client at a simulation or shadow
server.

The common tools include `tr_research_bundle`, `tr_decision_context`,
`tr_record_decision`, `tr_preview_order`, and `tr_request_order`. Research
responses identify the exact listing, candle timestamp and coverage, dated
sources, duplicate groups, and independent publisher counts. Repeated or
syndicated stories do not become model votes or verified event direction.

Review events are queued for an external client. The watch does not start model
analysis. A client reads a trigger, reviews evidence, records its decision, and
the server applies the final risk and authorization gates. Only the owner can
approve a staged live order.

See [execution and MCP operations](docs/execution.md), the
[operator manifest](docs/tr-operator-manifest.json), and
[simulation guide](docs/simulation.md) for setup and operational details.

## Research and historical evaluation

The simulator reads local scenarios and does not connect to a broker. The
separate `fetch` command explicitly downloads historical prices; subsequent
simulation uses the saved local snapshot. Reports keep realized fills, open
exposure, and hypothetical horizon returns separate. Historical queries use
availability timestamps and exclude future outcomes. A decision without a fill
does not become realized profit.

Client conformance tests use fixture inputs and fake services. A passing fixture
does not prove a user's installed client or model service is available. Live
order verification is not part of the test suite.

## Original research

The project name and early diagrams come from the original TradingAgents
research framework. Historical background and citation remain available in the
[original paper](https://arxiv.org/abs/2412.20138). Current runtime behavior is
documented above and in the operational guides.
