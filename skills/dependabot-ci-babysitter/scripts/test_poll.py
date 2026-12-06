# skills/dependabot-ci-babysitter/scripts/test_poll.py
import json
import os
import subprocess
from unittest.mock import MagicMock, patch

import pytest
from poll import (
    MAX_CONSECUTIVE_ERRORS,
    BumpInfo,
    GhError,
    approve_pr,
    build_pr_record,
    check_pr_still_open,
    classify_checks,
    discover_prs,
    failed_run_urls,
    fetch_pr_checks,
    has_manual_approval,
    init_state,
    is_major_bump,
    is_precommit_check,
    load_state,
    loop_should_continue,
    main,
    parse_bump_title,
    poll_once,
    render_report,
    rerun_failed_run,
    run_gh,
    run_id_from_link,
    save_state,
)


@pytest.fixture(autouse=True)
def _no_real_review_lookup(request):
    """Never hit GitHub for review lookups unless a test patches it itself."""
    name = request.node.name
    if "already_approved_by_me" in name or "has_manual_approval" in name:
        yield
        return
    with (
        patch("poll.already_approved_by_me", return_value=False),
        patch("poll.has_manual_approval", return_value=False),
    ):
        yield


def test_parse_bump_title_simple():
    result = parse_bump_title("Bump foo from 1.2.3 to 1.2.4")
    assert result == BumpInfo(
        dependency="foo", old_version="1.2.3", new_version="1.2.4"
    )


def test_parse_bump_title_scoped_dependency():
    result = parse_bump_title("Bump @actions/checkout from 3.5.0 to 4.0.0")
    assert result == BumpInfo(
        dependency="@actions/checkout", old_version="3.5.0", new_version="4.0.0"
    )


def test_parse_bump_title_group_update_returns_none():
    result = parse_bump_title("Bump the pip group with 3 updates")
    assert result is None


def test_parse_bump_title_non_dependabot_title_returns_none():
    result = parse_bump_title("Fix a typo in the README")
    assert result is None


def test_parse_bump_title_with_path_suffix():
    result = parse_bump_title("Bump foo from 1.0.0 to 1.0.1 in /frontend")
    assert result == BumpInfo(
        dependency="foo", old_version="1.0.0", new_version="1.0.1"
    )


def test_parse_bump_title_with_nested_path_suffix():
    result = parse_bump_title("Bump foo from 1.0.0 to 1.0.1 in /packages/core")
    assert result == BumpInfo(
        dependency="foo", old_version="1.0.0", new_version="1.0.1"
    )


def test_is_major_bump_true_on_major_change():
    assert is_major_bump("1.2.3", "2.0.0") is True


def test_is_major_bump_false_on_minor_change():
    assert is_major_bump("1.2.3", "1.3.0") is False


def test_is_major_bump_false_on_patch_change():
    assert is_major_bump("1.2.3", "1.2.4") is False


def test_is_major_bump_conservative_on_unparseable_version():
    # "v2" and "20230101" aren't dotted-numeric semver -> treat as major
    assert is_major_bump("v2", "20230101") is True


@pytest.mark.parametrize(
    "old, new",
    [
        ("1.4.0", "1.4.0.post1"),  # post-release of the same version
        ("1.3.0", "1.4.0.post1"),  # minor bump to a post-release
        ("1.4.0.post1", "1.4.0.post2"),  # post-release to post-release
        ("1.4.0.post1", "1.4.1"),  # post-release to patch
        ("1.4.0", "1.4.0post1"),  # PEP 440 alternate spellings
        ("1.4.0", "1.4.0-post1"),
        ("1.4.0", "1.4.0.POST1"),
    ],
)
def test_is_major_bump_false_on_post_release_without_major_change(old, new):
    assert is_major_bump(old, new) is False


@pytest.mark.parametrize(
    "old, new",
    [
        ("1.2.0", "2.0.1.post1"),
        ("1.4.0.post1", "2.0.0"),
    ],
)
def test_is_major_bump_true_on_post_release_with_major_change(old, new):
    assert is_major_bump(old, new) is True


def test_build_pr_record_post_release_bump_is_not_major():
    pr = {
        "number": 7,
        "title": "Bump foo from 1.4.0 to 1.4.0.post1",
        "url": "https://github.com/beeware/briefcase/pull/7",
        "repository": {"nameWithOwner": "beeware/briefcase"},
        "createdAt": "2024-01-01T00:00:00Z",
    }
    assert build_pr_record(pr)["is_major"] is False


def test_is_major_bump_conservative_on_prerelease_suffix():
    # Versions with non-numeric components fall back to "major" to be safe
    assert is_major_bump("1.2.3-beta.1", "1.2.3-beta.2") is True


def test_run_gh_returns_stdout_on_success():
    completed = MagicMock(stdout="hello\n", returncode=0)
    with patch("poll.subprocess.run", return_value=completed) as mock_run:
        result = run_gh(["pr", "list"])
    assert result == "hello\n"
    mock_run.assert_called_once()
    called_args = mock_run.call_args[0][0]
    assert called_args == ["gh", "pr", "list"]


def test_run_gh_raises_ghexception_on_failure():
    error = subprocess.CalledProcessError(
        returncode=1, cmd=["gh", "pr", "list"], stderr="boom"
    )
    with patch("poll.subprocess.run", side_effect=error):
        try:
            run_gh(["pr", "list"])
            assert False, "expected GhError"
        except GhError as exc:
            assert "boom" in str(exc)


def test_discover_prs_builds_search_command_and_parses_json():
    sample_prs = [
        {
            "repository": {"nameWithOwner": "beeware/briefcase"},
            "number": 123,
            "title": "Bump foo from 1.0.0 to 1.0.1",
            "url": "https://github.com/beeware/briefcase/pull/123",
            "body": "release notes...",
            "createdAt": "2026-09-20T22:00:00Z",
        }
    ]
    with patch("poll.run_gh", return_value=json.dumps(sample_prs)) as mock_run_gh:
        result = discover_prs(
            orgs=["beeware", "dmgbuild"], since_iso="2026-09-20T00:00:00Z"
        )

    assert result == sample_prs
    args = mock_run_gh.call_args[0][0]
    assert args[0:2] == ["search", "prs"]
    assert "--app" in args and "dependabot" in args
    assert "--owner" in args
    assert "beeware" in args and "dmgbuild" in args
    assert "--state" in args and "open" in args
    assert any("2026-09-20" in a for a in args if isinstance(a, str))


def test_build_pr_record_major_bump():
    raw = {
        "repository": {"nameWithOwner": "beeware/toga"},
        "number": 88,
        "title": "Bump quux from 1.0.0 to 2.0.0",
        "url": "https://github.com/beeware/toga/pull/88",
        "body": "release notes",
        "createdAt": "2026-09-20T22:00:00Z",
    }
    record = build_pr_record(raw)
    assert record["repo"] == "beeware/toga"
    assert record["number"] == 88
    assert record["dependency"] == "quux"
    assert record["old_version"] == "1.0.0"
    assert record["new_version"] == "2.0.0"
    assert record["is_major"] is True
    assert record["restart_count"] == 0
    assert record["status"] == "pending"
    assert record["approved"] is False
    assert record["resolved"] is False


def test_build_pr_record_minor_bump():
    raw = {
        "repository": {"nameWithOwner": "beeware/briefcase"},
        "number": 123,
        "title": "Bump foo from 1.2.3 to 1.3.0",
        "url": "https://github.com/beeware/briefcase/pull/123",
        "body": "",
        "createdAt": "2026-09-20T22:00:00Z",
    }
    record = build_pr_record(raw)
    assert record["is_major"] is False


def test_build_pr_record_group_update_title_treated_as_major():
    raw = {
        "repository": {"nameWithOwner": "beeware/briefcase"},
        "number": 124,
        "title": "Bump the pip group with 3 updates",
        "url": "https://github.com/beeware/briefcase/pull/124",
        "body": "",
        "createdAt": "2026-09-20T22:00:00Z",
    }
    record = build_pr_record(raw)
    assert record["dependency"] is None
    assert record["is_major"] is True  # unparseable -> conservative


def test_init_state_writes_and_returns_state(tmp_path):
    state_file = str(tmp_path / "state.json")
    sample_prs = [
        {
            "repository": {"nameWithOwner": "beeware/briefcase"},
            "number": 123,
            "title": "Bump foo from 1.0.0 to 1.0.1",
            "url": "https://github.com/beeware/briefcase/pull/123",
            "body": "",
            "createdAt": "2026-09-20T22:00:00Z",
        }
    ]
    with patch("poll.discover_prs", return_value=sample_prs):
        state = init_state(
            orgs=["beeware", "dmgbuild"], hours=24, state_file=state_file
        )

    assert state["orgs"] == ["beeware", "dmgbuild"]
    assert len(state["prs"]) == 1
    assert state["prs"][0]["number"] == 123
    assert os.path.exists(state_file)

    reloaded = load_state(state_file)
    assert reloaded == state


@pytest.mark.parametrize(
    "commit_message,is_major",
    [
        # Only minor and patch bumps (one with a "v"-prefixed old version).
        (
            "Updates `coverage` from 7.17.4 to 7.18.0\n"
            "Updates `https://github.com/rvben/rumdl-pre-commit` from v0.3.5 to 0.3.10\n"
            "---\nupdated-dependencies:\n"
            "- dependency-name: coverage\n"
            "- dependency-name: https://github.com/rvben/rumdl-pre-commit\n",
            False,
        ),
        # One major bump makes the whole group major.
        (
            "Updates `coverage` from 7.17.4 to 7.18.0\n"
            "Updates `pillow` from 12.0.0 to 13.0.0\n"
            "---\nupdated-dependencies:\n"
            "- dependency-name: coverage\n"
            "- dependency-name: pillow\n",
            True,
        ),
        # A dependency without a "from X to Y" line can't be classified.
        (
            "Updates `coverage` from 7.17.4 to 7.18.0\n"
            "Updates the requirements on [foo](https://example.com) to permit the latest version.\n"
            "---\nupdated-dependencies:\n"
            "- dependency-name: coverage\n"
            "- dependency-name: foo\n",
            True,
        ),
    ],
)
def test_init_state_classifies_group_update_from_commit_message(
    tmp_path, commit_message, is_major
):
    group_pr = {
        "repository": {"nameWithOwner": "beeware/toga"},
        "number": 4941,
        "title": 'Bump the "dependencies" group with 2 updates across multiple ecosystems',
        "url": "https://github.com/beeware/toga/pull/4941",
        "body": "",
        "createdAt": "2026-12-06T00:00:00Z",
    }
    with (
        patch("poll.discover_prs", return_value=[group_pr]),
        patch("poll.fetch_commit_messages", return_value=commit_message) as mock_fetch,
    ):
        state = init_state(
            orgs=["beeware"], hours=24, state_file=str(tmp_path / "state.json")
        )
    mock_fetch.assert_called_once_with("beeware/toga", 4941)
    assert state["prs"][0]["is_major"] is is_major


def test_save_state_then_load_state_roundtrip(tmp_path):
    state_file = str(tmp_path / "state.json")
    state = {"generated_at": "2026-09-21T00:00:00Z", "orgs": ["beeware"], "prs": []}
    save_state(state_file, state)
    assert load_state(state_file) == state


def test_fetch_pr_checks_calls_gh_and_parses_json():
    sample_checks = [
        {
            "name": "build",
            "state": "SUCCESS",
            "bucket": "pass",
            "link": "https://github.com/beeware/briefcase/actions/runs/111/job/222",
            "workflow": "CI",
        }
    ]
    with patch("poll.run_gh", return_value=json.dumps(sample_checks)) as mock_run_gh:
        result = fetch_pr_checks("beeware/briefcase", 123)
    assert result == sample_checks
    args = mock_run_gh.call_args[0][0]
    assert args[0:2] == ["pr", "checks"]
    assert "123" in args
    assert "--repo" in args and "beeware/briefcase" in args


def test_classify_checks_all_passing():
    checks = [{"bucket": "pass"}, {"bucket": "pass"}]
    assert classify_checks(checks) == "passing"


def test_classify_checks_one_failed():
    checks = [
        {"bucket": "pass"},
        {"bucket": "fail", "link": "https://github.com/o/r/actions/runs/1/job/2"},
    ]
    assert classify_checks(checks) == "failed"


def test_classify_checks_one_pending():
    checks = [{"bucket": "pass"}, {"bucket": "pending"}]
    assert classify_checks(checks) == "pending"


def test_classify_checks_failed_takes_priority_over_pending():
    checks = [
        {"bucket": "pending"},
        {"bucket": "fail", "link": "https://github.com/o/r/actions/runs/1/job/2"},
    ]
    assert classify_checks(checks) == "failed"


def test_classify_checks_skipping_counts_as_passing():
    checks = [{"bucket": "pass"}, {"bucket": "skipping"}]
    assert classify_checks(checks) == "passing"


def test_classify_checks_empty_list():
    assert classify_checks([]) == "no_checks"


def test_failed_run_urls_returns_unique_links_for_failed_checks():
    checks = [
        {"bucket": "fail", "link": "https://github.com/o/r/actions/runs/1/job/10"},
        {"bucket": "fail", "link": "https://github.com/o/r/actions/runs/1/job/11"},
        {"bucket": "pass", "link": "https://github.com/o/r/actions/runs/2/job/20"},
    ]
    assert failed_run_urls(checks) == ["https://github.com/o/r/actions/runs/1/job/10"]


def test_run_id_from_link_extracts_id():
    link = "https://github.com/o/r/actions/runs/98765/job/222"
    assert run_id_from_link(link) == "98765"


def test_run_id_from_link_returns_none_for_unmatched():
    assert run_id_from_link("not a url") is None


def test_rerun_failed_run_calls_gh_run_rerun_with_extracted_id():
    link = "https://github.com/beeware/briefcase/actions/runs/555/job/999"
    with patch("poll.run_gh", return_value="") as mock_run_gh:
        rerun_failed_run("beeware/briefcase", link)
    args = mock_run_gh.call_args[0][0]
    assert args == ["run", "rerun", "555", "--repo", "beeware/briefcase", "--failed"]


def test_rerun_failed_run_raises_on_unparseable_link():
    with patch("poll.run_gh") as mock_run_gh:
        try:
            rerun_failed_run("beeware/briefcase", "not-a-valid-link")
            assert False, "expected GhError"
        except GhError:
            pass
    mock_run_gh.assert_not_called()


def _reviews_json(*reviews):
    return json.dumps(
        {"reviews": [{"author": {"login": u}, "state": s} for u, s in reviews]}
    )


def test_already_approved_by_me_true_when_my_latest_review_is_approval():
    from poll import already_approved_by_me

    with (
        patch("poll.current_user", return_value="me"),
        patch("poll.run_gh", return_value=_reviews_json(("me", "APPROVED"))),
    ):
        assert already_approved_by_me("o/r", 1) is True


def test_already_approved_by_me_ignores_other_users():
    from poll import already_approved_by_me

    with (
        patch("poll.current_user", return_value="me"),
        patch("poll.run_gh", return_value=_reviews_json(("someone", "APPROVED"))),
    ):
        assert already_approved_by_me("o/r", 1) is False


def test_already_approved_by_me_false_when_approval_was_dismissed():
    from poll import already_approved_by_me

    with (
        patch("poll.current_user", return_value="me"),
        patch(
            "poll.run_gh",
            return_value=_reviews_json(("me", "APPROVED"), ("me", "DISMISSED")),
        ),
    ):
        assert already_approved_by_me("o/r", 1) is False


def test_already_approved_by_me_comment_does_not_cancel_approval():
    from poll import already_approved_by_me

    with (
        patch("poll.current_user", return_value="me"),
        patch(
            "poll.run_gh",
            return_value=_reviews_json(("me", "APPROVED"), ("me", "COMMENTED")),
        ),
    ):
        assert already_approved_by_me("o/r", 1) is True


def test_poll_once_does_not_reapprove_pr_already_approved_on_github(tmp_path):
    # Simulates a restart: local state says not approved, but GitHub has our approval.
    state_file = str(tmp_path / "state.json")
    state = {
        "generated_at": "x",
        "orgs": ["beeware"],
        "prs": [_base_record(approved=False)],
    }
    with (
        patch("poll.check_pr_still_open", return_value=True),
        patch("poll.fetch_pr_checks", return_value=[{"bucket": "pass"}]),
        patch("poll.already_approved_by_me", return_value=True),
        patch("poll.approve_pr") as mock_approve,
    ):
        result = poll_once(state, state_file)
    mock_approve.assert_not_called()
    assert result["prs"][0]["approved"] is True
    assert result["prs"][0]["resolved"] is True


def test_approve_pr_calls_gh_pr_review_approve():
    with patch("poll.run_gh", return_value="") as mock_run_gh:
        approve_pr("beeware/briefcase", 123)
    args = mock_run_gh.call_args[0][0]
    assert args == ["pr", "review", "123", "--repo", "beeware/briefcase", "--approve"]


def test_check_pr_still_open_true_when_state_open():
    with patch("poll.run_gh", return_value=json.dumps({"state": "OPEN"})):
        assert check_pr_still_open("beeware/briefcase", 123) is True


def test_check_pr_still_open_false_when_state_closed():
    with patch("poll.run_gh", return_value=json.dumps({"state": "MERGED"})):
        assert check_pr_still_open("beeware/briefcase", 123) is False


def _base_record(**overrides):
    record = {
        "repo": "beeware/briefcase",
        "number": 100,
        "title": "Bump foo from 1.0.0 to 1.0.1",
        "url": "https://github.com/beeware/briefcase/pull/100",
        "body": "",
        "dependency": "foo",
        "old_version": "1.0.0",
        "new_version": "1.0.1",
        "is_major": False,
        "restart_count": 0,
        "status": "pending",
        "approved": False,
        "resolved": False,
        "externally_resolved": False,
        "externally_resolved_note": None,
        "last_error": None,
    }
    record.update(overrides)
    return record


def test_poll_once_marks_externally_resolved_when_pr_closed(tmp_path):
    state_file = str(tmp_path / "state.json")
    state = {"generated_at": "x", "orgs": ["beeware"], "prs": [_base_record()]}
    with patch("poll.check_pr_still_open", return_value=False):
        result = poll_once(state, state_file)
    record = result["prs"][0]
    assert record["externally_resolved"] is True
    assert record["resolved"] is True
    assert record["status"] == "externally_resolved"


def test_poll_once_approves_minor_bump_on_passing_ci(tmp_path):
    state_file = str(tmp_path / "state.json")
    state = {
        "generated_at": "x",
        "orgs": ["beeware"],
        "prs": [_base_record(is_major=False)],
    }
    with (
        patch("poll.check_pr_still_open", return_value=True),
        patch("poll.fetch_pr_checks", return_value=[{"bucket": "pass"}]),
        patch("poll.approve_pr") as mock_approve,
    ):
        result = poll_once(state, state_file)
    record = result["prs"][0]
    assert record["status"] == "passing"
    assert record["approved"] is True
    assert record["resolved"] is True
    mock_approve.assert_called_once_with("beeware/briefcase", 100)


def test_poll_once_does_not_approve_major_bump_on_passing_ci(tmp_path):
    state_file = str(tmp_path / "state.json")
    state = {
        "generated_at": "x",
        "orgs": ["beeware"],
        "prs": [_base_record(is_major=True)],
    }
    with (
        patch("poll.check_pr_still_open", return_value=True),
        patch("poll.fetch_pr_checks", return_value=[{"bucket": "pass"}]),
        patch("poll.approve_pr") as mock_approve,
    ):
        result = poll_once(state, state_file)
    record = result["prs"][0]
    assert record["status"] == "passing"
    assert record["approved"] is False
    # Awaiting manual approval is transient: keep polling for the approval.
    assert record["resolved"] is False
    mock_approve.assert_not_called()


def test_poll_once_marks_pending_on_pending_checks(tmp_path):
    state_file = str(tmp_path / "state.json")
    state = {"generated_at": "x", "orgs": ["beeware"], "prs": [_base_record()]}
    with (
        patch("poll.check_pr_still_open", return_value=True),
        patch("poll.fetch_pr_checks", return_value=[{"bucket": "pending"}]),
    ):
        result = poll_once(state, state_file)
    record = result["prs"][0]
    assert record["status"] == "pending"
    assert record["resolved"] is False


def test_poll_once_reruns_failed_checks_and_increments_restart_count(tmp_path):
    state_file = str(tmp_path / "state.json")
    state = {
        "generated_at": "x",
        "orgs": ["beeware"],
        "prs": [_base_record(restart_count=0)],
    }
    failed_checks = [
        {
            "bucket": "fail",
            "link": "https://github.com/beeware/briefcase/actions/runs/1/job/2",
        }
    ]
    with (
        patch("poll.check_pr_still_open", return_value=True),
        patch("poll.fetch_pr_checks", return_value=failed_checks),
        patch("poll.rerun_failed_run") as mock_rerun,
    ):
        result = poll_once(state, state_file)
    record = result["prs"][0]
    assert record["status"] == "retrying"
    assert record["restart_count"] == 1
    assert record["resolved"] is False
    mock_rerun.assert_called_once_with(
        "beeware/briefcase", "https://github.com/beeware/briefcase/actions/runs/1/job/2"
    )


def test_poll_once_marks_failed_limit_reached_after_two_restarts(tmp_path):
    state_file = str(tmp_path / "state.json")
    state = {
        "generated_at": "x",
        "orgs": ["beeware"],
        "prs": [_base_record(restart_count=2)],
    }
    failed_checks = [
        {
            "bucket": "fail",
            "link": "https://github.com/beeware/briefcase/actions/runs/1/job/2",
        }
    ]
    with (
        patch("poll.check_pr_still_open", return_value=True),
        patch("poll.fetch_pr_checks", return_value=failed_checks),
        patch("poll.rerun_failed_run") as mock_rerun,
    ):
        result = poll_once(state, state_file)
    record = result["prs"][0]
    assert record["status"] == "failed_limit_reached"
    assert record["restart_count"] == 2
    assert record["resolved"] is False  # transient: re-checked every pass
    mock_rerun.assert_not_called()


def test_poll_once_skips_already_resolved_records(tmp_path):
    state_file = str(tmp_path / "state.json")
    resolved_record = _base_record(resolved=True, status="passing", approved=True)
    state = {"generated_at": "x", "orgs": ["beeware"], "prs": [resolved_record]}
    with (
        patch("poll.check_pr_still_open") as mock_open,
        patch("poll.fetch_pr_checks") as mock_checks,
    ):
        poll_once(state, state_file)
    mock_open.assert_not_called()
    mock_checks.assert_not_called()


def test_poll_once_saves_state_to_file(tmp_path):
    state_file = str(tmp_path / "state.json")
    state = {"generated_at": "x", "orgs": ["beeware"], "prs": [_base_record()]}
    with (
        patch("poll.check_pr_still_open", return_value=True),
        patch("poll.fetch_pr_checks", return_value=[{"bucket": "pass"}]),
        patch("poll.approve_pr"),
    ):
        poll_once(state, state_file)
    assert os.path.exists(state_file)
    reloaded = load_state(state_file)
    assert reloaded["prs"][0]["status"] == "passing"


def test_poll_once_isolates_gh_error_and_still_saves_state(tmp_path):
    state_file = str(tmp_path / "state.json")
    record = _base_record(status="pending", resolved=False)
    state = {"generated_at": "x", "orgs": ["beeware"], "prs": [record]}
    with (
        patch("poll.check_pr_still_open", return_value=True),
        patch("poll.fetch_pr_checks", side_effect=GhError("boom")),
    ):
        result = poll_once(state, state_file)
    updated = result["prs"][0]
    assert updated["last_error"] == "boom"
    assert updated["status"] == "pending"
    assert updated["resolved"] is False
    assert os.path.exists(state_file)


def test_poll_once_clears_last_error_on_successful_pass(tmp_path):
    state_file = str(tmp_path / "state.json")
    record = _base_record(last_error="boom")
    state = {"generated_at": "x", "orgs": ["beeware"], "prs": [record]}
    with (
        patch("poll.check_pr_still_open", return_value=True),
        patch("poll.fetch_pr_checks", return_value=[{"bucket": "pass"}]),
        patch("poll.approve_pr"),
    ):
        result = poll_once(state, state_file)
    updated = result["prs"][0]
    assert updated["last_error"] is None


def test_poll_once_continues_processing_later_records_after_earlier_gh_error(tmp_path):
    state_file = str(tmp_path / "state.json")
    failing_record = _base_record(number=100)
    ok_record = _base_record(number=101, is_major=False)
    state = {
        "generated_at": "x",
        "orgs": ["beeware"],
        "prs": [failing_record, ok_record],
    }

    def fake_fetch_pr_checks(repo, number):
        if number == 100:
            raise GhError("boom")
        return [{"bucket": "pass"}]

    with (
        patch("poll.check_pr_still_open", return_value=True),
        patch("poll.fetch_pr_checks", side_effect=fake_fetch_pr_checks),
        patch("poll.approve_pr") as mock_approve,
    ):
        result = poll_once(state, state_file)

    first, second = result["prs"]
    assert first["last_error"] == "boom"
    assert first["status"] == "pending"
    assert first["resolved"] is False

    assert second["last_error"] is None
    assert second["status"] == "passing"
    assert second["approved"] is True
    assert second["resolved"] is True
    mock_approve.assert_called_once_with("beeware/briefcase", 101)


def test_poll_once_isolates_json_decode_error_and_still_saves_state(tmp_path):
    state_file = str(tmp_path / "state.json")
    record = _base_record(status="pending", resolved=False)
    state = {"generated_at": "x", "orgs": ["beeware"], "prs": [record]}
    with (
        patch("poll.check_pr_still_open", return_value=True),
        patch(
            "poll.fetch_pr_checks",
            side_effect=json.JSONDecodeError("Expecting value", "bad json", 0),
        ),
    ):
        result = poll_once(state, state_file)
    updated = result["prs"][0]
    assert updated["last_error"]
    assert isinstance(updated["last_error"], str)
    assert updated["resolved"] is False
    assert os.path.exists(state_file)


def test_main_init_prints_state_json(tmp_path, capsys):
    state_file = str(tmp_path / "state.json")
    sample_prs = [
        {
            "repository": {"nameWithOwner": "beeware/briefcase"},
            "number": 123,
            "title": "Bump foo from 1.0.0 to 1.0.1",
            "url": "https://github.com/beeware/briefcase/pull/123",
            "body": "",
            "createdAt": "2026-09-20T22:00:00Z",
        }
    ]
    with patch("poll.discover_prs", return_value=sample_prs):
        main(["--init", "--json", "--state-file", state_file])
    captured = capsys.readouterr()
    printed = json.loads(captured.out)
    assert printed["prs"][0]["number"] == 123
    assert os.path.exists(state_file)


def test_main_poll_loads_state_polls_and_prints_json(tmp_path, capsys):
    state_file = str(tmp_path / "state.json")
    initial_state = {
        "generated_at": "x",
        "orgs": ["beeware"],
        "prs": [_base_record()],
    }
    save_state(state_file, initial_state)

    with (
        patch("poll.check_pr_still_open", return_value=True),
        patch("poll.fetch_pr_checks", return_value=[{"bucket": "pass"}]),
        patch("poll.approve_pr"),
    ):
        main(["--poll", "--json", "--state-file", state_file])

    captured = capsys.readouterr()
    printed = json.loads(captured.out)
    assert printed["prs"][0]["status"] == "passing"


def test_main_defaults_orgs_to_beeware_and_dmgbuild(tmp_path, capsys):
    state_file = str(tmp_path / "state.json")
    with patch("poll.discover_prs", return_value=[]) as mock_discover:
        main(["--init", "--state-file", state_file])
    _, kwargs = mock_discover.call_args
    # discover_prs called positionally in init_state as discover_prs(orgs=..., since_iso=...)
    called_orgs = (
        mock_discover.call_args.kwargs.get("orgs") or mock_discover.call_args.args[0]
    )
    assert called_orgs == ["beeware", "dmgbuild"]


def test_main_requires_init_or_poll(tmp_path):
    with pytest.raises(SystemExit):
        main(["--state-file", str(tmp_path / "state.json")])


def test_main_init_exits_cleanly_on_gh_error(tmp_path):
    state_file = str(tmp_path / "state.json")
    with patch("poll.discover_prs", side_effect=GhError("boom")):
        with pytest.raises(SystemExit) as exc_info:
            main(["--init", "--state-file", state_file])
    assert "boom" in str(exc_info.value)


def test_main_init_exits_cleanly_on_json_decode_error(tmp_path):
    state_file = str(tmp_path / "state.json")
    with patch("poll.discover_prs", side_effect=json.JSONDecodeError("msg", "doc", 0)):
        with pytest.raises(SystemExit) as exc_info:
            main(["--init", "--state-file", state_file])
    assert str(exc_info.value)


# --- pre-commit failures are not retried --------------------------------


def test_is_precommit_check_matches_name():
    assert is_precommit_check(
        {"name": "Pre-commit checks / Pre-commit Checks", "workflow": "CI"}
    )


def test_is_precommit_check_matches_workflow():
    assert is_precommit_check({"name": "lint", "workflow": "pre-commit"})


def test_is_precommit_check_matches_precommit_ci():
    assert is_precommit_check({"name": "pre-commit.ci - pr", "workflow": ""})


def test_is_precommit_check_false_for_other_checks():
    assert not is_precommit_check(
        {"name": "Test core (ubuntu, 3.12)", "workflow": "CI"}
    )


def test_classify_checks_precommit_failure():
    checks = [
        {"bucket": "pass", "name": "build", "workflow": "CI"},
        {
            "bucket": "fail",
            "name": "Pre-commit checks / Pre-commit Checks",
            "workflow": "CI",
        },
    ]
    assert classify_checks(checks) == "failed_precommit"


def test_classify_checks_precommit_failure_wins_over_other_failures():
    # A pre-commit failure is deterministic; rerunning other flaky jobs
    # can't make the PR green, so don't spend restarts on it.
    checks = [
        {"bucket": "fail", "name": "Test core", "workflow": "CI"},
        {
            "bucket": "fail",
            "name": "Pre-commit checks / Pre-commit Checks",
            "workflow": "CI",
        },
    ]
    assert classify_checks(checks) == "failed_precommit"


def test_poll_once_does_not_rerun_precommit_failure(tmp_path):
    state_file = str(tmp_path / "state.json")
    state = {
        "generated_at": "x",
        "orgs": ["beeware"],
        "prs": [_base_record(restart_count=0)],
    }
    failed_checks = [
        {
            "bucket": "fail",
            "name": "Pre-commit checks / Pre-commit Checks",
            "workflow": "CI",
            "link": "https://github.com/beeware/briefcase/actions/runs/1/job/2",
        }
    ]
    with (
        patch("poll.check_pr_still_open", return_value=True),
        patch("poll.fetch_pr_checks", return_value=failed_checks),
        patch("poll.rerun_failed_run") as mock_rerun,
        patch("poll.approve_pr") as mock_approve,
    ):
        result = poll_once(state, state_file)
    record = result["prs"][0]
    assert record["status"] == "failed_precommit"
    assert record["restart_count"] == 0
    assert record["resolved"] is False  # transient: re-checked every pass
    assert record["restarted_this_pass"] is False
    mock_rerun.assert_not_called()
    mock_approve.assert_not_called()


def test_poll_once_does_not_rerun_non_actions_failure(tmp_path):
    # `gh run rerun` can only restart GitHub Actions runs, not e.g. a
    # Read the Docs build.
    state_file = str(tmp_path / "state.json")
    state = {"generated_at": "x", "orgs": ["beeware"], "prs": [_base_record()]}
    failed_checks = [
        {
            "bucket": "fail",
            "name": "docs/readthedocs.org:beeware-docs-tools",
            "workflow": "",
            "link": "https://app.readthedocs.org/projects/beeware-docs-tools/builds/1/",
        }
    ]
    with (
        patch("poll.check_pr_still_open", return_value=True),
        patch("poll.fetch_pr_checks", return_value=failed_checks),
        patch("poll.rerun_failed_run") as mock_rerun,
    ):
        result = poll_once(state, state_file)
    record = result["prs"][0]
    assert record["status"] == "failed_external"
    assert record["last_error"] is None
    mock_rerun.assert_not_called()


# --- restarted_this_pass tracking ---------------------------------------


def test_poll_once_sets_restarted_this_pass_on_rerun(tmp_path):
    state_file = str(tmp_path / "state.json")
    state = {"generated_at": "x", "orgs": ["beeware"], "prs": [_base_record()]}
    failed = [
        {
            "bucket": "fail",
            "name": "Test",
            "workflow": "CI",
            "link": "https://github.com/beeware/briefcase/actions/runs/1/job/2",
        }
    ]
    with (
        patch("poll.check_pr_still_open", return_value=True),
        patch("poll.fetch_pr_checks", return_value=failed),
        patch("poll.rerun_failed_run"),
    ):
        result = poll_once(state, state_file)
    assert result["prs"][0]["restarted_this_pass"] is True


def test_poll_once_clears_restarted_this_pass_on_next_poll(tmp_path):
    state_file = str(tmp_path / "state.json")
    record = _base_record(status="retrying", restart_count=1, restarted_this_pass=True)
    state = {"generated_at": "x", "orgs": ["beeware"], "prs": [record]}
    with (
        patch("poll.check_pr_still_open", return_value=True),
        patch("poll.fetch_pr_checks", return_value=[{"bucket": "pending"}]),
    ):
        result = poll_once(state, state_file)
    assert result["prs"][0]["restarted_this_pass"] is False


# --- report rendering ---------------------------------------------------


def _report_state():
    return {
        "generated_at": "x",
        "orgs": ["beeware"],
        "prs": [
            _base_record(
                repo="beeware/toga",
                number=2,
                title="Bump b from 1.0 to 1.1",
                url="https://github.com/beeware/toga/pull/2",
                status="passing",
                approved=True,
                resolved=True,
            ),
            _base_record(
                repo="beeware/toga",
                number=1,
                title="Bump a from 1.0 to 1.1",
                url="https://github.com/beeware/toga/pull/1",
                status="retrying",
                restart_count=1,
                restarted_this_pass=True,
            ),
            _base_record(
                repo="beeware/briefcase",
                number=5,
                title="Bump ruff-pre-commit",
                url="https://github.com/beeware/briefcase/pull/5",
                status="failed_precommit",
                resolved=True,
            ),
            _base_record(
                repo="beeware/briefcase",
                number=6,
                title="Bump pillow from 12.0 to 13.0",
                url="https://github.com/beeware/briefcase/pull/6",
                dependency="pillow",
                old_version="12.0",
                new_version="13.0",
                is_major=True,
                status="passing",
                resolved=True,
            ),
            _base_record(
                repo="beeware/briefcase",
                number=7,
                title="Bump x",
                url="https://github.com/beeware/briefcase/pull/7",
                status="pending",
                last_error="gh exploded",
            ),
            _base_record(
                repo="beeware/briefcase",
                number=8,
                title="Bump y",
                url="https://github.com/beeware/briefcase/pull/8",
                status="externally_resolved",
                resolved=True,
                externally_resolved=True,
            ),
        ],
    }


def test_render_report_header_and_counts():
    report = render_report(_report_state(), now="2026-10-25T21:00:00Z")
    assert report.startswith("## Dependabot CI Status — 2026-10-25T21:00:00Z")
    assert (
        "Approved: 1   Awaiting manual approval: 1   Pending: 1   Retrying: 1   "
        "Gave up: 1 (restart limit: 0, pre-commit: 1, non-Actions: 0, gh errors: 0)   "
        "Restarted this pass: 1"
    ) in report


def test_render_report_groups_and_sorts_projects():
    report = render_report(_report_state(), now="t")
    briefcase = report.index(
        "- [beeware/briefcase](https://github.com/beeware/briefcase/pulls?q=is:pr+is:open+author:app/dependabot)"
    )
    toga = report.index("- [beeware/toga](")
    assert briefcase < toga
    pr1 = report.index(
        "[#1 Bump a from 1.0 to 1.1](https://github.com/beeware/toga/pull/1) — retrying (1/2)"
    )
    pr2 = report.index(
        "[#2 Bump b from 1.0 to 1.1](https://github.com/beeware/toga/pull/2) — passing (approved)"
    )
    assert pr1 < pr2


def test_render_report_status_labels():
    report = render_report(_report_state(), now="t")
    assert "— gave up (pre-commit failed, needs manual fix)" in report
    assert "— passing (major bump, needs manual approval)" in report


def test_render_report_externally_resolved_not_in_tracked():
    report = render_report(_report_state(), now="t")
    tracked = report.split("### Tracked projects")[1].split("###")[0]
    assert "#8" not in tracked
    assert "### Externally resolved (no longer tracked)" in report
    assert (
        "- [beeware/briefcase#8](https://github.com/beeware/briefcase/pull/8)"
        " — closed or merged outside this skill"
    ) in report


def test_render_report_major_bump_section_marks_missing_analysis():
    report = render_report(_report_state(), now="t")
    assert "### Major version bumps — passed CI, needs manual approval" in report
    assert (
        "- [beeware/briefcase#6](https://github.com/beeware/briefcase/pull/6)"
        " — pillow 12.0 → 13.0"
    ) in report
    assert "ANALYSIS PENDING" in report


def test_render_report_major_bump_section_uses_stored_analysis():
    state = _report_state()
    state["prs"][3]["analysis"] = "Drops Python 3.10. Nothing else stands out."
    report = render_report(state, now="t")
    assert "Drops Python 3.10. Nothing else stands out." in report
    assert "ANALYSIS PENDING" not in report


def test_render_report_precommit_in_gave_up_section():
    report = render_report(_report_state(), now="t")
    section = report.split("### Gave up — needs manual intervention")[1].split("###")[0]
    assert (
        "- [beeware/briefcase#5](https://github.com/beeware/briefcase/pull/5)"
        in section
    )


def test_render_report_errors_section():
    report = render_report(_report_state(), now="t")
    assert "### Errors (gh CLI failures — will retry next cycle)" in report
    assert (
        "- [beeware/briefcase#7](https://github.com/beeware/briefcase/pull/7)"
        " — gh exploded"
    ) in report


def test_render_report_omits_empty_sections():
    state = {
        "generated_at": "x",
        "orgs": ["beeware"],
        "prs": [_base_record(status="pending")],
    }
    report = render_report(state, now="t")
    assert "### Major version bumps" not in report
    assert "### Externally resolved" not in report
    assert "### Errors" not in report
    assert "### Gave up" not in report


def test_render_report_does_not_include_pr_bodies():
    state = _report_state()
    state["prs"][0]["body"] = "SECRET-BODY-TEXT"
    assert "SECRET-BODY-TEXT" not in render_report(state, now="t")


# --- CLI: report is the default output ----------------------------------


def test_main_poll_prints_markdown_report_by_default(tmp_path, capsys):
    state_file = str(tmp_path / "state.json")
    save_state(
        state_file, {"generated_at": "x", "orgs": ["beeware"], "prs": [_base_record()]}
    )
    with (
        patch("poll.check_pr_still_open", return_value=True),
        patch("poll.fetch_pr_checks", return_value=[{"bucket": "pass"}]),
        patch("poll.approve_pr"),
    ):
        main(["--poll", "--state-file", state_file])
    out = capsys.readouterr().out
    assert out.startswith("## Dependabot CI Status — ")


def test_main_json_flag_prints_state(tmp_path, capsys):
    state_file = str(tmp_path / "state.json")
    save_state(
        state_file, {"generated_at": "x", "orgs": ["beeware"], "prs": [_base_record()]}
    )
    main(["--report", "--json", "--state-file", state_file])
    assert json.loads(capsys.readouterr().out)["prs"][0]["number"] == 100


def test_main_report_mode_prints_agent_reminder_on_stderr(tmp_path, capsys):
    state_file = str(tmp_path / "state.json")
    save_state(
        state_file, {"generated_at": "x", "orgs": ["beeware"], "prs": [_base_record()]}
    )
    main(["--report", "--state-file", state_file])
    captured = capsys.readouterr()
    assert "AGENT INSTRUCTION" not in captured.out
    assert "AGENT INSTRUCTION" in captured.err
    assert "verbatim" in captured.err


def test_main_json_mode_has_no_reminder(tmp_path, capsys):
    state_file = str(tmp_path / "state.json")
    save_state(
        state_file, {"generated_at": "x", "orgs": ["beeware"], "prs": [_base_record()]}
    )
    main(["--report", "--json", "--state-file", state_file])
    assert "AGENT INSTRUCTION" not in capsys.readouterr().err


def test_main_poll_wait_sleeps_before_polling(tmp_path, capsys):
    state_file = str(tmp_path / "state.json")
    save_state(
        state_file, {"generated_at": "x", "orgs": ["beeware"], "prs": [_base_record()]}
    )
    order = []
    with (
        patch("poll.time.sleep", side_effect=lambda s: order.append(("sleep", s))),
        patch(
            "poll.poll_once", side_effect=lambda st, f: order.append(("poll",)) or st
        ),
    ):
        main(["--poll", "--wait", "600", "--state-file", state_file])
    assert order == [("sleep", 600), ("poll",)]


def test_main_report_timestamp_taken_after_wait(tmp_path, capsys):
    import datetime as dt

    state_file = str(tmp_path / "state.json")
    save_state(
        state_file, {"generated_at": "x", "orgs": ["beeware"], "prs": [_base_record()]}
    )
    clock = {"now": dt.datetime(2026, 10, 25, 23, 7, 50, tzinfo=dt.timezone.utc)}

    def fake_sleep(seconds):
        clock["now"] += dt.timedelta(seconds=seconds)

    with (
        patch("poll.time.sleep", side_effect=fake_sleep),
        patch("poll._utcnow", side_effect=lambda: clock["now"]),
        patch("poll.poll_once", side_effect=lambda st, f: st),
    ):
        main(["--poll", "--wait", "600", "--state-file", state_file])
    out = capsys.readouterr().out
    assert "## Dependabot CI Status — 2026-10-25 23:17:50 UTC" in out
    assert "Next poll at 23:27:50 UTC" in out


def test_main_wait_rejected_without_poll(tmp_path):
    with pytest.raises(SystemExit):
        main(["--report", "--wait", "600", "--state-file", str(tmp_path / "s.json")])


def test_main_report_does_not_poll(tmp_path, capsys):
    state_file = str(tmp_path / "state.json")
    save_state(
        state_file, {"generated_at": "x", "orgs": ["beeware"], "prs": [_base_record()]}
    )
    with patch("poll.poll_once") as mock_poll:
        main(["--report", "--state-file", state_file])
    mock_poll.assert_not_called()
    assert capsys.readouterr().out.startswith("## Dependabot CI Status — ")


def test_main_set_analysis_stores_text_and_prints_report(tmp_path, capsys):
    state_file = str(tmp_path / "state.json")
    record = _base_record(
        repo="beeware/toga", number=9, is_major=True, status="passing", resolved=True
    )
    save_state(state_file, {"generated_at": "x", "orgs": ["beeware"], "prs": [record]})
    main(
        [
            "--set-analysis",
            "beeware/toga#9",
            "--analysis",
            "Looks fine.",
            "--state-file",
            state_file,
        ]
    )
    assert load_state(state_file)["prs"][0]["analysis"] == "Looks fine."
    assert "Looks fine." in capsys.readouterr().out


# --- loop continuation: per-PR limits never end the whole loop ------------


def test_loop_continues_when_one_pr_hit_retry_limit_but_others_pending():
    state = {
        "prs": [
            _base_record(
                number=1, status="failed_limit_reached", resolved=True, restart_count=2
            ),
            _base_record(number=2, status="pending"),
        ]
    }
    assert loop_should_continue(state) is True


def test_loop_continues_while_any_pr_retrying():
    state = {"prs": [_base_record(status="retrying", restart_count=1)]}
    assert loop_should_continue(state) is True


def test_loop_stops_when_every_pr_approved_or_closed():
    state = {
        "prs": [
            _base_record(number=3, status="passing", approved=True, resolved=True),
            _base_record(number=4, status="externally_resolved", resolved=True),
        ]
    }
    assert loop_should_continue(state) is False


@pytest.mark.parametrize(
    "record",
    [
        _base_record(status="failed_limit_reached", restart_count=2),
        _base_record(status="failed_precommit"),
        _base_record(status="error_limit_reached"),
        _base_record(status="passing", is_major=True, approved=False),
    ],
)
def test_loop_continues_while_pr_needs_human(record):
    assert loop_should_continue({"prs": [record]}) is True


def test_report_says_continue_when_work_remains():
    state = {
        "prs": [
            _base_record(number=1, status="passing", approved=True, resolved=True),
            _base_record(number=2, status="pending"),
        ]
    }
    report = render_report(state, now="t")
    assert "**Loop status: CONTINUE** — 1 PR(s) still in progress." in report


def test_report_continue_line_includes_next_poll_time():
    import datetime as dt

    state = {"prs": [_base_record(status="pending")]}
    now = dt.datetime(2026, 10, 25, 22, 36, 53, tzinfo=dt.timezone.utc)
    report = render_report(state, now=now)
    assert report.startswith("## Dependabot CI Status — 2026-10-25 22:36:53 UTC")
    assert "Next poll at 22:46:53 UTC (in 10 minutes)." in report


def test_report_says_done_when_all_resolved():
    state = {"prs": [_base_record(status="passing", approved=True, resolved=True)]}
    assert "**Loop status: DONE** — every PR is resolved." in render_report(
        state, now="t"
    )


# --- persistent gh errors are a per-PR limit too --------------------------


def test_poll_once_counts_consecutive_errors(tmp_path):
    state_file = str(tmp_path / "state.json")
    state = {"generated_at": "x", "orgs": ["beeware"], "prs": [_base_record()]}
    with patch("poll.check_pr_still_open", side_effect=GhError("boom")):
        poll_once(state, state_file)
    assert state["prs"][0]["error_count"] == 1
    assert state["prs"][0]["resolved"] is False


def test_poll_once_resets_error_count_on_success(tmp_path):
    state_file = str(tmp_path / "state.json")
    state = {
        "generated_at": "x",
        "orgs": ["beeware"],
        "prs": [_base_record(error_count=2)],
    }
    with (
        patch("poll.check_pr_still_open", return_value=True),
        patch("poll.fetch_pr_checks", return_value=[{"bucket": "pending"}]),
    ):
        poll_once(state, state_file)
    assert state["prs"][0]["error_count"] == 0


def test_poll_once_gives_up_on_pr_after_max_consecutive_errors(tmp_path):
    state_file = str(tmp_path / "state.json")
    record = _base_record(number=1, error_count=MAX_CONSECUTIVE_ERRORS - 1)
    other = _base_record(number=2)
    state = {"generated_at": "x", "orgs": ["beeware"], "prs": [record, other]}

    def fake_open(repo, number):
        if number == 1:
            raise GhError("permission denied")
        return True

    with (
        patch("poll.check_pr_still_open", side_effect=fake_open),
        patch("poll.fetch_pr_checks", return_value=[{"bucket": "pending"}]),
    ):
        poll_once(state, state_file)
    first, second = state["prs"]
    assert first["status"] == "error_limit_reached"
    assert first["resolved"] is False  # transient: re-checked every pass
    assert first["last_error"] == "permission denied"
    # The other PR keeps being tracked, and the loop goes on.
    assert second["status"] == "pending"
    assert loop_should_continue(state) is True


def test_render_report_error_limit_label_and_count():
    state = {
        "prs": [
            _base_record(
                number=1,
                status="error_limit_reached",
                resolved=True,
                last_error="permission denied",
            ),
            _base_record(number=2, status="pending"),
        ]
    }
    report = render_report(state, now="t")
    assert "— gave up (gh errors, needs manual check)" in report
    assert (
        "Gave up: 1 (restart limit: 0, pre-commit: 0, non-Actions: 0, gh errors: 1)"
        in report
    )


def test_main_set_analysis_unknown_pr_exits(tmp_path):
    state_file = str(tmp_path / "state.json")
    save_state(
        state_file, {"generated_at": "x", "orgs": ["beeware"], "prs": [_base_record()]}
    )
    with pytest.raises(SystemExit) as exc_info:
        main(
            [
                "--set-analysis",
                "beeware/toga#999",
                "--analysis",
                "x",
                "--state-file",
                state_file,
            ]
        )
    assert "999" in str(exc_info.value)


# --- manual approval of major bumps ---------------------------------------


def test_has_manual_approval_true_for_any_reviewer_latest_approved():
    with patch("poll.run_gh", return_value=_reviews_json(("alice", "APPROVED"))):
        assert has_manual_approval("o/r", 1) is True


def test_has_manual_approval_false_with_no_reviews():
    with patch("poll.run_gh", return_value=_reviews_json()):
        assert has_manual_approval("o/r", 1) is False


def test_has_manual_approval_false_when_approval_dismissed():
    with patch(
        "poll.run_gh",
        return_value=_reviews_json(("alice", "APPROVED"), ("alice", "DISMISSED")),
    ):
        assert has_manual_approval("o/r", 1) is False


def test_has_manual_approval_true_if_one_reviewer_still_approves():
    with patch(
        "poll.run_gh",
        return_value=_reviews_json(
            ("alice", "APPROVED"), ("bob", "CHANGES_REQUESTED"), ("alice", "COMMENTED")
        ),
    ):
        assert has_manual_approval("o/r", 1) is True


def test_poll_once_marks_major_approved_when_manual_approval_given(tmp_path):
    state_file = str(tmp_path / "state.json")
    record = _base_record(is_major=True, status="passing", analysis="Fine.")
    state = {"generated_at": "x", "orgs": ["beeware"], "prs": [record]}
    with (
        patch("poll.check_pr_still_open", return_value=True),
        patch("poll.fetch_pr_checks", return_value=[{"bucket": "pass"}]),
        patch("poll.has_manual_approval", return_value=True),
        patch("poll.approve_pr") as mock_approve,
    ):
        result = poll_once(state, state_file)
    record = result["prs"][0]
    assert record["approved"] is True
    assert record["resolved"] is True
    mock_approve.assert_not_called()  # never auto-approve a major


def test_render_report_manually_approved_major_label_and_no_analysis():
    record = _base_record(
        number=6,
        is_major=True,
        status="passing",
        approved=True,
        resolved=True,
        analysis="SHOULD-NOT-APPEAR",
    )
    report = render_report({"prs": [record]}, now="t")
    assert "— passing (approved)" in report
    assert "### Major version bumps" not in report
    assert "SHOULD-NOT-APPEAR" not in report
    assert "ANALYSIS PENDING" not in report


# --- gave-up / failure states are transient -------------------------------


@pytest.mark.parametrize(
    "status,restart_count",
    [
        ("failed_limit_reached", 2),
        ("failed_precommit", 0),
        ("error_limit_reached", 0),
    ],
)
def test_poll_once_rechecks_transient_states(tmp_path, status, restart_count):
    state_file = str(tmp_path / "state.json")
    record = _base_record(
        status=status, restart_count=restart_count, error_count=MAX_CONSECUTIVE_ERRORS
    )
    state = {"generated_at": "x", "orgs": ["beeware"], "prs": [record]}
    with (
        patch("poll.check_pr_still_open", return_value=True) as mock_open,
        patch("poll.fetch_pr_checks", return_value=[{"bucket": "pass"}]),
        patch("poll.approve_pr") as mock_approve,
    ):
        result = poll_once(state, state_file)
    mock_open.assert_called_once()
    record = result["prs"][0]
    assert record["status"] == "passing"
    assert record["approved"] is True
    assert record["resolved"] is True
    mock_approve.assert_called_once()


@pytest.mark.parametrize(
    "status", ["failed_limit_reached", "failed_precommit", "failed_external"]
)
def test_poll_once_detects_manual_restart(tmp_path, status):
    state_file = str(tmp_path / "state.json")
    record = _base_record(status=status, restart_count=2)
    state = {"generated_at": "x", "orgs": ["beeware"], "prs": [record]}
    with (
        patch("poll.check_pr_still_open", return_value=True),
        patch("poll.fetch_pr_checks", return_value=[{"bucket": "pending"}]),
    ):
        result = poll_once(state, state_file)
    record = result["prs"][0]
    assert record["status"] == "pending"
    assert record["manually_restarted"] is True
    assert "pending (manually restarted)" in render_report(result, now="t")


def test_poll_once_does_not_auto_restart_after_manual_restart_fails_again(tmp_path):
    state_file = str(tmp_path / "state.json")
    record = _base_record(status="pending", restart_count=2, manually_restarted=True)
    state = {"generated_at": "x", "orgs": ["beeware"], "prs": [record]}
    failed = [
        {
            "bucket": "fail",
            "name": "Test",
            "workflow": "CI",
            "link": "https://github.com/beeware/briefcase/actions/runs/1/job/2",
        }
    ]
    with (
        patch("poll.check_pr_still_open", return_value=True),
        patch("poll.fetch_pr_checks", return_value=failed),
        patch("poll.rerun_failed_run") as mock_rerun,
    ):
        result = poll_once(state, state_file)
    assert result["prs"][0]["status"] == "failed_limit_reached"
    assert result["prs"][0]["manually_restarted"] is False
    mock_rerun.assert_not_called()


def test_poll_once_error_limit_stays_gave_up_while_errors_continue(tmp_path):
    state_file = str(tmp_path / "state.json")
    record = _base_record(
        status="error_limit_reached", error_count=MAX_CONSECUTIVE_ERRORS
    )
    state = {"generated_at": "x", "orgs": ["beeware"], "prs": [record]}
    with patch("poll.check_pr_still_open", side_effect=GhError("still broken")):
        result = poll_once(state, state_file)
    assert result["prs"][0]["status"] == "error_limit_reached"
    assert result["prs"][0]["resolved"] is False


def test_render_report_gave_up_section_lists_links():
    state = {
        "prs": [
            _base_record(
                number=1,
                url="https://github.com/beeware/briefcase/pull/1",
                status="failed_limit_reached",
                restart_count=2,
            ),
            _base_record(
                number=2,
                url="https://github.com/beeware/briefcase/pull/2",
                status="error_limit_reached",
                last_error="nope",
            ),
        ]
    }
    report = render_report(state, now="t")
    assert "### Gave up — needs manual intervention (re-checked every pass)" in report
    section = report.split("### Gave up")[1].split("###")[0]
    assert (
        "[beeware/briefcase#1](https://github.com/beeware/briefcase/pull/1)" in section
    )
    assert (
        "[beeware/briefcase#2](https://github.com/beeware/briefcase/pull/2)" in section
    )


# --- every PR reference is a link ----------------------------------------


def test_render_report_every_pr_reference_is_a_link():
    import re

    state = _report_state()
    state["prs"][3]["analysis"] = "ok"  # pillow major
    state["prs"].append(
        _base_record(
            repo="beeware/briefcase",
            number=9,
            url="https://github.com/beeware/briefcase/pull/9",
            status="error_limit_reached",
            last_error="x",
        )
    )
    report = render_report(state, now="t")
    # Any "owner/repo#N" mention must be inside a markdown link label.
    for match in re.finditer(r"[\w.-]+/[\w.-]+#\d+", report):
        start = match.start()
        assert report[start - 1] == "[", f"unlinked PR reference: {match.group(0)}"
        assert report[match.end() : match.end() + 2] == "](", match.group(0)


# --- run start datestamp and cleanup --------------------------------------


def test_init_state_records_started_at(tmp_path):
    state_file = str(tmp_path / "state.json")
    with patch("poll.discover_prs", return_value=[]):
        state = init_state(orgs=["beeware"], hours=24, state_file=state_file)
    assert "started_at" in state
    import datetime as dt

    dt.datetime.fromisoformat(state["started_at"])  # parseable ISO timestamp


def test_poll_once_preserves_started_at(tmp_path):
    state_file = str(tmp_path / "state.json")
    state = {
        "started_at": "2026-11-03T09:00:00+00:00",
        "orgs": ["beeware"],
        "prs": [_base_record()],
    }
    with (
        patch("poll.check_pr_still_open", return_value=True),
        patch("poll.fetch_pr_checks", return_value=[{"bucket": "pending"}]),
    ):
        poll_once(state, state_file)
    assert load_state(state_file)["started_at"] == "2026-11-03T09:00:00+00:00"


def test_render_report_shows_run_start():
    state = {"started_at": "2026-11-03T09:00:00+00:00", "prs": [_base_record()]}
    assert "Run started: 2026-11-03 09:00:00 UTC" in render_report(state, now="t")


def test_main_poll_removes_state_file_when_done(tmp_path, capsys):
    state_file = str(tmp_path / "state.json")
    save_state(
        state_file,
        {
            "started_at": "2026-11-03T09:00:00+00:00",
            "orgs": ["beeware"],
            "prs": [_base_record()],
        },
    )
    with (
        patch("poll.check_pr_still_open", return_value=True),
        patch("poll.fetch_pr_checks", return_value=[{"bucket": "pass"}]),
        patch("poll.approve_pr"),
    ):
        main(["--poll", "--state-file", state_file])
    out = capsys.readouterr().out
    assert "**Loop status: DONE**" in out
    assert not os.path.exists(state_file)
    assert "removed" in out


def test_main_poll_keeps_state_file_while_continuing(tmp_path, capsys):
    state_file = str(tmp_path / "state.json")
    save_state(
        state_file, {"started_at": "x", "orgs": ["beeware"], "prs": [_base_record()]}
    )
    with (
        patch("poll.check_pr_still_open", return_value=True),
        patch("poll.fetch_pr_checks", return_value=[{"bucket": "pending"}]),
    ):
        main(["--poll", "--state-file", state_file])
    assert os.path.exists(state_file)


def test_main_report_does_not_remove_state_file_even_if_done(tmp_path, capsys):
    state_file = str(tmp_path / "state.json")
    save_state(
        state_file,
        {
            "started_at": "x",
            "orgs": ["beeware"],
            "prs": [_base_record(status="passing", approved=True, resolved=True)],
        },
    )
    main(["--report", "--state-file", state_file])
    assert os.path.exists(state_file)
