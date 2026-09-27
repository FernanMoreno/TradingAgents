# Unattended execution with systemd (user units)

Two units:

- `tradingagents-exec-daemon.service` — always on: Telegram approvals, expiry of
  pending orders, sending approved orders after a final risk check.
- `tradingagents-exec-run.timer` → `tradingagents-exec-run.service` — Monday to
  Friday at 10:15 New York time, analyzes every ticker in `execution.yaml` and
  sends or queues orders. It does nothing on a closed market.
- `tradingagents-exec-reflect.timer` → `tradingagents-exec-reflect.service` — Monday
  to Friday at 16:30 New York time, settles past decisions (LLM reflections) for
  the universe, so the morning run does not spend time on them. With this timer
  enabled, set `TRADINGAGENTS_RESOLVE_PENDING_ON_RUN=false` in `.env`.

## Install

`@REPO@` is the path of this repository (the one holding `.venv` and `.env`).

```bash
REPO="$(pwd)"   # run from the repository root
mkdir -p ~/.config/systemd/user
for unit in deploy/systemd/*.service deploy/systemd/*.timer; do
  sed "s|@REPO@|$REPO|g" "$unit" > ~/.config/systemd/user/"$(basename "$unit")"
done
systemctl --user daemon-reload
systemctl --user enable --now tradingagents-exec-daemon.service tradingagents-exec-run.timer \
  tradingagents-exec-reflect.timer
loginctl enable-linger "$USER"   # keep user units running without an open session
```

Check them:

```bash
systemctl --user list-timers tradingagents-exec-run.timer
journalctl --user -u tradingagents-exec-run -u tradingagents-exec-daemon -f
```

## WSL

systemd must be enabled in WSL. Put this in `/etc/wsl.conf` and restart WSL
(`wsl --shutdown` from Windows):

```ini
[boot]
systemd=true
```

The units only run while the WSL VM is up. Windows stops it when no terminal is
open; keep a WSL session open during market hours, or start WSL at Windows
logon with Task Scheduler.

## Stop

```bash
tradingagents exec kill on --reason "pause"          # blocks all new orders immediately
systemctl --user disable --now tradingagents-exec-run.timer tradingagents-exec-daemon.service
```
