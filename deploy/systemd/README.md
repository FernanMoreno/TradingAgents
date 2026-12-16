# Scheduled operator service

`tradingagents-exec-daemon.service` keeps approvals, expiry, protection,
reconciliation, and the approved-order queue running. It never starts an internal
analysis model.

`tradingagents-agent-wake@.timer` wakes one owner-armed mandate through Claude
Code, Codex, or OpenCode. It skips missed wakes. Each client runs with only the
configured MCP tools; staged orders still need owner approval.

The former `exec run` and `exec reflect` timers are retired. Use MCP research,
`exec evaluate`, `sim replay`, and `sim report` for their supported replacements.

## Install

`@REPO@` is the repository path containing `.venv`.

```bash
REPO="$(pwd)"
mkdir -p ~/.config/systemd/user ~/.config/tradingagents
chmod 700 ~/.config/tradingagents
cat > ~/.config/tradingagents/operator-wake.env <<'EOF'
CLIENT=codex
MODEL=REPLACE_WITH_CONFIGURED_MODEL
EOF
chmod 600 ~/.config/tradingagents/operator-wake.env
for unit in deploy/systemd/*.service deploy/systemd/*.timer; do
  sed "s|@REPO@|$REPO|g" "$unit" > ~/.config/systemd/user/"$(basename "$unit")"
done
systemctl --user daemon-reload
systemctl --user enable --now tradingagents-exec-daemon.service
```

Enable a timer only after creating and owner-arming its live mandate:

```bash
systemctl --user enable --now tradingagents-agent-wake@MANDATE_ID.timer
```

The wake checks account scope, mandate expiry, schedule pause, market clock,
lease, and live authorization before it starts a client. Keep the environment
file limited to `CLIENT` and `MODEL`; carrier subprocesses receive a sanitized
environment.

## Check and stop

```bash
systemctl --user list-timers
journalctl --user -u tradingagents-exec-daemon -f
tradingagents exec schedule status MANDATE_ID
```

```bash
tradingagents exec kill on --reason "pause"
systemctl --user disable --now tradingagents-agent-wake@MANDATE_ID.timer
systemctl --user disable --now tradingagents-exec-daemon.service
```

In WSL, enable systemd in `/etc/wsl.conf`. Units run only while the WSL VM is up.
