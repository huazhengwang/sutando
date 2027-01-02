#!/usr/bin/env python3
"""The pieces a Codex pool worker needs on Windows, one at a time: the spawner's plan in a spelling
Git Bash can take apart, the session probe against a multiplexer that answers "absent" silently, a
beat that reads liveness without a signal, the delivery store without directory descriptors, the
resolver's drive path, and the launcher's socket and interpreter spelling."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from _helpers.hermetic_env import hermetic_env, isolate_os_environ
isolate_os_environ()

from _helpers.fake_kernel32 import NtOs, windows_files

REPO = Path(os.environ.get("SUTANDO_TEST_REPO", Path(__file__).resolve().parents[1])).resolve()
SCRIPTS = REPO / "skills/worker-pool/scripts"
# ruff: noqa: E402 — imports follow the sys.path inserts below
sys.path[:0] = [str(SCRIPTS), str(REPO / "src")]
import pool_beat
import pool_delivery as pd
import pool_router
import spawn_worker
import tmux_probe
import worker_identity as wi
import worker_server
from delivery import task_dispatch
from host_bash import bash_exe

WINDOWS = sys.platform == "win32"
SEAT = "0123456789abcdef0123456789abcdef"


class PlanTests(unittest.TestCase):
    def test_the_launcher_runs_under_the_host_shell_by_a_path_it_can_take_apart(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan = spawn_worker.plan(Path(tmp) / "ws", REPO, runtime="codex", worker_id=SEAT)
        shell, script = plan["launcher_argv"]
        self.assertEqual(shell, bash_exe())
        self.assertTrue(os.path.samefile(script, SCRIPTS / "launch-worker-session.sh"))
        if not WINDOWS:
            self.assertEqual(plan["launcher_argv"], ["bash", str(SCRIPTS / "launch-worker-session.sh")])
        # `$0` with backslashes has no directory part in bash, and the launcher finds the repo from it.
        self.assertNotIn("\\", script)
        for key in ("SUTANDO_TASKS_DIR", "SUTANDO_WORKSPACE_DIR", "SUTANDO_RESULTS_DIR", "SUTANDO_CODEX_WORKING_DIR",
                    "SUTANDO_INBOX_RESOLVER", "SUTANDO_POOL_DELIVERY_SCRIPT", "SUTANDO_WORKER_BOOTSTRAP"):
            self.assertNotIn("\\", plan["env"][key], key)
            self.assertTrue(os.path.isabs(plan["env"][key]), key)
        self.assertTrue(os.path.samefile(plan["env"]["SUTANDO_POOL_DELIVERY_SCRIPT"], SCRIPTS / "pool_delivery.py"))

    def test_a_path_keeps_its_text_off_windows(self):
        self.assertEqual(spawn_worker.shell_path("/a/b c/d"), "/a/b c/d")
        if WINDOWS:
            self.assertEqual(spawn_worker.shell_path(Path(r"C:\a\b c\d")), "C:/a/b c/d")

    def test_the_host_has_a_name(self):
        self.assertTrue(spawn_worker.host_name())


class SessionProbeTests(unittest.TestCase):
    def probe(self, os_name, listing, gone=lambda _ws, _name: True, **kw):
        calls = []

        def runner(argv, **_kw):
            calls.append(argv[3])
            if argv[3] == "has-session":
                return subprocess.CompletedProcess(argv, 1, "", "")
            return listing

        with mock.patch.object(tmux_probe.os, "name", os_name), \
                mock.patch.object(spawn_worker, "_server_gone", gone):
            state = spawn_worker.session_probe("sutando-worker-x", "sock", runner, **kw)[0]
        return state, calls

    def test_a_silent_exit_1_is_absent_only_when_the_windows_session_list_agrees(self):
        gone = subprocess.CompletedProcess([], 1, "", "psmux: no server running on sock\n")
        self.assertEqual(self.probe("nt", gone), ("absent", ["has-session", "list-sessions"]))
        others = subprocess.CompletedProcess([], 0, "sutando-core\nsutando-worker-y\n", "")
        self.assertEqual(self.probe("nt", others)[0], "absent")
        listed = subprocess.CompletedProcess([], 0, "sutando-worker-x\n", "")
        self.assertEqual(self.probe("nt", listed)[0], "unknown")
        broken = subprocess.CompletedProcess([], 1, "", "access denied")
        self.assertEqual(self.probe("nt", broken)[0], "unknown")

    def test_a_session_whose_server_runs_is_never_absent(self):
        others = subprocess.CompletedProcess([], 0, "sutando-core\n", "")
        self.assertEqual(self.probe("nt", others, lambda _ws, name: name != "sutando-worker-x")[0], "unknown")
        # A worker that never ran has no server to ask about.
        self.assertEqual(self.probe("nt", others, lambda _ws, _name: False, server=False)[0], "absent")

    def test_a_running_server_is_waited_for_and_only_its_end_counts(self):
        name = "sutando-worker-" + SEAT
        for answers, gone in (([True], True), ([False, False, True], True), ([False] * 9, False), ([None], False)):
            looks, clock = iter(answers), iter(range(99))
            with self.subTest(answers=answers), \
                    mock.patch.object(worker_server, "gone", lambda ws, worker: (ws, worker) == ("ws", SEAT) and next(looks)), \
                    mock.patch.object(spawn_worker, "time", mock.Mock(monotonic=lambda: next(clock) * 2.0)):
                self.assertIs(spawn_worker._server_gone("ws", name), gone)

    def test_every_way_to_ask_names_the_workspace_and_a_companion_has_no_record(self):
        import pool_manage
        seen = []

        def gone(workspace, name):
            seen.append((workspace, name))
            return True
        others = lambda argv, **_kw: subprocess.CompletedProcess(  # noqa: E731
            argv, 1 if argv[3] == "has-session" else 0, "sutando-core\n", "")
        seat = "sutando-worker-" + SEAT
        with mock.patch.object(tmux_probe.os, "name", "nt"), \
                mock.patch.object(spawn_worker, "_server_gone", gone), \
                mock.patch.object(pool_manage.sup, "run_socket", return_value="sock"):
            self.assertEqual(spawn_worker.session_state(seat, "sock", others, workspace="ws"), "absent")
            self.assertFalse(spawn_worker.session_exists(seat, "sock", others, workspace="ws"))
            self.assertEqual(seen, [("ws", seat)] * 2)
            stopped = pool_manage.stop_sessions("ws", SEAT, runner=others)
        self.assertEqual((set(stopped.values()), stopped[seat]), ({"absent"}, "absent"))
        self.assertEqual(seen[2:], [("ws", seat)], "only the worker's own session has a record")

    def test_a_relative_workspace_is_one_place_for_spawner_and_launcher(self):
        seen = []

        def stop(workspace):
            seen.append(workspace)
            raise OSError("far enough")
        with mock.patch.object(tmux_probe.os, "name", "nt"), \
                mock.patch.object(pd, "require_supported_drives", stop):
            with self.assertRaises(spawn_worker.SpawnRefused):
                spawn_worker.spawn("some/workspace", REPO, runtime="codex")
        self.assertEqual(seen, [os.path.abspath("some/workspace")])

    def test_an_empty_session_list_is_no_answer(self):
        for text in ("", "\n", " \r\n"):
            self.assertEqual(self.probe("nt", subprocess.CompletedProcess([], 0, text, ""))[0], "unknown")

    def test_a_socket_has_one_spelling(self):
        with mock.patch.object(spawn_worker.os, "name", "nt"):
            self.assertEqual(spawn_worker.spelled_socket("C:\\Temp\\pool.sock"), "C:/Temp/pool.sock")
            # As Git Bash, which starts the worker, turns them into Windows paths.
            with mock.patch.object(spawn_worker, "_core_default_socket", lambda: "C:/Users/a/Temp/x.sock"):
                self.assertEqual(spawn_worker.spelled_socket("/tmp/pool.sock"), "C:/Users/a/Temp/pool.sock")
            self.assertEqual(spawn_worker.spelled_socket("/d/pool/a.sock"), "D:/pool/a.sock")
            self.assertEqual(spawn_worker.spelled_socket("//server/a.sock"), "//server/a.sock")
        with mock.patch.object(spawn_worker.os, "name", "posix"):
            self.assertEqual(spawn_worker.spelled_socket("/d/pool/a.sock"), "/d/pool/a.sock")
            self.assertEqual(spawn_worker.spelled_socket("/tmp/a\\b.sock"), "/tmp/a\\b.sock")

    def test_elsewhere_a_silent_exit_1_stays_unknown_and_nothing_else_is_asked(self):
        self.assertEqual(self.probe("posix", None), ("unknown", ["has-session"]))


class RestartTests(unittest.TestCase):
    """Starting a Codex worker again: its new run is recorded before anything else says it exists."""

    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="pool restart "))
        self.addCleanup(shutil.rmtree, self.ws, True)
        wi.create_worker(self.ws, runtime="codex", worker_id=SEAT, cwd=str(REPO))
        for patch in (mock.patch.object(worker_server.windows_process, "creation_usec", lambda pid: (True, self.windows)),
                      mock.patch.object(spawn_worker, "os", NtOs()), mock.patch.object(pd, "require_supported_drives"),
                      mock.patch.object(spawn_worker, "ensure_remedy_timer", return_value={}),
                      mock.patch.object(spawn_worker.pr, "load_roster",
                                        return_value={"workers": {SEAT: {"runtime": "codex"}}})):
            patch.start()
            self.addCleanup(patch.stop)
        self.windows, self.launched = 1000, []
        worker_server.never_started(self.ws, SEAT)

    def record(self):
        return json.loads(worker_server._path(self.ws, SEAT).read_text(encoding="utf-8"))

    def start(self):
        def runner(argv, **kw):
            if "has-session" in argv:
                return subprocess.CompletedProcess(argv, 1, "", "can't find session: " + argv[-1].lstrip("="))
            if argv[1].endswith("launch-worker-session.sh"):
                self.launched.append((self.record(), kw["env"]["SUTANDO_WORKER_INCARNATION_ID"]))
                return subprocess.CompletedProcess(argv, 1, "", "far enough")
            return subprocess.CompletedProcess(argv, 0, "", "")
        return spawn_worker.spawn(self.ws, REPO, runtime="codex", existing_worker_id=SEAT, runner=runner,
                                  require_sentinel=False)

    def test_the_launcher_finds_a_record_of_its_own_run(self):
        with self.assertRaisesRegex(spawn_worker.SpawnRetained, "far enough"):
            self.start()
        ((record, run),) = self.launched
        self.assertEqual((record["state"], record["run"]), ("starting", run))
        self.assertEqual(wi.incarnations(self.ws, SEAT)[-1]["incarnation_id"], run)

    def test_a_start_that_cannot_be_recorded_is_refused(self):
        with mock.patch.object(worker_server, "_save", side_effect=OSError("disk full")), \
                self.assertRaisesRegex(spawn_worker.SpawnRefused, "could not be recorded: disk full"):
            self.start()
        self.assertEqual((len(wi.incarnations(self.ws, SEAT)), self.launched), (1, []))

    def test_a_start_cut_off_right_after_its_record_is_settled_by_a_restart_of_windows(self):
        with mock.patch.object(wi, "start_incarnation", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.start()
        self.assertIsNone(worker_server.gone(self.ws, SEAT))
        self.windows = 2000
        self.assertIs(worker_server.gone(self.ws, SEAT), True)


class ServerRecordTests(unittest.TestCase):
    """worker_server.py: what is saved about a session's server, and what that proves later."""

    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="pool server "))
        self.addCleanup(shutil.rmtree, self.ws, True)
        self.running = {4: 1000, 70: 5000}
        answer = mock.patch.object(worker_server.windows_process, "creation_usec", lambda pid: (
            (None, None) if self.running is None else (True, self.running[pid]) if pid in self.running else (False, None)))
        answer.start()
        self.addCleanup(answer.stop)
        wi.worker_dir(self.ws, SEAT).mkdir(parents=True)
        self.new_run()

    def new_run(self):
        return wi.start_incarnation(self.ws, SEAT, None, runtime="codex")["incarnation_id"]

    def damage(self, **values):
        path = worker_server._path(self.ws, SEAT)
        path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), **values}), encoding="utf-8")

    def gone(self):
        return worker_server.gone(self.ws, SEAT)

    def test_only_the_end_of_the_saved_process_proves_it(self):
        self.assertIsNone(self.gone(), "nothing was saved")
        worker_server.never_started(self.ws, SEAT)
        self.assertIs(self.gone(), True)
        worker_server.starting(self.ws, SEAT)
        self.assertIsNone(self.gone(), "a server may run")
        self.assertIs(worker_server.started(self.ws, SEAT, 70), True)
        for running, gone in (({4: 1000, 70: 5000}, False), ({70: 6000}, True), ({4: 1000}, True), (None, None)):
            self.running = running
            self.assertIs(self.gone(), gone, running)

    def test_a_start_whose_server_was_never_saved_is_settled_by_a_restart_of_windows(self):
        worker_server.starting(self.ws, SEAT)
        running, self.running = self.running, None
        self.assertIs(worker_server.started(self.ws, SEAT, 71), False)
        self.running = running
        for system, gone in (({4: 1000}, None), (None, None), ({4: 0}, None), ({4: 2000}, True)):
            self.running = system
            self.assertIs(self.gone(), gone, system)
        self.running = None
        worker_server.starting(self.ws, SEAT)
        self.running = {4: 2000}
        self.assertIsNone(self.gone(), "no earlier start time to compare with")

    def test_a_server_that_ended_before_it_was_looked_up_is_saved_as_ended(self):
        worker_server.starting(self.ws, SEAT)
        self.assertIs(worker_server.started(self.ws, SEAT, 71), True)
        self.running = None
        self.assertIs(self.gone(), True)

    def test_a_record_that_cannot_be_read_proves_nothing(self):
        worker_server.never_started(self.ws, SEAT)
        for text in ("", "[]", "{}", '{"state": "started"}', '{"state": "other"}', "\u00e9"):
            worker_server._path(self.ws, SEAT).write_text(text, encoding="utf-8")
            self.assertIsNone(self.gone(), text)
        self.assertIsNone(worker_server.gone(self.ws, "No Such Worker"))

    def test_a_damaged_number_or_time_proves_nothing(self):
        bad = (None, "5000", True, False, 0, -1, 5000.5, [], {})
        for state, name in (("started", "pid"), ("started", "began"), ("starting", "windows_started")):
            for value in bad:
                with self.subTest(state=state, name=name, value=value):
                    worker_server.starting(self.ws, SEAT)
                    if state == "started":
                        worker_server.started(self.ws, SEAT, 70)
                    self.damage(**{name: value})
                    for self.running in ({4: 1000, 70: 5000}, {4: 2000, 70: 5000}, {4: 2000}):
                        self.assertIsNone(self.gone())
                    self.running = {4: 1000, 70: 5000}

    def test_a_time_windows_reports_is_checked_too(self):
        worker_server.starting(self.ws, SEAT)
        worker_server.started(self.ws, SEAT, 70)
        for now in (None, True, 0, -1, "5001", 5001.5):
            self.running = {4: now, 70: now}
            self.assertIsNone(self.gone(), now)
            self.assertIs(worker_server.started(self.ws, SEAT, 70), False, now)
            self.assertIsNone(worker_server._windows_started(), now)

    def test_the_record_of_an_earlier_run_proves_nothing_about_a_later_one(self):
        def ended():
            worker_server.started(self.ws, SEAT, 71)

        def was_running():
            worker_server.started(self.ws, SEAT, 70)
        for record in (ended, was_running, lambda: worker_server.never_started(self.ws, SEAT),
                       lambda: worker_server.starting(self.ws, SEAT)):
            record()
            self.running = {4: 2000}                     # Windows was restarted: all of them have ended
            self.assertIs(self.gone(), True)
            self.new_run()
            self.assertIsNone(self.gone())
            self.running = {4: 1000, 70: 5000}
        for run in (None, "", 1, [], "no such run"):
            worker_server.started(self.ws, SEAT, 71)
            self.assertIs(self.gone(), True)
            self.damage(run=run)
            self.assertIsNone(self.gone(), run)

    def test_a_start_cut_off_before_its_run_was_registered(self):
        worker_server.started(self.ws, SEAT, 71)
        worker_server.starting(self.ws, SEAT, "the next run")
        self.assertIsNone(self.gone())
        self.running = {4: 2000}
        self.assertIs(self.gone(), True, "a restart of Windows settles it")
        self.new_run()
        self.assertIsNone(self.gone(), "that record came before this run")

    def test_a_record_a_reader_has_open_is_written_in_the_end(self):
        real, left = worker_server.wi._write, iter([PermissionError("open"), PermissionError("open"), None])

        def write(path, record):
            error = next(left, PermissionError("open"))
            if error:
                raise error
            real(path, record)
        with mock.patch.object(worker_server.wi, "_write", write), mock.patch.object(worker_server.time, "sleep"):
            worker_server.never_started(self.ws, SEAT)
            self.assertIs(self.gone(), True)
            with self.assertRaises(PermissionError):
                worker_server.starting(self.ws, SEAT)

    def test_the_launchers_command_says_whether_it_was_saved(self):
        import contextlib
        import io
        at = ["--workspace", str(self.ws), "--worker", SEAT]
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(worker_server.main([*at, "starting"]), 0)
            running, self.running = self.running, None
            self.assertEqual(worker_server.main([*at, "started", "71"]), 1)
            self.assertIn("does not say whether process 71 runs", err.getvalue())
            self.running = running
            self.assertEqual(worker_server.main([*at, "started", "70"]), 0)
            with mock.patch.object(worker_server, "_save", side_effect=OSError("disk full")):
                self.assertEqual(worker_server.main([*at, "starting"]), 1)
            self.assertIn("not saved: disk full", err.getvalue())
        self.assertIs(self.gone(), False)

    @unittest.skipUnless(WINDOWS, "asks Windows about a real process")
    def test_windows_names_a_real_process_its_end_and_its_own_start(self):
        mock.patch.stopall()
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        try:
            self.assertTrue(worker_server.windows_process.creation_usec(4)[1], "the system process has no start time")
            self.assertTrue(worker_server.started(self.ws, SEAT, child.pid))
            self.assertIs(self.gone(), False)
        finally:
            child.kill()
            child.wait()
        self.assertIs(self.gone(), True)


class LauncherRecordTests(unittest.TestCase):
    """The launcher's part, with a stand-in multiplexer: saved before and after, and ended when it can't be."""

    def launch(self, *, prints="70 mine", answers="", python_fails="", new_session=0):
        tmp = Path(tempfile.mkdtemp(prefix="pool launch "))
        self.addCleanup(shutil.rmtree, tmp, True)
        text = (SCRIPTS / "launch-codex-worker-session.sh").read_text(encoding="utf-8")
        part = text[text.index("server_record() {"):text.index("# >>> codex-app-server-seat\n# This TUI launch")]
        log = (tmp / "log").as_posix()
        stubs = f"""set -eu
log() {{ printf '%s\\n' "$*" >> "{log}"; }}
sutando_host_windows() {{ return 0; }}
sutando_native_path() {{ printf '%s' "$1"; }}
sleep() {{ :; }}
python() {{ shift; log "record ${{*:5}}"; [ "${{5}}" != "{python_fails}" ]; }}
tmux() {{ log "$3"; case "$3" in
  display-message) printf '%s\\r\\n' "$ANSWER" ;;
  new-session) case " $* " in *" -P -F #{{pid}} #{{session_name}} "*) printf '%s\\r\\n' "$PRINTS" ;; esac; return {new_session} ;;
esac; }}
WORKER_PY=python REPO=/r SOCKET=s SESSION=mine BOOT_PROMPT=b ENV_ARGS=(-e A=1) SUTANDO_PANE_EXEC=(codex) CODEX_ARGS=(-x)
SUTANDO_WORKSPACE_DIR=w SUTANDO_INSTANCE_ID=i
"""
        got = subprocess.run([bash_exe(), "-c", stubs + part], capture_output=True, text=True,
                             env=hermetic_env(ANSWER=answers, PRINTS=prints))
        return got.returncode, (tmp / "log").read_text(encoding="utf-8").splitlines(), got.stderr

    def test_the_number_the_start_prints_is_saved(self):
        self.assertEqual(self.launch()[:2], (0, ["record starting", "new-session", "record started 70"]))

    def test_a_start_that_prints_nothing_usable_has_its_session_asked(self):
        for prints in ("", "70 another"):
            self.assertEqual(self.launch(prints=prints, answers="71 mine")[:2],
                             (0, ["record starting", "new-session", "display-message", "record started 71"]))

    def test_a_start_that_cannot_be_recorded_does_not_happen(self):
        code, log, err = self.launch(python_fails="starting")
        self.assertEqual((code, log), (1, ["record starting"]), err)

    def test_a_server_that_cannot_be_saved_is_ended(self):
        for prints, answers, fails in (("70 mine", "70 mine", "started"), ("", "70 another", ""), ("", "", "")):
            code, log, err = self.launch(prints=prints, answers=answers, python_fails=fails)
            self.assertEqual((code, log[:2], log[-1]), (1, ["record starting", "new-session"], "kill-session"), err)
            self.assertEqual("record started 70" in log, bool(fails))
            self.assertIn("it was ended again", err)

    def test_a_launch_that_lost_the_race_saves_the_winners_number_and_ends_nothing(self):
        for answers, saved in (("70 mine", ["record started 70"]), ("", [])):
            code, log, err = self.launch(prints="", answers=answers, new_session=1)
            self.assertEqual((code, [x for x in log if x.startswith("record started")]), (75, saved), err)
            self.assertNotIn("kill-session", log)
            self.assertIn("another launch holds mine", err)


class BeatTests(unittest.TestCase):
    def test_an_injected_kill_is_still_the_question(self):
        def gone(_pid, _sig):
            raise ProcessLookupError

        self.assertTrue(pool_beat.target_gone(os.getpid(), "", kill=gone))
        self.assertFalse(pool_beat.target_gone(os.getpid(), "", kill=lambda _pid, _sig: None))
        self.assertTrue(pool_beat.parent_gone(7, getppid=lambda: 7, kill=gone))

    def test_a_beat_is_created_then_refreshed_without_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            beat = Path(tmp) / "state/workers/w.alive"
            pool_beat.touch(beat)
            os.utime(beat, (1_000_000_000, 1_000_000_000))
            pool_beat.touch(beat)
            self.assertLess(abs(beat.stat().st_mtime - time.time()), 60)
            self.assertEqual(beat.stat().st_size, 0)

    def test_a_process_list_that_cannot_be_read_never_means_gone(self):
        for answer, gone in (((None, None), False), ((True, 5), False), ((True, 6), True), ((False, None), True)):
            with mock.patch.object(pool_beat, "_windows_started", lambda pid: answer), \
                    mock.patch.object(pool_beat, "_native_probe", lambda kill: True):
                lstart = lambda pid: str(answer[1] or "")  # noqa: E731
                self.assertEqual(pool_beat.target_gone(7, "5", lstart=lstart), gone, answer)
                self.assertEqual(pool_beat.parent_gone(7, getppid=lambda: 7), answer[0] is False)

    @unittest.skipUnless(WINDOWS, "os.kill(pid, 0) is a console event, not a probe, only on Windows")
    def test_a_windows_process_is_watched_by_its_creation_time_and_left_alone(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        try:
            self.assertFalse(pool_beat.target_gone(child.pid, ""))
            started = pool_beat.process_start_time(child.pid)
            self.assertTrue(started.isdigit(), started)
            self.assertFalse(pool_beat.target_gone(child.pid, started))
            self.assertTrue(pool_beat.target_gone(child.pid, "1"), "another start time is another process")
            self.assertFalse(pool_beat.parent_gone(child.pid, getppid=lambda: child.pid))
            time.sleep(0.5)
            self.assertIsNone(child.poll(), "a liveness check disturbed the process it watched")
        finally:
            child.kill()
            child.wait()
        self.assertTrue(pool_beat.target_gone(child.pid, ""))
        self.assertTrue(pool_beat.parent_gone(child.pid, getppid=lambda: child.pid))
        self.assertEqual(pool_beat.process_start_time(child.pid), "")
        # A pid no process ever had: os.kill raises WinError 87 for it, which the POSIX path does not catch.
        self.assertTrue(pool_beat.target_gone(99999998, ""))


class DeliveryStoreTests(unittest.TestCase):
    """The whole hand-off through the path-named folder; the descriptor path has its own suites."""

    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="pool store "))
        self.addCleanup(shutil.rmtree, self.ws, True)
        (self.ws / "tasks").mkdir()
        (self.ws / "tasks/task-1.txt").write_text("body\n", encoding="utf-8")

    def test_a_task_is_delivered_accepted_released_finished_and_archived(self):
        self.assertEqual(pool_router.deliver_one(self.ws, SEAT, "task-1"), "delivered")
        self.assertEqual(pool_router.deliver_one(self.ws, SEAT, "task-1"), "already")
        sentinel = pd.find(self.ws, SEAT, "task-1")
        self.assertEqual(sentinel.name, "task-1.txt")
        self.assertEqual(pd.parse_entry(sentinel, self.ws)[1:], (SEAT, "task-1", False))
        accepted = pd.accept(sentinel)
        self.assertEqual([p.name for p in pd.accepted(self.ws, SEAT)], ["task-1.accepted"])
        self.assertEqual(pd.release(accepted).name, "task-1.txt")
        self.assertEqual(pd.mark_done(self.ws, SEAT, "task-1", published=False).name, "task-1.pending")
        (self.ws / "results").mkdir()
        (self.ws / "results/task-1.txt").write_text("answer\n", encoding="utf-8")
        self.assertEqual(pd.mark_done(self.ws, SEAT, "task-1", published=True).name, "task-1.flag")
        self.assertTrue(pd.is_done_flag(pd.done_flag(self.ws, SEAT, "task-1")))
        spent = pd.prune_spent(self.ws, SEAT)
        self.assertEqual((spent["archived"], spent["kept"]), (["task-1"], []), spent)
        self.assertEqual(os.listdir(pd.deliveries_dir(self.ws, SEAT) / "archive"), ["task-1.txt"])
        self.assertIsNone(pd.find(self.ws, SEAT, "task-1"))

    def test_an_accepted_delivery_is_never_overwritten(self):
        pool_router.deliver_one(self.ws, SEAT, "task-1")
        sentinel = pd.find(self.ws, SEAT, "task-1")
        accepted = sentinel.with_name("task-1.accepted")

        def refuse(src, dst, **_dirs):               # what rename() says on Windows, where the name exists
            raise FileExistsError(17, "exists", dst)
        accepted.write_text("in flight", encoding="utf-8")
        with mock.patch.object(pd, "regular_file_state", lambda *a, **k: "unknown"), \
                mock.patch.object(pd.os, "rename", refuse), mock.patch.object(pd, "_DIR_FDS", False), windows_files():
            with self.assertRaises(pd.NotDelivered):
                pd.accept(sentinel)
        self.assertEqual(accepted.read_text(encoding="utf-8"), "in flight")

    def test_a_folder_that_names_another_workers_is_refused(self):
        import pool_record
        folder = self.ws / "w"
        folder.mkdir()
        self.assertEqual(pool_record.require_own_dir(folder), folder)
        self.assertEqual(pool_record.require_own_dir(self.ws / "absent"), self.ws / "absent")
        with mock.patch.object(pool_record, "is_junction", lambda info: True):
            self.assertRaises(pool_record.RecipientAliasError, pool_record.require_own_dir, folder)
        self.assertTrue(pool_record.is_junction(mock.Mock(st_reparse_tag=0xA0000003)))

    def test_a_withdrawn_hold_takes_its_sentinel_with_it(self):
        pool_router.deliver_one(self.ws, SEAT, "task-1")
        pd.mark_done(self.ws, SEAT, "task-1", published=False)
        pd.clear_pending(self.ws, SEAT, "task-1")
        self.assertIsNone(pd.find(self.ws, SEAT, "task-1"))
        self.assertFalse(pd.pending_flag(self.ws, SEAT, "task-1").exists())

    def test_a_directory_at_a_name_is_never_a_sentinel_or_a_record(self):
        folder = pd.deliveries_dir(self.ws, SEAT)
        (folder / "task-1.txt").mkdir(parents=True)
        self.assertEqual(pd.regular_file_state(folder / "task-1.txt"), "non-regular")
        self.assertEqual(pd.regular_file_state(folder / "task-2.txt"), "absent")
        with pd.arbitration(self.ws, SEAT) as handle:
            self.assertEqual(pd.regular_file_state("task-1.txt", dir_fd=handle), "non-regular")
            self.assertIsNone(pd.find_in(handle, "task-1"))
        flag = pd.done_flag(self.ws, SEAT, "task-1")
        flag.mkdir(parents=True)
        self.assertFalse(pd.is_done_flag(flag))

    @unittest.skipUnless(WINDOWS, "a junction is the Windows directory link an unprivileged account can make")
    def test_a_recipient_folder_that_is_a_junction_gains_no_lock(self):
        elsewhere = self.ws / "elsewhere"
        elsewhere.mkdir()
        folder = pd.deliveries_dir(self.ws, SEAT)
        folder.parent.mkdir(parents=True)
        made = subprocess.run(["cmd", "/c", "mklink", "/J", str(folder), str(elsewhere)], capture_output=True)
        self.assertEqual(made.returncode, 0, made.stderr)
        with self.assertRaises(OSError):
            pool_router.deliver_one(self.ws, SEAT, "task-1")
        self.assertEqual(os.listdir(elsewhere), [], "the delivery was written through the link")


class AnnouncementTests(unittest.TestCase):
    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="announce "))
        self.addCleanup(shutil.rmtree, self.ws, True)
        self.tasks = self.ws / "tasks"
        self.tasks.mkdir()
        self.payload = self.tasks / "task-1.txt"
        self.payload.write_text("body\n", encoding="utf-8")

    def entry(self, announced, payload_dir=True):
        return task_dispatch.announced_entry(self.ws / "inbox", announced, payload_dir=self.tasks if payload_dir else None)

    def test_an_absolute_payload_in_the_task_store_is_taken_in_the_hosts_own_spelling(self):
        key, payload = self.entry(self.payload.as_posix())
        self.assertEqual(key, "task-1.txt")
        self.assertTrue(os.path.samefile(payload, self.payload))
        self.assertIsNone(self.entry(self.payload.as_posix(), payload_dir=False))
        self.assertIsNone(self.entry((self.ws / "task-1.txt").as_posix()))
        self.assertEqual(self.entry("task-9.txt")[0], "task-9.txt")
        self.assertIsNone(self.entry("tasks/task-1.txt"))

    @unittest.skipUnless(WINDOWS, "a drive path is absolute only on Windows")
    def test_windows_takes_a_drive_path_in_either_slash_and_no_rooted_one(self):
        self.assertEqual(self.entry(str(self.payload))[0], "task-1.txt")
        rooted = self.payload.as_posix()[2:]
        self.assertTrue(rooted.startswith("/"))
        self.assertIsNone(self.entry(rooted))


@unittest.skipUnless(WINDOWS, "Git Bash on Windows")
class ShellTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pool shell "))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def bash(self, script, *args, env=None):
        return subprocess.run([bash_exe(), "-c", script, "test", *args], capture_output=True, text=True,
                              env=hermetic_env(**(env or {})))

    def test_a_native_resolvers_drive_path_is_absolute_and_goes_on_in_one_spelling(self):
        payload = self.tmp / "task-1.txt"
        payload.write_text("body\n", encoding="utf-8")
        resolver = self.tmp / "resolver"
        # What a native program prints: backslashes, and a carriage return before the newline.
        resolver.write_text("#!/bin/bash\nprintf '%s\\r\\n' \"$ANSWER\"\n", encoding="utf-8", newline="\n")
        script = '. "$1/src/inbox-resolve.sh"; resolve_inbox_entry "$2"'
        env = {"SUTANDO_INBOX_RESOLVER": resolver.as_posix(), "ANSWER": str(payload)}
        got = self.bash(script, REPO.as_posix(), "entry", env=env)
        self.assertEqual((got.returncode, got.stdout), (0, payload.as_posix() + "\n"), got.stderr)
        for answer in ("task-1.txt", str(self.tmp / "absent.txt")):
            refused = self.bash(script, REPO.as_posix(), "entry", env={**env, "ANSWER": answer})
            self.assertEqual((refused.returncode, refused.stdout), (3, ""), answer)

    def test_the_watcher_runs_a_python_handler_with_its_own_interpreter_on_windows(self):
        text = (REPO / "src/watch-tasks-stream.sh").read_text(encoding="utf-8")
        reader = text[text.index("read_handler_config_now() {"):text.index("reload_current_handler() {")]
        config = self.tmp / "handler.json"
        for name, command in (("route.py", ["the python", None]), ("route.sh", [None])):
            handler = self.tmp / name
            handler.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            handler.chmod(0o755)
            config.write_text(json.dumps({"handler": handler.as_posix()}), encoding="utf-8")
            for windows in ("0", "1"):
                script = ('. "$1/src/agent/task-event-handler-lookup.sh"; sutando_host_windows() { return "$WIN"; }\n'
                          + reader + 'HANDLER_STATE=""; read_handler_config_now\n'
                          'printf "<%s>" "$HANDLER_STATE" "$CURRENT_HANDLER" "${HANDLER_COMMAND[@]}"')
                # The lookup itself needs a real interpreter; what it found is then run with the named one.
                got = self.bash(script.replace("SUTANDO_PY_BIN", "RUNNER"), REPO.as_posix(), env={
                    "WIN": windows, "RUNNER": "the python", "SUTANDO_PY_BIN": Path(sys.executable).as_posix(),
                    "WATCH_RUNTIME_DIR": self.tmp.as_posix(), "HANDLER_CONFIG_PATH": config.as_posix(),
                    "SUTANDO_TASK_EVENT_HANDLER": ""})
                want = [w or handler.as_posix() for w in (command if windows == "0" else [None])]
                self.assertEqual(got.stdout, "".join(f"<{w}>" for w in ["ready", handler.as_posix(), *want]), got.stderr)

    def test_the_watcher_is_told_its_paths_without_a_carriage_return(self):
        state = Path(tempfile.gettempdir()) / "é state"
        for what in ("handler-fallbacks-dir", "task-event-handler-config-path"):
            out = subprocess.run([sys.executable, str(REPO / "src/util_paths.py"), what, str(state)],
                                 capture_output=True, timeout=60)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertNotIn(b"\r", out.stdout)
            self.assertIn("é state", out.stdout.decode("utf-8"))

    def test_acting_as_the_core_is_told_in_one_character(self):
        root = self.tmp / "repo"
        (root / "src").mkdir(parents=True)
        (root / "src/connections.py").write_text("def pool_act_as_core_configured(manifest): return True\n")
        (root / "src/skill_config.py").write_text("def config_value(key, manifest): return key\n")
        got = self.bash('. "$1/skills/worker-pool/scripts/worker-mcp-credential.sh"; worker_act_as_core "$2" "$3"; '
                        'worker_pool_config "$2" "$3" a-b', REPO.as_posix(), root.as_posix(),
                        Path(sys.executable).as_posix())
        self.assertEqual(got.stdout, "1a-b", got.stderr)

    def launcher_env(self, *args):
        """The real launcher's `--print-env`, in a repo whose config and interpreter lookups are stubs."""
        root = self.tmp / "repo"
        for rel in ("skills/worker-pool/scripts/launch-codex-worker-session.sh", "src/agent/launch-path.sh",
                    "src/agent/host-proc.sh"):
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(REPO / rel, root / rel)
        (root / "scripts").mkdir()
        (root / "src/agent/codex").mkdir()
        (root / "src/agent/codex/codex-home.sh").write_text(
            "sutando_codex_home_prepare() { SUTANDO_CODEX_HOME=/tmp/codex-home SUTANDO_CODEX_HOME_ENV= "
            "SUTANDO_CODEX_HOME_VALUE= SUTANDO_CODEX_HOME_REFUSED=; }\n", newline="\n")
        (root / "skills/worker-pool/scripts/worker-mcp-credential.sh").write_text(
            "worker_mcp_credential() { :; }\nworker_act_as_core() { :; }\n", newline="\n")
        (root / "scripts/sutando-config.sh").write_text("#!/bin/bash\necho \"\"\n", newline="\n")
        (root / "scripts/python-binary.sh").write_text(
            'require_python() { printf "%s\\n" "$SUTANDO_PY"; }\n', newline="\n")
        env = {**hermetic_env(), "SUTANDO_INSTANCE_ID": SEAT, "SUTANDO_TMUX_SESSION": f"sutando-worker-{SEAT}",
               "SUTANDO_TASKS_DIR": (self.tmp / "inbox").as_posix(), "SUTANDO_WORKSPACE_DIR": (self.tmp / "ws").as_posix(),
               "SUTANDO_RESULTS_DIR": (self.tmp / "ws/results").as_posix(), "SUTANDO_INBOX_RESOLVER": "resolver",
               "SUTANDO_POOL_DELIVERY_SCRIPT": "delivery.py", "SUTANDO_CODEX_WORKING_DIR": (self.tmp / "wd").as_posix(),
               "SUTANDO_TMUX_SOCKET": "/tmp/pool-port-test.sock", "SUTANDO_PY": "/usr/bin/python3"}
        out = subprocess.run([bash_exe(), (root / "skills/worker-pool/scripts/launch-codex-worker-session.sh").as_posix(),
                              *args], capture_output=True, text=True, env=env, cwd=root)
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout.split("\n")

    def test_the_launcher_spells_the_socket_and_the_interpreter_for_native_programs(self):
        printed = self.launcher_env("--print-env")
        socket = next(line for line in printed if line.startswith("SUTANDO_TMUX_SOCKET="))
        self.assertRegex(socket, r"^SUTANDO_TMUX_SOCKET=[A-Za-z]:/.+/pool-port-test\.sock$")
        python = next(line for line in printed if line.startswith("SUTANDO_PY="))
        self.assertRegex(python, r"^SUTANDO_PY=[A-Za-z]:/.+/python3$")
        self.assertIn("SUTANDO_WORKER_RUNTIME=codex", printed)
        self.assertIn(f"SUTANDO_INSTANCE_ID={SEAT}", printed)


if __name__ == "__main__":
    unittest.main()
