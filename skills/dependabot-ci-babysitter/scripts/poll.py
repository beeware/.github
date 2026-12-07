#!/usr/bin/env python3
"""Dependabot CI babysitter: discover, monitor, restart, and report on
Dependabot PRs across a set of GitHub organizations.

See skills/dependabot-ci-babysitter/SKILL.md for the full workflow this
script supports.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass


def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


@dataclass(frozen=True)
class BumpInfo:
    dependency: str
    old_version: str
    new_version: str


# Matches Dependabot's single-dependency bump title format, e.g.:
#   "Bump foo from 1.2.3 to 1.2.4"
#   "Bump @actions/checkout from 3.5.0 to 4.0.0"
# Multi-dependency "group update" titles (e.g. "Bump the pip group with 3
# updates") intentionally do NOT match, since there's no single old/new
# version pair to classify.
_BUMP_TITLE_RE = re.compile(
    r"^Bump\s+(?P<dependency>\S+)\s+from\s+(?P<old>\S+)\s+to\s+(?P<new>\S+)(?:\s+in\s+/\S+)?\s*$"
)

# A "safe" semver-ish version: dotted numeric components only (optionally
# with a leading 'v'), plus an optional PEP 440 post-release suffix
# (".post1", "post1", "-post1", case-insensitive). A post-release doesn't
# change the major/minor/patch numbers, so it's ignored for classification.
# Anything else (pre-release tags, dates, hashes, "v2" with no minor/patch,
# etc.) is treated conservatively as unparseable.
_SIMPLE_VERSION_RE = re.compile(
    r"^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:[-_.]?post[-_.]?\d*)?$",
    re.IGNORECASE,
)


def parse_bump_title(title: str) -> BumpInfo | None:
    """Parse a Dependabot single-dependency bump title.

    Returns None for titles that don't match the single-dependency bump
    pattern (e.g. group updates, or non-Dependabot titles).
    """
    match = _BUMP_TITLE_RE.match(title.strip())
    if not match:
        return None
    return BumpInfo(
        dependency=match.group("dependency"),
        old_version=match.group("old"),
        new_version=match.group("new"),
    )


def _parse_simple_version(version: str) -> tuple[int, int, int] | None:
    """Parse a dotted-numeric version into (major, minor, patch).

    Missing minor/patch components default to 0. Returns None if the
    version doesn't match the simple numeric-dotted pattern.
    """
    match = _SIMPLE_VERSION_RE.match(version.strip())
    if not match:
        return None
    major, minor, patch = match.groups()
    return (int(major), int(minor or 0), int(patch or 0))


def is_major_bump(old_version: str, new_version: str) -> bool:
    """Determine whether a version bump is a major (semver) change.

    Conservative: if either version can't be parsed as simple dotted-numeric
    semver, this returns True (treat as major) so ambiguous bumps get
    flagged for manual review rather than silently auto-approved.
    """
    old_parsed = _parse_simple_version(old_version)
    new_parsed = _parse_simple_version(new_version)
    if old_parsed is None or new_parsed is None:
        return True
    return old_parsed[0] != new_parsed[0]


# A group update's commit message lists every bump on its own line, e.g.
#   "Updates `coverage` from 7.17.4 to 7.17.5"
# followed by an `updated-dependencies:` metadata block with one
# "- dependency-name: ..." entry per bump.
_GROUP_UPDATE_RE = re.compile(
    r"^Updates `[^`]+` from (?P<old>\S+) to (?P<new>\S+)\s*$", re.MULTILINE
)
_UPDATED_DEPENDENCY_RE = re.compile(r"^- dependency-name:", re.MULTILINE)


def is_major_group_update(commit_messages: str) -> bool:
    """Classify a Dependabot group update from its commit message(s).

    The group is major if any of its bumps is major. Conservative: it's also
    treated as major if no bumps can be parsed, or if the number of parsed
    bumps doesn't match the number of metadata entries (e.g. an "Updates the
    requirements on ..." line, which has no old/new version pair).
    """
    bumps = _GROUP_UPDATE_RE.findall(commit_messages)
    entries = _UPDATED_DEPENDENCY_RE.findall(commit_messages)
    if not bumps or len(bumps) != len(entries):
        return True
    return any(is_major_bump(old, new) for old, new in bumps)


class GhError(RuntimeError):
    """Raised when a `gh` CLI invocation fails."""


def run_gh(args: list[str]) -> str:
    """Run `gh <args>` and return stdout. Raises GhError on non-zero exit."""
    try:
        result = subprocess.run(
            ["gh", *args],
            check=True,
            text=True,
            capture_output=True,
        )
    except subprocess.CalledProcessError as exc:
        stderr = (exc.stderr or "").strip()
        raise GhError(f"gh {' '.join(args)} failed: {stderr}") from exc
    except FileNotFoundError as exc:
        raise GhError("the 'gh' CLI was not found on PATH") from exc
    return result.stdout


def discover_prs(orgs: list[str], since_iso: str) -> list[dict]:
    """Find open Dependabot PRs created on/after `since_iso` across `orgs`.

    Returns the raw list of PR dicts as produced by `gh search prs --json`.
    """
    args = ["search", "prs", "--app", "dependabot", "--state", "open"]
    for org in orgs:
        args += ["--owner", org]
    args += ["--created", f">={since_iso}"]
    args += [
        "--json",
        "repository,number,title,url,body,createdAt",
        "--limit",
        "1000",
    ]
    output = run_gh(args)
    return json.loads(output)


def fetch_commit_messages(repo: str, number: int) -> str:
    """The commit message bodies of a PR, joined.

    Used for group updates: the commit message lists every bump, while the PR
    body can be truncated at GitHub's 65,536-character limit.
    """
    output = run_gh(["pr", "view", str(number), "--repo", repo, "--json", "commits"])
    commits = json.loads(output).get("commits", [])
    return "\n".join(c.get("messageBody") or "" for c in commits)


def build_pr_record(pr: dict, commit_messages: str | None = None) -> dict:
    """Convert a raw `gh search prs` PR dict into a tracked-PR record.

    `commit_messages` is used to classify a group update, whose title has no
    version pair. Without it, a group update is treated as major.
    """
    bump = parse_bump_title(pr["title"])
    if bump is not None:
        dependency = bump.dependency
        old_version = bump.old_version
        new_version = bump.new_version
        is_major = is_major_bump(old_version, new_version)
    else:
        dependency = None
        old_version = None
        new_version = None
        if commit_messages is None:
            is_major = True  # can't classify -> conservative
        else:
            is_major = is_major_group_update(commit_messages)

    return {
        "repo": pr["repository"]["nameWithOwner"],
        "number": pr["number"],
        "title": pr["title"],
        "url": pr["url"],
        "body": pr.get("body", ""),
        "dependency": dependency,
        "old_version": old_version,
        "new_version": new_version,
        "is_major": is_major,
        "restart_count": 0,
        "status": "pending",
        "approved": False,
        "resolved": False,
        "externally_resolved": False,
        "externally_resolved_note": None,
        "last_error": None,
    }


def init_state(orgs: list[str], hours: int, state_file: str) -> dict:
    """Discover recent Dependabot PRs and write the initial tracking state."""
    since = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(
        hours=hours
    )
    since_iso = since.strftime("%Y-%m-%d")
    raw_prs = discover_prs(orgs=orgs, since_iso=since_iso)
    records = []
    for pr in raw_prs:
        commit_messages = None
        if parse_bump_title(pr["title"]) is None:
            # A group update: its title has no versions to compare.
            commit_messages = fetch_commit_messages(
                pr["repository"]["nameWithOwner"], pr["number"]
            )
        records.append(build_pr_record(pr, commit_messages))
    state = {
        # When the whole babysitting run began; preserved across every poll.
        "started_at": _utcnow().isoformat(timespec="seconds"),
        "orgs": orgs,
        "prs": records,
    }
    save_state(state_file, state)
    return state


def load_state(state_file: str) -> dict:
    with open(state_file, "r", encoding="utf-8") as fh:
        return json.load(fh)


def save_state(state_file: str, state: dict) -> None:
    with open(state_file, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2, sort_keys=True)
        fh.write("\n")


_RUN_ID_RE = re.compile(r"/actions/runs/(\d+)")


def fetch_pr_checks(repo: str, number: int) -> list[dict]:
    """Fetch CI check status for a PR via `gh pr checks`."""
    args = [
        "pr",
        "checks",
        str(number),
        "--repo",
        repo,
        "--json",
        "name,state,link,bucket,workflow",
    ]
    output = run_gh(args)
    return json.loads(output)


def is_precommit_check(check: dict) -> bool:
    """True if a check is a pre-commit check (by check name or workflow name).

    Pre-commit failures are deterministic (a hook rejected the code), so
    rerunning them can never turn the PR green.
    """
    haystack = f"{check.get('name') or ''} {check.get('workflow') or ''}".lower()
    return "pre-commit" in haystack or "precommit" in haystack


def classify_checks(checks: list[dict]) -> str:
    """Classify a PR's overall CI status from its individual checks.

    Returns one of: "no_checks", "failed_precommit", "failed_external",
    "failed", "pending", "passing". A pre-commit failure takes priority over
    other failures: rerunning other (possibly flaky) jobs can't make the PR
    pass while pre-commit is failing, so no restarts should be spent on it.
    The same goes for "failed_external", a failed check that isn't a GitHub
    Actions run (e.g. a Read the Docs build), which `gh run rerun` can't
    restart.
    """
    if not checks:
        return "no_checks"
    failed = [c for c in checks if c.get("bucket") == "fail"]
    if any(is_precommit_check(c) for c in failed):
        return "failed_precommit"
    if any(run_id_from_link(c.get("link") or "") is None for c in failed):
        return "failed_external"
    if failed:
        return "failed"
    buckets = {c.get("bucket") for c in checks}
    if "pending" in buckets or "cancel" in buckets:
        return "pending"
    return "passing"


def run_id_from_link(link: str) -> str | None:
    """Extract the numeric workflow run id from a check `link` URL."""
    match = _RUN_ID_RE.search(link)
    return match.group(1) if match else None


def failed_run_urls(checks: list[dict]) -> list[str]:
    """Unique failed-check links, one per distinct workflow run (first seen)."""
    seen_run_ids: set[str] = set()
    result: list[str] = []
    for check in checks:
        if check.get("bucket") != "fail":
            continue
        link = check.get("link", "")
        run_id = run_id_from_link(link)
        key = run_id if run_id is not None else link
        if key in seen_run_ids:
            continue
        seen_run_ids.add(key)
        result.append(link)
    return result


def rerun_failed_run(repo: str, run_link: str) -> None:
    """Rerun only the failed jobs of the workflow run referenced by `run_link`."""
    run_id = run_id_from_link(run_link)
    if run_id is None:
        raise GhError(f"could not extract a run id from link: {run_link}")
    run_gh(["run", "rerun", run_id, "--repo", repo, "--failed"])


_current_user_cache: list[str] = []


def current_user() -> str:
    """Login of the authenticated `gh` user (cached per process)."""
    if not _current_user_cache:
        _current_user_cache.append(run_gh(["api", "user", "--jq", ".login"]).strip())
    return _current_user_cache[0]


def latest_review_states(repo: str, number: int) -> dict[str, str]:
    """Map each reviewer's login to their latest decisive review state.

    COMMENTED reviews don't change approval status; a later
    CHANGES_REQUESTED or DISMISSED does.
    """
    output = run_gh(["pr", "view", str(number), "--repo", repo, "--json", "reviews"])
    latest: dict[str, str] = {}
    for review in json.loads(output).get("reviews", []):
        login = (review.get("author") or {}).get("login")
        if review.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            latest[login] = review["state"]
    return latest


def already_approved_by_me(repo: str, number: int) -> bool:
    """True if the authenticated user's latest decisive review is an approval.

    GitHub is the source of truth, so this holds across restarts and fresh
    state files.
    """
    return latest_review_states(repo, number).get(current_user()) == "APPROVED"


def has_manual_approval(repo: str, number: int) -> bool:
    """True if any reviewer's latest decisive review is an approval."""
    return "APPROVED" in latest_review_states(repo, number).values()


def approve_pr(repo: str, number: int) -> None:
    """Approve a pull request."""
    run_gh(["pr", "review", str(number), "--repo", repo, "--approve"])


def check_pr_still_open(repo: str, number: int) -> bool:
    """Return True iff the PR is still open (not closed/merged)."""
    output = run_gh(["pr", "view", str(number), "--repo", repo, "--json", "state"])
    data = json.loads(output)
    return data.get("state") == "OPEN"


def poll_once(state: dict, state_file: str) -> dict:
    """Run one polling pass over every unresolved PR in `state`, mutating it.

    A PR is resolved only once it is approved (automatically, or manually for
    major bumps) or closed/merged. The "gave up" states (`GAVE_UP_STATUSES`)
    are transient: a human may restart CI or push a fix, so they are
    re-checked on every pass.

    A `GhError` raised while processing one record is caught and recorded on
    that record's `last_error` field rather than aborting the whole batch,
    so a single transient `gh` failure doesn't prevent later records in the
    same pass from being processed, and doesn't lose already-applied side
    effects (e.g. a rerun that fired before a later step raised).
    """
    for record in state["prs"]:
        record["restarted_this_pass"] = False
        if record["resolved"]:
            continue

        repo = record["repo"]
        number = record["number"]
        previous_status = record["status"]

        try:
            if not check_pr_still_open(repo, number):
                record["externally_resolved"] = True
                record["externally_resolved_note"] = (
                    "closed or merged outside this skill"
                )
                record["resolved"] = True
                record["status"] = "externally_resolved"
            else:
                checks = fetch_pr_checks(repo, number)
                bucket = classify_checks(checks)

                if bucket == "passing":
                    record["status"] = "passing"
                    record["manually_restarted"] = False
                    if record["is_major"]:
                        # Never auto-approve a major bump; wait for a human.
                        if has_manual_approval(repo, number):
                            record["approved"] = True
                    elif not record["approved"]:
                        if not already_approved_by_me(repo, number):
                            approve_pr(repo, number)
                        record["approved"] = True
                    record["resolved"] = record["approved"]
                elif bucket in ("pending", "no_checks"):
                    if previous_status in (
                        "failed_limit_reached",
                        "failed_precommit",
                        "failed_external",
                    ):
                        # CI went from failed back to running: a human
                        # restarted it or pushed a fix.
                        record["manually_restarted"] = True
                    record["status"] = "pending"
                elif bucket in ("failed_precommit", "failed_external"):
                    # A rerun can't fix these: pre-commit failures are
                    # deterministic, and `gh run rerun` can't restart a
                    # check outside GitHub Actions. Leave them for a human.
                    record["status"] = bucket
                    record["manually_restarted"] = False
                elif bucket == "failed":
                    record["manually_restarted"] = False
                    if record["restart_count"] < MAX_RESTARTS:
                        for url in failed_run_urls(checks):
                            rerun_failed_run(repo, url)
                        record["restart_count"] += 1
                        record["status"] = "retrying"
                        record["restarted_this_pass"] = True
                    else:
                        record["status"] = "failed_limit_reached"
        except (GhError, json.JSONDecodeError) as exc:
            record["last_error"] = str(exc)
            record["error_count"] = record.get("error_count", 0) + 1
            if record["error_count"] >= MAX_CONSECUTIVE_ERRORS:
                # Persistent failure for this PR (e.g. permissions). Report it
                # as gave up, but keep re-checking it in case gh recovers.
                record["status"] = "error_limit_reached"
        else:
            record["last_error"] = None
            record["error_count"] = 0

    save_state(state_file, state)
    return state


MAX_RESTARTS = 2
MAX_CONSECUTIVE_ERRORS = 3
POLL_INTERVAL_SECONDS = 600

# Statuses where the script has stopped acting and a human must intervene.
# They are transient: every pass re-checks them in case CI was restarted,
# a fix was pushed, or gh started working again.
GAVE_UP_STATUSES = (
    "failed_limit_reached",
    "failed_precommit",
    "failed_external",
    "error_limit_reached",
)


def loop_should_continue(state: dict) -> bool:
    """True while any PR is unresolved.

    A PR is resolved only when it is approved or closed/merged, so the loop
    keeps going while PRs are pending, retrying, gave up, or awaiting
    manual approval.
    """
    return any(not p["resolved"] for p in state["prs"])


def _awaiting_manual_approval(record: dict) -> bool:
    return (
        record["is_major"] and record["status"] == "passing" and not record["approved"]
    )


ANALYSIS_PENDING = (
    "_ANALYSIS PENDING — run release-note analysis and record it with --set-analysis._"
)


def _pr_link(record: dict) -> str:
    return f"[{record['repo']}#{record['number']}]({record['url']})"


def _status_label(record: dict) -> str:
    status = record["status"]
    if status == "retrying":
        return f"retrying ({record['restart_count']}/{MAX_RESTARTS})"
    if status == "pending" and record.get("manually_restarted"):
        return "pending (manually restarted)"
    if status == "passing":
        if record["approved"]:
            return "passing (approved)"
        if record["is_major"]:
            return "passing (major bump, needs manual approval)"
        return "passing"
    if status == "failed_limit_reached":
        return "gave up (failed after restart limit, needs manual restart)"
    if status == "failed_precommit":
        return "gave up (pre-commit failed, needs manual fix)"
    if status == "failed_external":
        return "gave up (non-Actions check failed, needs manual restart)"
    if status == "error_limit_reached":
        return "gave up (gh errors, needs manual check)"
    return status


def _format_timestamp(iso: str) -> str:
    try:
        parsed = datetime.datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return str(iso)
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(datetime.timezone.utc)
    return parsed.strftime("%Y-%m-%d %H:%M:%S UTC")


def render_report(state: dict, now: str | None = None) -> str:
    """Render the per-cycle markdown status report from the tracking state."""
    if now is None:
        now = _utcnow()
    next_poll = None
    if isinstance(now, datetime.datetime):
        next_poll = (now + datetime.timedelta(seconds=POLL_INTERVAL_SECONDS)).strftime(
            "%H:%M:%S UTC"
        )
        now = now.strftime("%Y-%m-%d %H:%M:%S UTC")

    prs = state["prs"]
    tracked = [p for p in prs if p["status"] != "externally_resolved"]
    external = [p for p in prs if p["status"] == "externally_resolved"]

    def count(status: str) -> int:
        return sum(1 for p in tracked if p["status"] == status)

    lines = [f"## Dependabot CI Status — {now}", ""]
    if state.get("started_at"):
        lines += [f"Run started: {_format_timestamp(state['started_at'])}", ""]
    lines += [
        f"Approved: {sum(1 for p in tracked if p['approved'])}   "
        f"Awaiting manual approval: {sum(1 for p in tracked if _awaiting_manual_approval(p))}   "
        f"Pending: {count('pending')}   "
        f"Retrying: {count('retrying')}   "
        f"Gave up: {sum(1 for p in tracked if p['status'] in GAVE_UP_STATUSES)} "
        f"(restart limit: {count('failed_limit_reached')}, "
        f"pre-commit: {count('failed_precommit')}, "
        f"non-Actions: {count('failed_external')}, "
        f"gh errors: {count('error_limit_reached')})   "
        f"Restarted this pass: {sum(1 for p in tracked if p.get('restarted_this_pass'))}",
        "",
        "### Tracked projects",
        "",
    ]
    if not tracked:
        lines.append("_(none)_")
    for repo in sorted({p["repo"] for p in tracked}):
        lines.append(
            f"- [{repo}](https://github.com/{repo}/pulls?q=is:pr+is:open+author:app/dependabot)"
        )
        for p in sorted(
            (p for p in tracked if p["repo"] == repo), key=lambda p: p["number"]
        ):
            lines.append(
                f"  - [#{p['number']} {p['title']}]({p['url']}) — {_status_label(p)}"
            )

    def by_pr(p: dict) -> tuple:
        return (p["repo"], p["number"])

    # Once a major bump has been manually approved, its analysis is no longer
    # needed, so it drops out of this section.
    majors = sorted((p for p in tracked if _awaiting_manual_approval(p)), key=by_pr)
    if majors:
        lines += ["", "### Major version bumps — passed CI, needs manual approval", ""]
        for p in majors:
            if p.get("dependency"):
                summary = f"{p['dependency']} {p['old_version']} → {p['new_version']}"
            else:
                summary = p["title"]
            lines.append(f"- {_pr_link(p)} — {summary}")
            lines.append(f"  {p.get('analysis') or ANALYSIS_PENDING}")

    gave_up = sorted((p for p in tracked if p["status"] in GAVE_UP_STATUSES), key=by_pr)
    if gave_up:
        lines += [
            "",
            "### Gave up — needs manual intervention (re-checked every pass)",
            "",
        ]
        for p in gave_up:
            lines.append(f"- {_pr_link(p)} — {_status_label(p)} — {p['title']}")

    if external:
        lines += ["", "### Externally resolved (no longer tracked)", ""]
        for p in sorted(external, key=by_pr):
            note = (
                p.get("externally_resolved_note")
                or "closed or merged outside this skill"
            )
            lines.append(f"- {_pr_link(p)} — {note}")

    errored = sorted((p for p in prs if p.get("last_error")), key=by_pr)
    if errored:
        lines += ["", "### Errors (gh CLI failures — will retry next cycle)", ""]
        for p in errored:
            lines.append(f"- {_pr_link(p)} — {p['last_error']}")

    lines.append("")
    in_progress = sum(1 for p in prs if not p["resolved"])
    if loop_should_continue(state):
        line = f"**Loop status: CONTINUE** — {in_progress} PR(s) still in progress."
        if next_poll:
            line += (
                f" Next poll at {next_poll} (in {POLL_INTERVAL_SECONDS // 60} minutes)."
            )
        lines.append(line)
    else:
        lines.append("**Loop status: DONE** — every PR is resolved.")

    return "\n".join(lines) + "\n"


def set_analysis(state: dict, pr_ref: str, analysis: str) -> None:
    """Store release-note analysis text on the record matching `owner/repo#N`."""
    repo, _, number = pr_ref.rpartition("#")
    for record in state["prs"]:
        if record["repo"] == repo and str(record["number"]) == number:
            record["analysis"] = analysis
            return
    raise KeyError(f"no tracked PR matches {pr_ref!r}")


AGENT_REMINDER = (
    "\n[AGENT INSTRUCTION — not part of the report] The user cannot see this "
    "tool output. Your next message must contain the report above verbatim, "
    "from the '## Dependabot CI Status' heading through the 'Loop status' "
    "line. Post it before running any other command. Never run `sleep` "
    "yourself; the next poll uses `--poll --wait 600`."
)

DEFAULT_ORGS = ["beeware", "dmgbuild"]
DEFAULT_STATE_FILE = ".dependabot-babysitter-state.json"


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Discover and monitor Dependabot PR CI status. Every mode prints "
            "the markdown status report (use --json for the raw state)."
        ),
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--init", action="store_true", help="Discover PRs and initialize state."
    )
    mode.add_argument(
        "--poll", action="store_true", help="Run one polling pass over tracked PRs."
    )
    mode.add_argument(
        "--report", action="store_true", help="Print the report without polling."
    )
    mode.add_argument(
        "--set-analysis",
        metavar="OWNER/REPO#N",
        help="Store major-bump release-note analysis (with --analysis) for one PR.",
    )
    parser.add_argument("--analysis", help="Analysis text for --set-analysis.")
    parser.add_argument(
        "--wait",
        type=int,
        default=0,
        metavar="SECONDS",
        help="With --poll: sleep this long first, then poll (the report is "
        "timestamped when the poll actually runs).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print the full JSON state (including PR bodies) instead of the report.",
    )
    parser.add_argument(
        "--org",
        action="append",
        dest="orgs",
        help="GitHub org to search (repeatable). Default: beeware, dmgbuild.",
    )
    parser.add_argument(
        "--hours",
        type=int,
        default=24,
        help="How many hours back to search for new PRs (--init only). Default: 24.",
    )
    parser.add_argument(
        "--state-file",
        default=DEFAULT_STATE_FILE,
        help=f"Path to the JSON state file. Default: {DEFAULT_STATE_FILE}",
    )
    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    orgs = args.orgs or DEFAULT_ORGS

    if args.set_analysis and not args.analysis:
        parser.error("--set-analysis requires --analysis")
    if args.wait and not args.poll:
        parser.error("--wait can only be used with --poll")

    try:
        if args.init:
            state = init_state(orgs=orgs, hours=args.hours, state_file=args.state_file)
        elif args.poll:
            if args.wait > 0:
                time.sleep(args.wait)
            state = load_state(args.state_file)
            state = poll_once(state, args.state_file)
        elif args.set_analysis:
            state = load_state(args.state_file)
            set_analysis(state, args.set_analysis, args.analysis)
            save_state(args.state_file, state)
        else:
            state = load_state(args.state_file)
    except (GhError, json.JSONDecodeError) as exc:
        sys.exit(f"error: {exc}")
    except KeyError as exc:
        sys.exit(f"error: {exc.args[0]}")

    # A run that reaches DONE has completed successfully: clean up its state.
    # (--report/--set-analysis only inspect state, so they never delete it.)
    cleaned_up = False
    if (args.init or args.poll) and not loop_should_continue(state):
        try:
            os.remove(args.state_file)
            cleaned_up = True
        except FileNotFoundError:
            pass

    if args.json:
        print(json.dumps(state, indent=2, sort_keys=True))
    else:
        report = render_report(state)
        if cleaned_up:
            report += f"\nState file `{args.state_file}` removed (run complete).\n"
        print(report, end="", flush=True)
        print(AGENT_REMINDER, file=sys.stderr, flush=True)


if __name__ == "__main__":
    main()
