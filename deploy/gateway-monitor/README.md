# AI gateway monitor and notification panel

Work-in-progress snapshot saved on 2026-11-16. The notification panel is **not deployed**.

This directory includes the existing gateway error collector and Feishu delivery integration, plus an in-progress notification control panel. Error types are opt-in: unselected and newly discovered errors are recorded without sending messages. Rules support a global message interval, a default repeat interval, and per-type repeat intervals. Enabling a rule does not replay incidents captured while it was disabled.

The panel revalidates the existing gateway administrator session and resource-management access for API requests. It listens on loopback and requires a protected reverse-proxy route for production use.

## Current validation

- 51 Python tests passed, including collector regressions, opt-in delivery, intervals, settings persistence, authentication, and CSRF checks.
- JavaScript syntax and Python compilation checks passed.
- Migration was rehearsed against an isolated copy of historical records; all rules remained disabled.
- Browser interaction and visual checks are unfinished. Production rollout is unfinished.

Run tests from this directory:

```sh
python3 -m unittest test_monitor test_panel
```

`deployment.json` describes the earlier deployed collector, not deployment of this panel. `install.sh` is the earlier collector installer and has not yet been updated to install the new policy module, panel assets, or reverse-proxy configuration. Do not use it to deploy this work-in-progress snapshot.

Runtime credentials belong in `/etc/holmes-gateway-monitor/monitor.env`; `monitor.env.example` contains placeholders.
