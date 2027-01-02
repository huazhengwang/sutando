#!/usr/bin/env python3
"""The worker-pool suites on Windows: every test runs, except the ones named here.

A test added later runs there too, and a name that no longer exists fails the run.

Run: python tests/_helpers/windows_worker_suites.py [suite]
"""
from __future__ import annotations

import importlib.util
import subprocess
import sys
import unittest
from pathlib import Path

SUITES = Path(__file__).resolve().parents[1] / "skills" / "worker-pool"
# What these tests check isn't ported to Windows, or the test itself assumes a POSIX host.
NOT_YET = {
    "pool-remedy": {
        "RecoverySessionSelection": """
            test_failed_recovery_retries_a_even_after_current_is_cleared
            test_inconsistent_reference_refuses_without_mutation_or_launch
            test_latest_incarnation_selects_a_and_survives_reopening
            test_legacy_missing_or_empty_reference_uses_latest_lineage
            test_legacy_without_incarnations_uses_latest_lineage
            test_pause_and_suspension_preserve_the_multi_session_worker
            test_selected_session_with_empty_folder_uses_repository""",
        "CodexRecovery": """
            test_a_failed_codex_relaunch_leaves_no_open_incarnation
            test_dead_codex_worker_gets_fresh_run_with_same_identity_and_inbox""",
        "DeliveryRecoveryControls": "test_partial_reconciliation_failure_is_idempotent_on_retry",
        "ItLeavesHonestRunRecords": "test_a_failed_launch_leaves_NO_open_run",
    },
    "spawn-worker-launcher": {
        "TestAutomaticRemedyTimer": """
            test_a_loaded_workspace_timer_with_no_plist_is_not_replaced
            test_an_unreadable_legacy_timer_is_not_migrated
            test_an_unreadable_workspace_timer_is_not_replaced""",
        "TestBootstrapSeam": "test_the_named_resolver_runs_and_refuses_a_non_sentinel",
        "TestPlan": "test_the_watcher_is_pointed_at_the_workers_own_folder",
        "TestRuntimeStartFailure": """
            test_a_codex_worker_gets_its_runtime_and_folder_without_claude_session_env
            test_retained_guidance_uses_shared_formatter_without_changing_coordinates
            test_the_probe_reports_three_states""",
        "TestSocketResolution": """
            test_an_explicit_socket_still_wins
            test_spawn_uses_the_env_socket
            test_the_socket_is_read_at_call_time_not_import_time""",
        "TestSpawn": """
            test_a_codex_recovery_names_its_new_run_not_the_previous_one
            test_a_codex_recovery_that_loses_the_session_closes_its_run
            test_a_viewers_brief_shared_hold_is_waited_out
            test_two_competing_codex_launches_are_serialized""",
    },
    "worker-identity-lifecycle": {
        "Lifecycle": """
            test_a_card_withdrawal_that_raises_is_reported_and_the_worker_is_still_retired
            test_a_failed_identity_removal_keeps_the_workers_cards
            test_retire_by_default_queues_the_note_to_the_owner_s_dm
            test_retire_removes_it_here_and_leaves_deleting_the_agent_to_the_owner
            test_retire_withdraws_the_workers_open_cards_and_names_them_to_the_owner
            test_stop_and_enable_keep_the_worker_s_own_agent""",
        "RetireNoteNotDelivered": """
            test_a_card_withdrawal_that_raises_is_reported_and_the_worker_is_still_retired
            test_a_failed_identity_removal_keeps_the_workers_cards
            test_an_agent_removal_note_that_cannot_be_queued_is_reported_as_not_told
            test_retire_by_default_queues_the_note_to_the_owner_s_dm
            test_retire_removes_it_here_and_leaves_deleting_the_agent_to_the_owner
            test_retire_withdraws_the_workers_open_cards_and_names_them_to_the_owner
            test_stop_and_enable_keep_the_worker_s_own_agent""",
        "RetireWhileTheApprovalIsPending": """
            test_a_withdrawal_that_raises_is_reported_and_the_worker_is_still_retired
            test_a_withdrawn_card_the_server_refuses_falls_back_to_the_text_note
            test_a_worker_with_no_open_approval_reports_none
            test_an_approval_given_after_the_retirement_is_named_to_the_owner
            test_an_unapproved_link_is_withdrawn_and_lapses_with_nothing_left
            test_retire_swaps_the_approval_card_for_a_withdrawn_card""",
        "Spawn": "test_the_child_runs_detached_in_the_repo_and_writes_to_its_log",
    },
    "spawn-worker-runtime-and-sentinel": {},
    "spawn-worker-resume": {
        "ResumeRuntimeSelection": "test_empty_legacy_folder_falls_back_to_the_repository",
    },
    "spawn-worker-beat": {
        "TestStartWorkerBeat": "test_launches_pool_beat_with_watch_pid_not_parent_pid",
    },
}


def tests_in(suite):
    for entry in suite:
        if isinstance(entry, unittest.TestSuite):
            yield from tests_in(entry)
        else:
            yield entry


def run(name: str) -> int:
    path = SUITES / f"{name}.test.py"
    spec = importlib.util.spec_from_file_location("suite_" + name.replace("-", "_"), path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    left_out = {f"{cls}.{test}" for cls, tests in NOT_YET[name].items() for test in tests.split()}
    found = {test.id().split(".", 1)[1]: test
             for test in tests_in(unittest.defaultTestLoader.loadTestsFromModule(module))}
    gone = sorted(left_out - set(found))
    if gone:
        print(f"{name}: no such test any more: {', '.join(gone)}", file=sys.stderr)
        return 1
    chosen = [test for key, test in found.items() if key not in left_out]
    result = unittest.TextTestRunner(verbosity=1).run(unittest.TestSuite(chosen))
    ran = result.testsRun - len(result.skipped)
    print(f"{name}: {ran} ran, {len(result.skipped)} skipped, {len(left_out)} not yet on Windows", flush=True)
    return 0 if result.wasSuccessful() and ran else 1


def main(argv) -> int:
    if argv:
        return run(argv[0])
    # One process each, as when a suite runs on its own.
    failed = [name for name in NOT_YET if subprocess.run([sys.executable, __file__, name]).returncode]
    if failed:
        print(f"failed: {', '.join(failed)}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
