#!/usr/bin/env python3
"""
Tidelift branch settings manager.

Modes:
  --set-master [BRANCH]  Save prior settings, then set all projects to BRANCH (default: origin/master)
  --check-and-restore    Check if APV scans ran since Friday, then restore each project to its prior settings (run Monday)

Options:
  --workers N          Number of concurrent API requests (default: 10)
  --state-file PATH    Path to save/load prior branch settings (default: tidelift_state.json)
  --dry-run            Preview changes without making any API updates

Environment variables:
  TIDELIFT_API_KEY   Your Tidelift API key (required)
  TIDELIFT_ORG       Your Tidelift organization name (required)
"""

import argparse
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

BASE_URL = "https://api.tidelift.com/external-api/v1"
DEFAULT_BRANCH = "origin/master"
DEFAULT_WORKERS = 10
DEFAULT_STATE_FILE = "tidelift_state.json"


def make_session():
    """Create a requests session with retry/backoff logic."""
    session = requests.Session()
    retry = Retry(
        total=5,
        backoff_factor=1,
        status_forcelist=[429, 500, 502, 503, 504],
        respect_retry_after_header=True,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def get_headers():
    api_key = os.environ.get("TIDELIFT_API_KEY")
    if not api_key:
        print("ERROR: TIDELIFT_API_KEY environment variable is not set.", file=sys.stderr)
        sys.exit(1)
    return {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


def get_org():
    org = os.environ.get("TIDELIFT_ORG")
    if not org:
        print("ERROR: TIDELIFT_ORG environment variable is not set.", file=sys.stderr)
        sys.exit(1)
    return org


def get_all_projects(org):
    """Fetch all projects for the organization."""
    session = make_session()
    headers = get_headers()
    url = f"{BASE_URL}/{org}/projects"
    resp = session.get(url, headers=headers, timeout=30)
    resp.raise_for_status()
    return resp.json().get("projects", [])


def set_project_branch(session, org, project, default_branch, branching_behavior):
    """Update a project's default branch and branching behavior, preserving all other required fields.

    The API rejects default_branch when branching_behavior is latest_aligned_branch,
    so that field is omitted in that case.
    """
    headers = get_headers()
    url = f"{BASE_URL}/{org}/projects/{project['name']}"
    payload = {
        "name": project["name"],
        "catalog": project.get("catalog"),
        "groups": project.get("groups"),
        "branching_behavior": branching_behavior,
        "external_identifier": project.get("external_identifier"),
    }
    if branching_behavior != "latest_aligned_branch":
        payload["default_branch"] = default_branch
    resp = session.post(url, headers=headers, json=payload, timeout=30)
    resp.raise_for_status()
    return resp.json()


def save_state(projects, state_file):
    """Save each project's current branch settings to a state file.

    If a state file already exists, backs it up to <state_file>.bak before overwriting.
    Uses an atomic write (temp file + rename) to avoid partial writes on failure.
    """
    state = {
        "saved_at": datetime.now(timezone.utc).date().isoformat(),
        "projects": {
            p["name"]: {
                "default_branch": p.get("default_branch"),
                "branching_behavior": p.get("branching_behavior"),
            }
            for p in projects
        },
    }

    # Back up the existing state file before overwriting.
    if os.path.exists(state_file):
        backup_file = state_file + ".bak"
        import shutil
        shutil.copy2(state_file, backup_file)
        print(f"Backed up existing state file to '{backup_file}'.")

    # Atomic write: write to a temp file then rename so a crash mid-write
    # leaves the old file (or backup) intact.
    tmp_file = state_file + ".tmp"
    with open(tmp_file, "w") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp_file, state_file)

    print(f"Saved prior settings for {len(projects)} project(s) to {state_file}.")


def load_state(state_file):
    """Load prior branch settings from the state file."""
    if not os.path.exists(state_file):
        print(
            f"ERROR: State file '{state_file}' not found. "
            "Run --set-master first to save prior settings.",
            file=sys.stderr,
        )
        sys.exit(1)
    with open(state_file) as f:
        state = json.load(f)
    print(f"Loaded prior settings from {state_file} (saved {state.get('saved_at', 'unknown')}).")
    return state



def set_master_mode(workers, state_file, target_branch, dry_run=False):
    """Switch all projects to target_branch (run on last Friday of month)."""
    org = get_org()

    # Idempotency: if the state file exists, a previous run already saved prior settings.
    # Don't overwrite it — that would lose the original branch data.
    if os.path.exists(state_file):
        print(
            f"State file '{state_file}' already exists. "
            "Skipping — prior settings are already saved. "
            "Run --check-and-restore on Monday to restore branches and remove the state file."
        )
        return

    print(f"Fetching all projects for org '{org}'...")
    projects = get_all_projects(org)
    print(f"Found {len(projects)} project(s).")

    if dry_run:
        print("\n[DRY RUN] Would save prior settings and apply the following changes:")
        for project in projects:
            name = project["name"]
            current_branch = project.get("default_branch", "none")
            current_behavior = project.get("branching_behavior", "unknown")
            print(f"  {name}: {current_branch} ({current_behavior}) -> {target_branch} (specified_branch)")
        print(f"\n[DRY RUN] No changes made. {len(projects)} project(s) would be updated.")
        return

    save_state(projects, state_file)
    _apply_branch_updates(org, projects, target_branch, workers, dry_run)


def _apply_branch_updates(org, projects, target_branch, workers, dry_run):
    """Set all projects to target_branch (with specified_branch behavior) using a thread pool."""
    print(f"Updating all projects to {target_branch} with {workers} workers...")

    def update(project):
        name = project["name"]
        try:
            set_project_branch(make_session(), org, project, target_branch, "specified_branch")
            print(f"  [OK] {name} -> default_branch={target_branch}, branching_behavior=specified_branch")
            return None
        except requests.HTTPError as e:
            print(f"  [FAIL] {name}: {e}", file=sys.stderr)
            return name

    errors = []
    with ThreadPoolExecutor(max_workers=workers) as executor:
        for result in as_completed(executor.submit(update, p) for p in projects):
            if result.result():
                errors.append(result.result())

    if errors:
        print(f"\nFailed to update {len(errors)} project(s): {errors}", file=sys.stderr)
        sys.exit(1)
    else:
        print(f"\nAll {len(projects)} project(s) updated to {target_branch}.")


def get_apv_report_created_at(session, org, catalog_name):
    """Return the created_at datetime of the latest all_projects_violations report for a catalog."""
    headers = get_headers()
    url = f"{BASE_URL}/{org}/reports/all_projects_violations"
    resp = session.get(url, headers=headers, params={"catalog_name": catalog_name}, timeout=30)
    resp.raise_for_status()
    created_at = resp.json().get("created_at")
    if not created_at:
        return None
    return datetime.fromisoformat(created_at.replace("Z", "+00:00"))


def check_and_restore_mode(workers, state_file, dry_run=False, force=False):
    """Check if APV reports ran since --set-master was run; if so, restore each project to its prior settings."""
    org = get_org()

    state = load_state(state_file)
    prior_settings = state["projects"]
    saved_at = datetime.fromisoformat(state["saved_at"]).replace(tzinfo=timezone.utc)

    print(f"Fetching all projects for org '{org}'...")
    projects = get_all_projects(org)
    print(f"Found {len(projects)} project(s).")

    if force:
        print("WARNING: --force-restore specified. Skipping APV report check and restoring immediately.")
    else:
        print(f"Checking APV reports generated after --set-master ran ({state['saved_at']})...")

        # Check each unique catalog represented across all projects.
        catalogs = {p["catalog"] for p in projects if p.get("catalog")}
        session = make_session()
        not_reported = []
        for catalog in sorted(catalogs):
            try:
                created_at = get_apv_report_created_at(session, org, catalog)
            except requests.HTTPError as e:
                print(f"  [WAIT] catalog '{catalog}': error fetching report — {e}")
                not_reported.append(catalog)
                continue

            if not created_at:
                print(f"  [WAIT] catalog '{catalog}': no APV report found.")
                not_reported.append(catalog)
            elif created_at <= saved_at:
                print(f"  [WAIT] catalog '{catalog}': last report was {created_at.date()}, before --set-master ran.")
                not_reported.append(catalog)
            else:
                print(f"  [DONE] catalog '{catalog}': APV report generated at {created_at}.")

        if not_reported:
            print(
                f"\n{len(not_reported)} catalog(s) have not had an APV report since --set-master ran on {state['saved_at']}: {not_reported}"
            )
            print("Not restoring branch settings. Re-run this script once the reports complete.")
            sys.exit(0)

    if dry_run:
        print("\n[DRY RUN] All scans complete. Would restore the following:")
        for project in projects:
            name = project["name"]
            prior = prior_settings.get(name)
            if not prior:
                print(f"  [SKIP] {name}: no prior settings in state file.")
            else:
                print(f"  {name}: -> default_branch={prior.get('default_branch')}, branching_behavior={prior.get('branching_behavior')}")
        print(f"\n[DRY RUN] No changes made. {len(projects)} project(s) would be restored.")
        return

    print(f"\nAll projects scanned. Restoring prior settings with {workers} workers...")

    def restore(project):
        name = project["name"]
        prior = prior_settings.get(name)
        if not prior:
            print(f"  [SKIP] {name}: no prior settings found in state file.", file=sys.stderr)
            return None
        try:
            set_project_branch(make_session(), org, project, prior["default_branch"], prior["branching_behavior"])
            print(f"  [OK] {name} -> default_branch={prior['default_branch']}, branching_behavior={prior['branching_behavior']}")
            return None
        except requests.HTTPError as e:
            print(f"  [FAIL] {name}: {e}", file=sys.stderr)
            return name

    latest_aligned = [
        p["name"] for p in projects
        if prior_settings.get(p["name"], {}).get("branching_behavior") == "latest_aligned_branch"
    ]

    errors = []
    with ThreadPoolExecutor(max_workers=workers) as executor:
        for result in as_completed(executor.submit(restore, p) for p in projects):
            if result.result():
                errors.append(result.result())

    if errors:
        print(f"\nFailed to restore {len(errors)} project(s): {errors}", file=sys.stderr)
        sys.exit(1)
    else:
        print(f"\nAll {len(projects)} project(s) restored to their prior settings.")
        if latest_aligned:
            print(
                f"\nWARNING: {len(latest_aligned)} project(s) restored to latest_aligned_branch mode: {latest_aligned}\n"
                "These projects' 'latest aligned' branch now reflects the APV scan branch rather than their\n"
                "original branch. They will self-correct once your normal CI runs an alignment against their\n"
                "intended branch."
            )
        os.remove(state_file)
        print(f"Deleted state file '{state_file}'.")


def main():
    parser = argparse.ArgumentParser(description="Tidelift branch settings manager")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--set-master",
        nargs="?",
        const=DEFAULT_BRANCH,
        metavar="BRANCH",
        help=f"Save prior branch settings, then set all projects to BRANCH (default: {DEFAULT_BRANCH}). "
             f"Example: --set-master develop",
    )
    group.add_argument(
        "--check-and-restore",
        action="store_true",
        help="Check if APV scans ran; restore each project to its prior settings if so",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=DEFAULT_WORKERS,
        help=f"Number of concurrent API requests (default: {DEFAULT_WORKERS})",
    )
    parser.add_argument(
        "--state-file",
        default=DEFAULT_STATE_FILE,
        help=f"Path to save/load prior branch settings (default: {DEFAULT_STATE_FILE})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview changes without making any API updates",
    )
    parser.add_argument(
        "--force-restore",
        action="store_true",
        help="Skip the APV report check and restore branches immediately (use for testing or emergencies)",
    )
    args = parser.parse_args()

    if args.set_master is not None:
        set_master_mode(args.workers, args.state_file, args.set_master, dry_run=args.dry_run)
    elif args.check_and_restore:
        check_and_restore_mode(args.workers, args.state_file, dry_run=args.dry_run, force=args.force_restore)


if __name__ == "__main__":
    main()
