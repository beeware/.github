"""Post Brutus's automated comments on issues and pull requests.

Usage::

    python scripts/brutus_comments.py

Run by .github/workflows/brutus-comments.yml once a day, and whenever there's
new activity in Toga or Briefcase. Each run finds the open issues and pull
requests in the `GITHUB_REPOSITORY_OWNER` organization that changed recently,
and posts any comments they need, following the rules in
.github/brutus-comments.toml:

- `away`: an out-of-office notice, during an away period, on a thread where a
  contributor is waiting.
- `failed-checks.<name>`: a notice on a contributor's pull request when any of
  the named checks fails.

Each comment carries a hidden marker naming its rule, so it's posted at most
once per thread (or, for the out-of-office notice, once per away period). A team
member can include `<!-- brutus-comments: ignore -->` anywhere in a thread to
stop any more comments being posted there.

The comments are posted as the account that owns the token in `GITHUB_TOKEN`.
Set `DRY_RUN=true` to print the comments that would be posted, without posting
them.
"""

from __future__ import annotations

import json
import os
import sys
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

from _github import API_ROOT, api_get

CONFIG = Path(__file__).parents[1] / ".github" / "brutus-comments.toml"
TEAM = {"OWNER", "MEMBER", "COLLABORATOR"}
# How far back each run looks for activity. The daily scheduled run looks back
# further, to catch anything that the other runs missed.
LOOKBACK = timedelta(hours=6)
DAILY_LOOKBACK = timedelta(days=7)


def utc_midnight(day: date) -> datetime:
    """The start of `day`, in UTC."""
    return datetime.combine(day, time(), tzinfo=timezone.utc)


def created(item: dict) -> datetime:
    """When an issue, pull request or comment was created."""
    return datetime.fromisoformat(item["created_at"])


def get_all(url: str, key: str | None = None, **params: str) -> list[dict]:
    """GET every page of a list endpoint. For endpoints that wrap the list in an
    object, such as search results, `key` names the list."""
    results = []
    page = 1
    while True:
        query = urllib.parse.urlencode({**params, "per_page": 100, "page": page})
        batch = api_get(f"{url}?{query}")
        if key:
            batch = batch[key]
        results.extend(batch)
        if len(batch) < 100:
            return results
        page += 1


def post_comment(url: str, body: str) -> None:
    """Post `body` as a comment to an issue's `comments_url`."""
    request = urllib.request.Request(
        url,
        data=json.dumps({"body": body}).encode(),
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}",
        },
    )
    urllib.request.urlopen(request).close()


def is_bot(item: dict, bot: str) -> bool:
    """Is an issue, pull request or comment by a bot, including this one?"""
    return item["user"]["type"] == "Bot" or item["user"]["login"] == bot


def is_contributor(item: dict) -> bool:
    """Is an issue, pull request or comment by a contributor, rather than a team
    member?"""
    return item["author_association"] not in TEAM


def marker(rule: str) -> str:
    """The hidden marker that identifies a comment posted for `rule`."""
    return f"<!-- brutus-comments: {rule} -->"


def is_ignored(thread: dict, comments: list[dict]) -> bool:
    """Has a team member put the ignore tag anywhere in `thread`?"""
    return any(
        not is_contributor(item) and marker("ignore") in (item["body"] or "")
        for item in [thread, *comments]
    )


def has_posted(
    comments: list[dict], bot: str, rule: str, since: datetime | None = None
) -> bool:
    """Has `bot` already posted the comment for `rule` (since `since`, if
    given)?"""
    return any(
        c["user"]["login"] == bot
        and marker(rule) in c["body"]
        and (since is None or created(c) >= since)
        for c in comments
    )


def away_message(
    away: dict, thread: dict, comments: list[dict], bot: str, now: datetime
) -> str | None:
    """The out-of-office notice for `thread`, if the team is away and a
    contributor is waiting on it.

    A contributor is waiting if, since the away period started, the latest
    activity by a person (opening the thread or commenting on it) is theirs.
    """
    for period in away["dates"]:
        start = utc_midnight(period["start"])
        # The end date is inclusive, so the team is back the following day.
        back = utc_midnight(period["end"] + timedelta(days=1))
        if start <= now < back:
            break
    else:
        return None
    if has_posted(comments, bot, "away", since=start):
        return None

    # Activity since `start`, oldest first: the thread itself if it's new, then
    # the comments, which the API returns oldest first.
    activity = [c for c in comments if created(c) >= start]
    if created(thread) >= start:
        activity = [thread, *activity]
    people = [item for item in activity if not is_bot(item, bot)]
    if not people or not is_contributor(people[-1]):
        return None
    waiting = people[-1]
    return (
        away["message"]
        .replace("{author}", f"@{waiting['user']['login']}")
        .replace("{comment_type}", "contribution" if waiting is thread else "comment")
        .replace("{return_date}", f"{back:%A, %B} {back.day}")
    )


def failed_checks_message(
    rule: str, config: dict, thread: dict, comments: list[dict], bot: str
) -> str | None:
    """The failed-checks notice for `thread`, if it's a contributor's pull
    request and any of the configured checks failed on its latest commit."""
    if (
        "pull_request" not in thread
        or thread["draft"]
        or is_bot(thread, bot)
        or not is_contributor(thread)
        or has_posted(comments, bot, rule)
    ):
        return None

    pull = api_get(thread["pull_request"]["url"])
    runs = get_all(
        f"{pull['base']['repo']['url']}/commits/{pull['head']['sha']}/check-runs",
        key="check_runs",
    )
    # A check can run more than once on the same commit (editing a pull request
    # re-runs the PR template check, for example), so only its latest run counts.
    latest = {run["name"]: run for run in sorted(runs, key=lambda run: run["id"])}
    failed = [
        run
        for run in latest.values()
        if run["conclusion"] == "failure"
        and any(
            run["name"] == check or run["name"].endswith(f"/ {check}")
            for check in config["checks"]
        )
    ]
    if not failed:
        return None
    links = "\n".join(f"- [{run['name']}]({run['html_url']})" for run in failed)
    return config["message"].replace("{failed_checks}", links)


def messages_for(
    config: dict, thread: dict, comments: list[dict], bot: str, now: datetime
) -> Iterator[tuple[str, str]]:
    """Yield `(rule, message)` for each comment that `thread` needs."""
    if is_ignored(thread, comments):
        return
    if "away" in config:
        message = away_message(config["away"], thread, comments, bot, now)
        if message:
            yield "away", message
    for name, rule_config in config.get("failed-checks", {}).items():
        rule = f"failed-checks.{name}"
        message = failed_checks_message(rule, rule_config, thread, comments, bot)
        if message:
            yield rule, message


def plural(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


def main() -> None:
    config = tomllib.loads(CONFIG.read_text())
    org = os.environ["GITHUB_REPOSITORY_OWNER"]
    dry_run = os.environ.get("DRY_RUN") == "true"
    bot = api_get(f"{API_ROOT}/user")["login"]
    now = datetime.now(timezone.utc)

    scheduled = os.environ.get("GITHUB_EVENT_NAME") == "schedule"
    lookback = DAILY_LOOKBACK if scheduled else LOOKBACK
    since = (now - lookback).strftime("%Y-%m-%dT%H:%M:%SZ")
    threads = get_all(
        f"{API_ROOT}/search/issues",
        key="items",
        q=f"org:{org} is:open archived:false updated:>={since}",
    )

    posted = 0
    errors = False
    for thread in threads:
        if thread["locked"]:
            continue
        # If GitHub returns an error, move on to the next thread. A later run will
        # check this one again.
        try:
            comments = get_all(thread["comments_url"]) if thread["comments"] else []
            for rule, message in messages_for(config, thread, comments, bot, now):
                if dry_run:
                    print(f"Would post {rule} on {thread['html_url']}")
                else:
                    body = f"{message.strip()}\n\n{marker(rule)}"
                    post_comment(thread["comments_url"], body)
                    print(f"Posted {rule} on {thread['html_url']}")
                posted += 1
        except urllib.error.URLError as e:
            print(f"Skipped {thread['html_url']}: {e}")
            errors = True

    if posted:
        result = f"{'would post' if dry_run else 'posted'} {plural(posted, 'comment')}"
    else:
        result = "nothing to post"
    print(f"Checked {plural(len(threads), 'thread')} updated since {since}; {result}.")
    sys.exit(1 if errors else 0)


if __name__ == "__main__":
    main()
