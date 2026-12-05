# scripts/

`neurodaily launchd install` writes two jobs under `~/Library/LaunchAgents`.
One starts the daily search and the other checks for due email every minute.
Both use the interpreter and configuration selected at installation.

To set up the daily 08:00 schedule on your machine:

```bash
cd ~/neurodaily
.venv/bin/python -m neurodaily launchd install
.venv/bin/python -m neurodaily launchd show
.venv/bin/python -m neurodaily launchd show --queue
.venv/bin/python -m neurodaily launchd uninstall
```
