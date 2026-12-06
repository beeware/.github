---
name: dependabot-ci-babysitter
description: Monitor and manage CI for recent Dependabot PRs across beeware and dmgbuild
---

# Dependabot CI Babysitter

Find Dependabot PRs opened in the last 24 hours across the `beeware` and
`dmgbuild` GitHub organizations, then monitor their CI in 10-minute cycles:
restart flaky failures (up to 2 times per PR), auto-approve PRs that pass CI
(except major-version bumps, which need manual review), and report status
every cycle until every PR is approved, merged, or closed.

A grouped update ("Bump the ... group with N updates") is classified from
the "Updates `x` from A to B" lines in its Dependabot commit message: it's a
major bump if any of those bumps is, or if any bump can't be parsed.

Pre-commit failures are never restarted: a failing pre-commit check is
deterministic (a hook rejected the change), so the script marks the PR
"gave up" and leaves it for a human to fix. The same goes for a failed check
that isn't a GitHub Actions run (e.g. a Read the Docs build), which `gh run
rerun` can't restart.

**"Gave up" and "awaiting manual approval" are transient states.** The
script re-checks those PRs on every pass. A human may restart CI, push a
fix, or approve a major bump between cycles. When CI goes back to running,
the PR shows as `pending (manually restarted)`. When it passes, it's
approved as usual. Once a major bump has a human approval on GitHub, it shows
as `passing (approved)` and its release-note analysis is no longer shown.

**Prerequisite:** the `gh` CLI must be installed and authenticated. Run
`gh auth status` first; if it fails, stop and tell the user to authenticate
`gh` before retrying.

## The cycle report

`poll.py` renders the status report itself. Every mode (`--init`, `--poll`,
`--report`, `--set-analysis`) prints the markdown report to stdout. Each
cycle, your reply to the user consists of:

1. The report, copied verbatim from the command output into your message.
2. At most two sentences on what changed since the last cycle.

Tool output is not visible to the user as a report, so the report has to
appear in your own message text. Run `poll.py` without redirecting or
filtering its stdout, so the report you copy is the one the script produced.
Use `--json` only if you need a raw field that the report doesn't show (e.g.
a PR `body` for release-note analysis), and pipe it through `python3 -c` /
`jq` to pull out just that field.

## Steps

1. **Initialize.** Run:
   ```
   python3 skills/dependabot-ci-babysitter/scripts/poll.py --init \
     --state-file .dependabot-babysitter-state.json
   ```
   This discovers open Dependabot PRs created in the last 24 hours, records
   the run's start time (`started_at`, shown as "Run started" in every
   report), and prints the initial report. If the "Tracked projects" section
   is empty, tell the user there is nothing to monitor and stop. Otherwise,
   post the report (see "The cycle report").

2. **Poll loop.** Repeat until the report says `**Loop status: DONE**`:

   a. Run this as one command, on its own (no `sleep`, no `;`/`&&`
      chaining, and nothing else in parallel):
      ```
      python3 skills/dependabot-ci-babysitter/scripts/poll.py --poll --wait 600 \
        --state-file .dependabot-babysitter-state.json
      ```
      Set the bash tool timeout to at least 900000 ms. The script waits 10
      minutes, then checks CI on every unresolved PR (including gave-up PRs
      and majors awaiting approval), reruns failed jobs (up to the 2-restart
      limit, never for pre-commit or non-Actions failures), approves
      passing non-major PRs that you haven't already approved on GitHub,
      detects manual approval of major bumps, detects externally resolved
      PRs, and prints the report. The report's timestamp is when the check
      actually ran.

   b. If the report contains `ANALYSIS PENDING` for any major bump, do the
      release-note analysis (step 3) for each of them and store it. Only
      majors still awaiting approval appear in that section, so don't
      analyze PRs that are already `passing (approved)`:
      ```
      python3 skills/dependabot-ci-babysitter/scripts/poll.py \
        --set-analysis '<owner>/<repo>#<number>' --analysis '<2-4 sentences>' \
        --state-file .dependabot-babysitter-state.json
      ```
      This prints the updated report. Use it as this cycle's report.

   c. **Post the cycle report** to the user (see "The cycle report"). It
      starts with the `## Dependabot CI Status — <UTC timestamp>` heading
      and ends with the `**Loop status: ...**` line, which gives the next
      poll time.

   d. Read the last line of the report:
      - `**Loop status: CONTINUE**`: go back to step 2a.
      - `**Loop status: DONE**`: go to step 4.

3. **Major-bump release-note analysis.** For a major-bump PR that is
   passing CI:
   - Read the PR body (`--report --json`, then extract that PR's `body`)
     for a "Release notes" / "Changelog" section.
   - If the body lacks detail, fetch the dependency's GitHub releases, e.g.
     `gh api repos/<dep-owner>/<dep-repo>/releases --jq '.[] | select(.tag_name | test("<new_version>"))'`,
     or use `webfetch` on a release URL from the body.
   - Write 2-4 sentences: does anything suggest a backwards-incompatible
     change (removed API, breaking config, changed defaults) that passing CI
     wouldn't catch? If nothing stands out, say so. You make this call
     yourself; don't skip it.

4. **Finish.** The loop ends only when the report says
   `**Loop status: DONE**`, meaning every PR is approved (automatically, or
   manually for majors) or closed/merged. While the loop runs, these
   "gave up" states are reported in their own section and re-checked on
   every pass (they never end the loop):
   - `gave up (failed after restart limit, needs manual restart)`: CI still
     failed after 2 automatic restarts. The script won't restart it again;
     a human restart is picked up on the next pass.
   - `gave up (pre-commit failed, needs manual fix)`: pre-commit failed, so
     no restart was attempted.
   - `gave up (non-Actions check failed, needs manual restart)`: a check
     outside GitHub Actions (e.g. Read the Docs) failed, so no restart was
     attempted. Restart it on that service.
   - `gave up (gh errors, needs manual check)`: `gh` failed on 3 polls in a
     row for that PR. Normal handling resumes once `gh` succeeds again.

   On DONE, `poll.py` deletes the state file itself and adds a
   "State file ... removed" line after the report. Post the final report,
   then a summary that links every PR approved and every PR closed/merged
   outside the skill.

## Linking PRs

Whenever you mention a PR in your own text (cycle summaries, the final
summary, lists of gave-up PRs or PRs awaiting approval), write it as a
markdown link: `[owner/repo#N](https://github.com/owner/repo/pull/N)`. The
report already does this; copy the link from it rather than writing a bare
`#N` or `owner/repo#N`.

## Notes

- Never call `gh pr merge`; merging is always manual.
- This skill never auto-approves a major-version bump, however clean the
  release notes look. Still do and report the release-note analysis to save
  the human time.
- If `poll.py` exits non-zero, show the error to the user. Don't keep
  looping as if nothing happened.
