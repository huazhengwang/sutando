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

REPO = Path(os.environ.get("SUTANDO_TEST_REPO", Path(__file__).resolve().parents[1])).resolve()
SCRIPTS = REPO / "skills/worker-pool/scripts"
# ruff: noqa: E402 — imports follow the sys.path inserts below
sys.path[:0] = [str(SCRIPTS), str(REPO / "src")]
import pool_beat
import pool_delivery as pd
import pool_router
import spawn_worker
import tmux_probe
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
    def probe(self, os_name, listing, server=lambda _name: True):
        calls = []

        def runner(argv, **_kw):
            calls.append(argv[3])
            if argv[3] == "has-session":
                return subprocess.CompletedProcess(argv, 1, "", "")
            return listing

        with mock.patch.object(tmux_probe.os, "name", os_name), \
                mock.patch.object(spawn_worker, "_server_gone", server):
            state = spawn_worker.session_probe("sutando-worker-x", "sock", runner)[0]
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
        self.assertEqual(self.probe("nt", others, lambda name: name != "sutando-worker-x")[0], "unknown")

    def test_a_sessions_server_is_known_by_its_arguments(self):
        name = "sutando-worker-" + SEAT
        server = f"tmux.exe server -s {name} -c x"
        others = {1: None, 2: f"powershell -Command tmux has-session -t {name}", 3: f"tmux.exe server -s {name}-watcher",
                  4: f"tmux.exe server -s other -d {name}"}
        for lines, gone in (([others], True), ([{**others, 5: server}, others], True),
                            ([{**others, 5: server}] * 9, False), ([None], False)):
            with self.subTest(gone=gone, looks=len(lines)):
                tables, clock = iter(lines), iter(range(99))
                now = {}

                def processes():
                    now["table"] = next(tables)
                    return None if now["table"] is None else [(pid, 0, 0) for pid in now["table"]]
                with mock.patch.multiple(spawn_worker.windows_process, processes=processes,
                                         command_line=lambda pid: now["table"][pid], split_command_line=str.split), \
                        mock.patch.object(spawn_worker, "time", mock.Mock(monotonic=lambda: next(clock) * 2.0)):
                    self.assertIs(spawn_worker._server_gone(name), gone)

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
                mock.patch.object(pd.os, "rename", refuse), mock.patch.object(pd, "_DIR_FDS", False):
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
