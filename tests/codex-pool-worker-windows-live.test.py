#!/usr/bin/env python3
"""A Codex pool worker on Windows, against the real multiplexer and a stand-in `codex`.

The pool's own commands do the work: create_worker.py spawns the worker through
launch-worker-session.sh (Git Bash) into the Windows multiplexer (`tmux` on PATH), the router's
deliver_one hands it one task as a sentinel in its delivery folder, and the worker's notifier types
that task into the pane. The stand-in draws Codex's idle composer, writes a rollout the way the CLI
does and answers a task prompt with its result file. Skipped anywhere else, and where no multiplexer, Git Bash or node is
installed.
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from _helpers.hermetic_env import hermetic_env, isolate_os_environ

isolate_os_environ()

REAL_REPO = Path(os.environ.get("SUTANDO_TEST_REPO", Path(__file__).resolve().parents[1])).resolve()
sys.path.insert(0, str(REAL_REPO / "src"))
from host_bash import bash_exe  # noqa: E402

WINDOWS = sys.platform == "win32"
BASH = bash_exe() if WINDOWS else "bash"
TMUX = shutil.which("tmux") if WINDOWS else None
NODE = shutil.which("node") if WINDOWS else None
READY = WINDOWS and bool(TMUX) and bool(NODE) and os.path.isfile(BASH)


def stand_in_codex():
    """The stand-in the core's live test drives, so both tests meet one imitation of the CLI."""
    spec = importlib.util.spec_from_file_location("codex_core_live", Path(__file__).with_name("codex-core-windows-live.test.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.FAKE_CODEX


def run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", **kw)


@unittest.skipUnless(READY, "needs Windows with Git Bash, a tmux-compatible multiplexer and node on PATH")
class CodexPoolWorkerOnWindows(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="codex pool live "))
        self.root = self.tmp / "repo"
        ignore = shutil.ignore_patterns("__pycache__", "node_modules")
        for name in ("src", "scripts", "skills/worker-pool"):
            shutil.copytree(REAL_REPO / name, self.root / name, ignore=ignore)
        self.workspace = self.tmp / "workspace"
        for sub in ("state", "tasks", "results", "logs"):
            (self.workspace / sub).mkdir(parents=True)
        self.codex_home = self.tmp / "codex-home"
        (self.root / "sutando.config.json").write_text(json.dumps({
            "core": {"runtime": "codex"},
            "workspace": {"path": str(self.workspace)},
            "core_config_dirs": [
                {"id": "codex-test", "type": "codex", "env_name": "CODEX_HOME", "synced": False,
                 "value": str(self.codex_home)},
                {"id": "claude-test", "type": "claude", "env_name": "CLAUDE_CONFIG_DIR", "synced": False,
                 "value": str(self.tmp / "claude-home")},
            ],
        }), encoding="utf-8")
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        (self.bin / "fake_codex.py").write_text(stand_in_codex(), encoding="utf-8", newline="\n")
        # A script, as `npm install -g` leaves one: the launcher must start it through env.
        (self.bin / "codex").write_text(
            '#!/bin/bash\nexec "$SUTANDO_PY" "$(cygpath -m "$(dirname "$0")")/fake_codex.py" "$@"\n', newline="\n")
        self.socket = (self.tmp / "t.sock").as_posix()
        self.argv_file = self.tmp / "codex-argv.json"
        keep = hermetic_env()
        self.env = {
            **keep,
            "PATH": os.pathsep.join([str(self.bin), os.path.dirname(TMUX), os.path.dirname(NODE),
                                     os.path.dirname(sys.executable), keep.get("PATH", "")]),
            "SUTANDO_PY": sys.executable,
            "SUTANDO_BASH": BASH,
            "SUTANDO_TMUX_SOCKET": self.socket,
            "SUTANDO_NOTIFIER_ROLE_POLL": "1",
            "FAKE_CODEX_ARGV": str(self.argv_file),
            "PYTHONUTF8": "1",
            "PSMUX_NO_WARM": "1",
        }
        self.sessions = []
        self.pids = {}

    def tearDown(self):
        for name in self.sessions:
            self.tmux("kill-session", "-t", f"={name}")
        # Only what this test's own panes and its worker's beat ran.
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and any(self.started(pid) == at for pid, at in self.pids.items()):
            time.sleep(0.5)
        for pid, at in self.pids.items():
            if self.started(pid) == at:  # Windows hands a pid on: only the process this test saw
                run(["taskkill", "/PID", str(pid), "/T", "/F"])
        for _ in range(20):
            shutil.rmtree(self.tmp, ignore_errors=True)
            if not self.tmp.exists():
                break
            time.sleep(0.5)

    def tmux(self, *args):
        return run([TMUX, "-S", self.socket, *args], env=self.env)

    def pool(self, script, *args):
        return run([sys.executable, str(self.root / "skills/worker-pool/scripts" / script), *args],
                   env=self.env, cwd=self.root, stdin=subprocess.DEVNULL, timeout=180)

    @staticmethod
    def started(pid):
        from tmux_pane_keys import _windows_started
        return _windows_started(pid)

    def alive(self, pid):
        return bool(self.started(pid))

    def pane(self, session):
        out = self.tmux("list-panes", "-s", "-t", f"={session}", "-F", "#{pane_pid} #{pane_start_command}").stdout
        pid, _, command = out.strip().partition(" ")
        if pid.isdigit():
            if self.started(int(pid)):
                self.pids.setdefault(int(pid), self.started(int(pid)))
        return (int(pid) if pid.isdigit() else 0), command

    def wait_for(self, what, check, seconds):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            value = check()
            if value:
                return value
            time.sleep(0.5)
        self.fail(f"{what} did not happen within {seconds}s\n{self.diagnostics()}")

    def diagnostics(self):
        parts = []
        for name in self.sessions:
            parts.append(f"--- pane {name}\n" + self.tmux("capture-pane", "-p", "-t", f"={name}").stdout[-1500:])
        for path in sorted((self.workspace / "logs").glob("*")):
            try:
                parts.append(f"--- {path.name}\n" + path.read_text(encoding="utf-8", errors="replace")[-1500:])
            except OSError:
                pass
        return "\n".join(parts)

    def through_the_cores_watcher(self, seat, task_id):
        """Writes the task while the core's watcher runs, waits for its result, returns what the watcher said."""
        inbox, stop = self.workspace / "tasks", self.tmp / "stop"
        said, state = self.tmp / "watcher.out", self.workspace / "state"
        # Ended from inside its own shell tree, and after five minutes in any case.
        script = ('n=0; "$BASH" "$1" "$2" --role session --inbox "$2" & w=$!\n'
                  'while [ ! -e "$3" ] && [ $((n += 1)) -lt 300 ] && kill -0 "$w" 2>/dev/null; do sleep 1; done\n'
                  'for _ in 1 2 3 4 5; do kill -TERM "$w" 2>/dev/null || break; sleep 1; done; wait "$w"')
        env = {**self.env, "SUTANDO_WORKSPACE_DIR": self.workspace.as_posix(), "SUTANDO_TELEMETRY": "0"}
        with open(said, "wb") as out, open(self.workspace / "logs/core-watcher.err", "wb") as err:
            watcher = subprocess.Popen([BASH, "-c", script, "x", (self.root / "src/watch-tasks-stream.sh").as_posix(),
                                        inbox.as_posix(), stop.as_posix()], env=env, cwd=self.root,
                                       stdin=subprocess.DEVNULL, stdout=out, stderr=err)
        try:
            self.wait_for("the core's watcher", (state / "watch-tasks-stream.pid").exists, 60)
            part = self.tmp / f"{task_id}.txt"
            part.write_text(f"id: {task_id}\nsource: chat\naccess_tier: owner\nrequested_worker: {seat}\ntask: say hello\n",
                            encoding="utf-8", newline="\n")
            os.replace(part, inbox / part.name)
            self.wait_for("the routed task's result", (self.workspace / "results" / part.name).exists, 240)
        finally:
            stop.touch()
            try:
                watcher.wait(timeout=30)
            except subprocess.TimeoutExpired:
                run(["taskkill", "/F", "/T", "/PID", str(watcher.pid)])
                watcher.wait(timeout=10)
        return said.read_text(encoding="utf-8", errors="replace")

    def test_a_worker_starts_and_answers_what_is_delivered_or_routed_to_it(self):
        made = self.pool("create_worker.py", "--workspace", str(self.workspace), "--repo", str(self.root),
                         "--runtime", "codex", "--socket", self.socket, "--label", "windows worker", "--json")
        # Named before any assertion so a failed launch still tears its sessions down.
        for line in (made.stdout + made.stderr).splitlines():
            if "sutando-worker-" in line:
                name = "sutando-worker-" + line.split("sutando-worker-", 1)[1][:32]
                self.sessions = [name, f"{name}-watcher", f"{name}-observer"]
                break
        self.assertEqual(made.returncode, 0, made.stdout + made.stderr)
        self.assertNotIn("fswatch", made.stderr)
        worker = json.loads(made.stdout)
        seat = worker["worker_id"]
        session = worker["tmux"]["session_name"]
        self.assertRegex(seat, r"^[0-9a-f]{32}$")
        self.assertEqual(self.sessions[0], session)
        self.assertEqual((worker["runtime"], worker["started"], worker["roster_version"] >= 1), ("codex", True, True))
        self.assertEqual(worker["remedy_timer"], {"ensured": False, "why": "launchd is macOS-only"})
        self.assertNotIn("WARNING", made.stderr)

        pid, command = self.pane(session)
        self.assertTrue(pid and self.alive(pid), command)
        # The script went through env, by native paths, with the worker's boot prompt.
        self.assertIn("env.exe", command)
        self.assertRegex(command, r"[A-Za-z]:/[^\"]*bin/codex\b")
        argv = json.loads(self.wait_for("the stand-in codex start", lambda: self.argv_file.exists() and
                                        self.argv_file.read_text(encoding="utf-8"), 30))
        self.assertTrue(argv[-1].startswith(f"You are Sutando worker {seat}."), argv[-1])
        self.assertRegex(argv[argv.index("-C") + 1], r"^[A-Za-z]:[\\/]")
        self.assertRegex(argv[argv.index("--add-dir") + 1], r"^[A-Za-z]:[\\/]")
        self.assertEqual(self.tmux("has-session", "-t", f"={session}-watcher").returncode, 0)
        self.assertEqual(self.tmux("has-session", "-t", f"={session}-observer").returncode, 0)
        _, watcher_command = self.pane(f"{session}-watcher")
        self.assertIn("task-notifier-supervisor.sh", watcher_command)
        self.assertRegex(watcher_command, r"[A-Za-z]:[\\/].*bash\.exe")

        # The worker's beat watches the pane's process by its creation time (signal 0 is a console
        # event on Windows) and keeps the beat fresh.
        self.assertTrue(worker["beat_started"])
        beat = self.workspace / "state/workers" / f"{seat}.alive"
        self.wait_for("the worker's beat", beat.exists, 30)
        read = self.pool("pool_beat.py", "--workspace", str(self.workspace), "--kind", "worker", "--id", seat, "--read")
        self.assertEqual(read.stdout.strip(), "live", read.stderr)
        self.assertTrue(self.alive(pid), "the worker's Codex process did not survive its own beat")

        # The observer binds this seat's rollout to this worker's process.
        incarnation = run([sys.executable, str(self.root / "src/process_incarnation.py"), str(pid)]).stdout.strip()

        def observed():
            for record in (self.workspace / "state").rglob("*.json"):
                try:
                    data = json.loads(record.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if isinstance(data, dict) and data.get("observer") == "codex-observer" and data.get("seat") == seat:
                    return data
            return None
        record = self.wait_for("the observer's record for the seat", observed, 60)
        self.assertEqual(record.get("core_incarnation"), incarnation, record)

        # The launcher saved which process serves the session; while that runs, the session is never "gone".
        def server_gone():
            return run([sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); import worker_server; "
                        "print(worker_server.gone(*sys.argv[2:]))", str(self.root / "skills/worker-pool/scripts"),
                        str(self.workspace), seat]).stdout.strip()
        saved = json.loads((self.workspace / "state/workers" / seat / "tmux-server.json").read_text(encoding="utf-8"))
        named = self.tmux("display-message", "-p", "-t", f"={session}", "#{pid}").stdout.strip()
        self.assertEqual((saved["state"], str(saved["pid"])), ("started", named))
        self.assertEqual(server_gone(), "False")

        # One task, delivered as the pool's router delivers it: a payload in tasks/, then a
        # sentinel in the worker's own folder.
        task_id = "task-1700000000001"
        (self.workspace / "tasks" / f"{task_id}.txt").write_text("say hello\n", encoding="utf-8", newline="\n")
        delivered = run([sys.executable, "-c",
                         "import sys; sys.path.insert(0, sys.argv[1]); import pool_router; "
                         "print(pool_router.deliver_one(sys.argv[2], sys.argv[3], sys.argv[4]))",
                         str(self.root / "skills/worker-pool/scripts"), str(self.workspace), seat, task_id],
                        env=self.env)
        self.assertEqual(delivered.stdout.strip(), "delivered", delivered.stderr)
        self.assertTrue((self.workspace / "deliveries" / seat / f"{task_id}.txt").is_file())

        result = self.workspace / "results" / f"{task_id}.txt"
        self.wait_for("the task's result", result.exists, 240)
        self.assertEqual(result.read_text(encoding="utf-8"), "done by the stand-in\n")
        # The worker's hold on the task ends as finished, and its spent sentinel leaves the inbox.
        flag = self.workspace / "state/workers" / seat / "done" / f"{task_id}.flag"
        self.wait_for("the worker's done record", flag.exists, 60)
        self.wait_for("the spent sentinel leaving the inbox",
                      lambda: not list((self.workspace / "deliveries" / seat).glob(f"{task_id}.*")), 60)
        log = (self.workspace / "logs/task-notifier.log").read_text(encoding="utf-8", errors="replace")
        self.assertIn(f"submitting {task_id}.txt: typing prompt", log)
        self.assertNotIn("could not record", log)

        # A second task is only put into tasks/: the core's own watcher asks the pool's handler, which
        # hands it to the worker it names, and the core is not told of it.
        second = "task-1700000000002"
        announced = self.through_the_cores_watcher(seat, second)
        self.assertEqual((self.workspace / "results" / f"{second}.txt").read_text(encoding="utf-8"), "done by the stand-in\n")
        self.assertNotIn(second, announced)

        # Teardown as the pool retires a seat: the session goes, and its helpers follow it.
        self.assertEqual(self.tmux("kill-session", "-t", f"={session}").returncode, 0)
        self.wait_for("the worker's process to end", lambda: not self.alive(pid), 30)
        self.wait_for("the session's server to count as gone", lambda: server_gone() == "True", 30)
        self.wait_for("the watcher supervisor to end with its worker",
                      lambda: self.tmux("has-session", "-t", f"={session}-watcher").returncode != 0, 240)
        self.wait_for("the observer to end with its worker",
                      lambda: self.tmux("has-session", "-t", f"={session}-observer").returncode != 0, 120)


if __name__ == "__main__":
    unittest.main()
