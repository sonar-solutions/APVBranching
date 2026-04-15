# Tidelift Branch Manager

A Python utility that automates branch settings management across all projects in a Tidelift organization, designed to support a monthly APV (Application Package Vulnerability) scan cycle.

## How It Works

The tool runs in two modes, each triggered manually or by a scheduler you configure:

1. **Last Friday of the month** — run `--set-master` to snapshot each project's current `default_branch`, then switch all projects to `origin/master` (or a branch of your choosing, e.g. `--set-master develop`) so APV scans run against a consistent baseline
2. **The following Monday** — run `--check-and-restore` to verify APV reports have been generated for all catalogs since the Friday run, then restore each project to its individually saved prior branch

## Requirements

- Python 3.6+
- `requests` library

```bash
pip install requests
```

## Configuration

Two environment variables are required:

| Variable | Description |
|---|---|
| `TIDELIFT_API_KEY` | Your Tidelift organization API key (`v2/organization/...`) |
| `TIDELIFT_ORG` | Your Tidelift organization name |

Set them in your environment or a `.env` file:

```bash
export TIDELIFT_API_KEY="v2/organization/..."
export TIDELIFT_ORG="your-org-name"
```

## Usage

```bash
# Save prior settings and switch all projects to origin/master (run last Friday of month)
python3 branch_manager.py --set-master

# Switch all projects to a specific branch instead of origin/master
python3 branch_manager.py --set-master develop
python3 branch_manager.py --set-master origin/release

# Check APV reports and restore each project to its prior settings (run Monday)
python3 branch_manager.py --check-and-restore

# Skip the APV report check and restore immediately (for testing or emergencies)
python3 branch_manager.py --check-and-restore --force-restore

# Preview changes without making any API updates
python3 branch_manager.py --set-master --dry-run
python3 branch_manager.py --check-and-restore --dry-run

# Control concurrency (default: 10 workers)
python3 branch_manager.py --set-master --workers 20

# Use a custom state file path (useful in CI or containers)
python3 branch_manager.py --set-master --state-file /tmp/tidelift_state.json
python3 branch_manager.py --check-and-restore --state-file /tmp/tidelift_state.json
```

### Exit Codes

- `0` — success (or APV reports not yet complete — re-run later)
- `1` — one or more API updates failed

## APV Report Check

`--check-and-restore` verifies that an `all_projects_violations` APV report has been generated for each catalog in your org **after** `--set-master` ran. If any catalog's report is missing or predates the Friday run, the script exits without restoring and tells you to re-run once the reports complete.

Use `--force-restore` to bypass this check if needed (e.g. in testing, or if reports are delayed and you need to restore urgently).

## Performance & Reliability

At large scale (e.g. 10k projects), the script uses concurrent workers and automatic retries to stay reliable:

- **Concurrency** — API updates run in parallel using a thread pool. Default is 10 workers; increase with `--workers` if your API rate limits allow it.
- **Retries with backoff** — each request automatically retries up to 5 times on rate limit (429) or server errors (5xx), respecting `Retry-After` headers.

| Projects | Workers | Estimated runtime |
|---|---|---|
| 10,000 | 10 | ~17 minutes |
| 10,000 | 20 | ~9 minutes |

Tune `--workers` based on your API rate limits. Higher concurrency reduces runtime but increases API load.

## Scheduling

Each flag is designed to be invoked by whatever scheduler you use (cron, GitHub Actions, Airflow, etc.):

| When | Command |
|---|---|
| Last Friday of the month | `python3 branch_manager.py --set-master` |
| The following Monday | `python3 branch_manager.py --check-and-restore` |

The script has no built-in scheduler — trigger it externally on your preferred cadence.

## State File

When `--set-master` runs, it saves each project's current `default_branch` to a JSON state file (`tidelift_state.json` by default) before making any changes. `--check-and-restore` reads this file to know what to restore and uses its timestamp to determine whether APV reports are fresh enough.

- If `--set-master` is run again and the state file already exists, it exits immediately without making any changes — this protects your original branch data from being overwritten
- If `--check-and-restore` is run without a state file present, it will exit with an error
- The state file is automatically deleted after a successful `--check-and-restore`, so the next Friday's run starts clean
- Before overwriting the state file, the previous version is backed up to `tidelift_state.json.bak` as an extra safety net
- State is written atomically (via a temp file + rename) so a crash mid-write cannot produce a corrupted state file
- Use `--state-file PATH` to control the location (recommended for CI/CD environments where the working directory may not persist between runs)
