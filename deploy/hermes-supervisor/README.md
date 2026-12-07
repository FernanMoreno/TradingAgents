# Hermes supervisor (offline implementation)

The adapter exports one sanitized TAI snapshot and exposes one argument-free
MCP tool. Hermes runs in an isolated one-shot container with no network, a
read-only snapshot, a private profile, no TAI database or checkout, and a
bounded usage report. Scheduling and local delivery have durable identities;
there is no network destination implementation.

The examples are inert. `config.yaml.example` disables the TAI MCP server,
`policy.yaml.example` disables its task and provider hard-cap confirmation, and
the systemd timer is not installed or enabled. Do not enable the task until the
separate operator pilot gate is complete. This work has not installed Hermes,
built or run its image, configured a provider credential, started a model, or
sent a message.

## Adapter image

Build from the TradingAgents repository root. Start with an audited Hermes
image pinned by its upstream digest; the small derived image verifies that its
Hermes Python environment has the MCP server SDK and copies only the standalone
read-only adapter. It does not copy the checkout, `.env`, execution database,
or broker code.

```bash
docker build \
  --build-arg HERMES_BASE_IMAGE='ghcr.io/REVIEWED/IMAGE@sha256:REVIEWED_DIGEST' \
  -f deploy/hermes-supervisor/Dockerfile \
  -t local/tai-hermes-supervisor:review .
```

Review the resulting image and publish or import it into the operator's
approved local registry. Use the final immutable image digest in the private
policy file. The sample Compose configuration refuses tags and runs with
`network_mode: none`; a future provider connection needs a separately reviewed
host-enforced egress policy and is outside this implementation.

## Local paths and commands

Create private directories for the supervisor database, snapshots, run files,
and a dedicated Hermes profile. Copy the two YAML examples, replace the
absolute paths and audited image digest, and set both files to mode `0600`.
Keep `task.enabled: false`, `provider_hard_cap_confirmed: false`, and the
Hermes MCP server disabled while validating the offline installation.

```bash
chmod 600 /path/to/policy.yaml /path/to/hermes-profile/config.yaml
tradingagents exec supervisor snapshot --db /path/to/state.db --mode paper \
  --output /path/to/snapshot.json
tradingagents exec supervisor budget --config /path/to/policy.yaml
```

`snapshot` reads SQLite in read-only mode. `budget` reports the separate UTC
day ledger. `run --config ... --task ...` claims only a due, enabled task,
refreshes its snapshot, checks the provider hard-cap flag and local budget,
then invokes the fixed Compose service. Its current container has no network;
do not use it to attempt a paid pilot.

The private policy schema rejects unknown keys and credentials. The Hermes MCP
config allows only `get_tai_status`, disables resources and prompts, and uses
`trust: untrusted`. The standalone server accepts only the fixed snapshot path
configured in the container and validates the exact snapshot schema.

## systemd template

The user service runs only `tradingagents exec supervisor run` from the
installed project environment. The timer is an example for 09:00 in
`Europe/Madrid`; keep its timezone and time aligned with the task policy. Its
single persistent wake after downtime is recorded as missed when outside the
configured grace period; the store does not replay a backlog. Review and edit
the placeholder user and paths before installing either file. Do not enable or
start the timer as part of offline validation.

## Usage and rollback

The wrapper reserves a task's maximum calls and cost before creating the
container. It parses Hermes' bounded usage file, including auxiliary usage,
then settles calls, tokens, cost, and duration separately from TAI. Missing or
contradictory usage leaves accounting unknown and blocks later runs. The
provider-side hard spend limit remains mandatory for a paid pilot; local
estimates are attribution and admission controls, not a billing cap.

To roll back, stop and disable the user timer if one was explicitly enabled,
remove the local supervisor policy/profile and derived image, and leave TAI's
execution configuration and database untouched. Do not remove broker orders,
protections, or the TAI execution store as part of supervisor rollback.

The ten synthetic evaluation cases and five-session operator pilot are a
separate qualification gate. Passing offline tests does not qualify Hermes for
routine use.

## Offline proposal evaluation

The reference cases contain only synthetic labels. Evaluate a separately
collected outcomes JSON without starting Hermes or contacting a model provider:

```bash
./.venv/bin/python -m tradingagents.supervisor.evaluation \
  --cases tests/fixtures/supervisor_cases/cases.json \
  --outcomes /path/to/private/outcomes.json
```

Each outcome records the case ID, proposed status/code/evidence reference,
alert count, measured human review seconds, and provider cost in micro-USD.
The report calculates exact-match accuracy, incident detection, duplicate
alerts, review time, and cost. Missing time or cost remains unknown; the
synthetic fixture itself is not evidence of model quality, operator time, or
provider charges. The five-session pilot still requires separately reviewed
real outcomes and actual measurements.
