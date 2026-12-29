# housekeeping

Org-wide maintenance workflows for `projectbluefin`.

## Status Board Sync

`.github/workflows/planning-board-sync.yml` runs once daily (`23 11 * * *`) and executes
`scripts/sync_status_board.py` to keep
[Project #2](https://github.com/orgs/projectbluefin/projects/2) up to date as a live
status board over native issues and PRs:

- **Status:** `Waiting on PR`, `In Progress`, `PR Review`, `Needs Decision`, `Needs Human`, `Actionable`
- **Track:** `Dakota`, `Utah`, `Server`, `Common & Tooling`, `QA`, `Hive & Docs`, `Other`
- **Priority:** `P0` (`priority/critical-urgent`), `Normal`
- **Kind:** `Issue`, `PR`

Excludes archived repos and `stage/005-excluded`, and skips draft/Renovate/Dependabot PRs.
Closed and merged items are left to the board's built-in `Done` and auto-archive workflows.
