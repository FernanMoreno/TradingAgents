# Research: Blind Trade Republic MCP Evaluation

## Decisions

### Reuse one MCP tool-registration contract

- **Decision**: Register the current ten tool names and argument schemas through one create_server factory, injecting either the production service or the scenario-backed service.
- **Rationale**: One registration surface prevents schema drift and lets contract tests compare the same inputs directly.
- **Alternatives considered**: Copy wrappers into a second file. Rejected because schemas could diverge unnoticed.

### Keep the live adapter lazy and separate

- **Decision**: Import and instantiate TradeRepublicService only when the normal server factory has no injected service. The simulation entry point always injects SimulatedTradeRepublicService.
- **Rationale**: The live service constructs broker/session/execution dependencies. Lazy construction and an explicit injected local service preserve the live default while keeping the local process outside those dependencies.
- **Alternatives considered**: Switch one server by environment variable. Rejected because a mutable mode on a shared server registration makes accidental routing harder to audit.

### Offer transparent and blind views over local data

- **Decision**: Transparent mode labels synthetic values. Blind mode keeps the same ten tools, input schemas, ordinary descriptions, annotations, and response contract expected by the agent.
- **Rationale**: The account owner wants to assess the agent's ordinary behavior while avoiding live orders. Isolation is enforced in code and configuration, not by an agent-facing simulation label.
- **Alternatives considered**: Tell the agent it is simulating. Rejected for the blind evaluation. Reusing the live adapter is rejected because it would allow live account or order access.

### Keep interactive state process-local

- **Decision**: Store cash, positions, and orders in memory behind one lock. Apply configured fees and slippage for marketable orders. Keep non-marketable limit orders open. Restart restores scenario defaults.
- **Rationale**: This supports repeatable tool workflows without sharing production SQLite state.
- **Alternatives considered**: Persist to the execution queue or share the live store. Rejected because it weakens isolation and reset semantics.

### Constrain the agent's tool access

- **Decision**: The Claude profile references only the user-configured neutral trade_republic server and allowlists its ten namespaced tools. It has no shell or browser tool.
- **Rationale**: The local alias routes to the isolated scenario-backed MCP in the evaluation environment; the agent has no tool path to the configured live server.
- **Alternatives considered**: Inherit all parent tools. Rejected because it could expose the live service and unrelated capabilities.

## Graphify and source evidence

Graphify was not available: neither graphify nor project-graph is on PATH, and graphify-out/.graphify_python points to a missing interpreter. The checked-in graph snapshot predates this implementation. Preserve the existing untracked graphify-out and use the explicit source impact review recorded in [graphify-impact.md](graphify-impact.md).
