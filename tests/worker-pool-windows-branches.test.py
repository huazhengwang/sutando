#!/usr/bin/env python3
"""The worker pool's Windows branches, run on any host: no `fcntl`, no open-directory handles, no `ps`,
no `os.uname`. Windows itself is asked in codex-pool-worker-windows-live."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.hermetic_env import isolate_os_environ  # noqa: E402
isolate_os_environ()

import contextlib, ctypes, errno, importlib.util, io, os, shutil, subprocess  # noqa: E401, E402
import tempfile, time, types, unittest  # noqa: E401, E402
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "worker-pool" / "scripts"
sys.path[:0] = [str(REPO / "src"), str(SCRIPTS)]
import file_lock, outbox, worker_lane, codex_worker_mcp, pool_beat, pool_record  # noqa: E401, E402
import pool_delivery as pd, spawn_worker  # noqa: E401, E402

import launch_hooks, pool_device_connect, pool_identity_request, worker_bootstrap  # noqa: E401, E402

W = "w1"
WITH_LOCKS = ("pool_account_move", "pool_advertise", "pool_delivery", "pool_manage", "pool_pr_route", "pool_remedy",
              "pool_room_handoff", "pool_roster", "pool_router", "pool_sessions", "spawn_worker", "worker_identity")


class NtOs:
    """`os` as Windows spells it; everything not named here is the host's."""
    name = "nt"
    supports_fd = frozenset()

    def __init__(self, without=()):
        self.without = without

    def __getattr__(self, key):
        if key in self.without:
            raise AttributeError(key)
        return getattr(os, key)


def without_fcntl(name: str):
    """The module as it loads where `fcntl` does not exist."""
    spec = importlib.util.spec_from_file_location(name + "_nofcntl", SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    flock = file_lock.FLOCK or file_lock._Flock()
    # Most add src/ and their own folder themselves; the hand-off expects its own folder there.
    dropped = {str(REPO / "src"), str(SCRIPTS)} - ({str(SCRIPTS)} if name == "pool_room_handoff" else set())
    with mock.patch.dict(sys.modules, {"fcntl": None}), mock.patch.object(file_lock, "FLOCK", flock), \
            mock.patch.object(sys, "path", [p for p in sys.path if p not in dropped]):
        spec.loader.exec_module(module)
    return module, flock


class Locks(unittest.TestCase):
    def setUp(self):
        self.ws = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.ws, True)

    def test_every_module_loads_and_locks_through_file_lock(self):
        for name in WITH_LOCKS:
            with self.subTest(module=name):
                module, flock = without_fcntl(name)
                self.assertIs(module.fcntl, None if name == "pool_account_move" else flock)

    def test_a_seat_lock_is_held_by_one_and_given_back(self):
        module, _flock = without_fcntl("pool_account_move")
        path = self.ws / "state" / ".seat.lock"
        with module._seat_lock(self.ws, "seat"):
            with open(path, "a+b") as other:
                self.assertFalse(file_lock.try_lock_fd(other.fileno()))
        with open(path, "a+b") as other:
            self.assertTrue(file_lock.try_lock_fd(other.fileno()))
            file_lock.unlock_fd(other.fileno())


class StoreByPath(unittest.TestCase):
    """pool_delivery without directory handles: same lock, same refusals."""

    def setUp(self):
        self.ws = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.ws, True)
        for d in ("tasks/archive", "results/archive", f"deliveries/{W}", "state"):
            (self.ws / d).mkdir(parents=True)
        self.inbox = self.ws / "deliveries" / W
        for p in (mock.patch.object(pd, "_DIR_FDS", False),
                  mock.patch.object(pd, "fcntl", file_lock.FLOCK or file_lock._Flock())):
            p.start()
            self.addCleanup(p.stop)

    def link(self, at: Path) -> Path:
        elsewhere = self.ws / "elsewhere"
        elsewhere.mkdir(exist_ok=True)
        if at.exists():
            at.rmdir()
        try:
            at.symlink_to(elsewhere, target_is_directory=True)
        except OSError:
            self.skipTest("no symlinks here")
        return elsewhere

    def test_a_task_is_accepted_and_given_back_under_the_lock(self):
        (self.ws / "tasks" / "task-1.txt").write_text("id: task-1\ntask: x\n")
        sentinel = self.inbox / "task-1.txt"
        sentinel.write_bytes(b"")
        held = []

        def seen():
            with open(self.inbox / pd.LOCK_NAME, "a+b") as other:
                held.append(not file_lock.try_lock_fd(other.fileno()))
        with pd.arbitration(self.ws, W, _after_lock=seen) as folder:
            self.assertEqual(folder, str(self.inbox))
        self.assertEqual(held, [True])
        taken = pd.accept(sentinel)
        self.assertEqual((taken.exists(), sentinel.exists()), (True, False))
        self.assertEqual(pd.release(taken), sentinel)
        self.assertTrue(sentinel.exists())

    def test_a_folder_swapped_for_a_link_is_refused(self):
        with self.assertRaises(OSError) as caught:
            with pd.arbitration(self.ws, W, _between_validation_and_open=lambda: self.link(self.inbox)):
                self.fail("entered another folder")
        self.assertEqual(caught.exception.errno, errno.ELOOP)
        with self.assertRaises(OSError) as caught:
            pd.prune_archive(self.ws, W)
        self.assertEqual(caught.exception.errno, errno.ELOOP)

    def test_a_lock_that_is_no_file_is_refused(self):
        real = os.fstat
        folder = types.SimpleNamespace(st_mode=0o040755)
        with mock.patch.object(pd.os, "fstat", lambda fd: folder), self.assertRaises(OSError) as caught:
            with pd.arbitration(self.ws, W):
                self.fail("entered without a lock")
        self.assertEqual(caught.exception.errno, errno.EINVAL)
        self.assertIsNotNone(real)

    def test_the_archive_is_made_pruned_and_never_followed(self):
        self.assertEqual(pd.prune_archive(self.ws, W), [], "no archive yet")
        archive = Path(pd._open_archive(str(self.inbox)))
        self.assertEqual(archive, self.inbox / pd.ARCHIVE_DIR)
        old = archive / "task-1.txt"
        old.write_bytes(b"")
        os.utime(old, (1, 1))
        self.assertEqual(pd.prune_archive(self.ws, W), ["task-1.txt"])
        archive.rmdir()
        archive.write_text("a file")
        with self.assertRaises(NotADirectoryError):
            pd._archive_path(str(self.inbox))
        archive.unlink()
        self.link(archive)
        with self.assertRaises(OSError) as caught:
            pd._archive_path(str(self.inbox))
        self.assertEqual(caught.exception.errno, errno.ELOOP)

    def test_the_entry_itself_is_judged(self):
        file = self.ws / "f"
        file.write_text("x")
        self.assertEqual(pd.regular_file_state(file), "regular")
        self.assertEqual(pd.regular_file_state(self.ws), "non-regular")
        self.assertEqual(pd.regular_file_state(self.ws / "none"), "absent")
        with mock.patch.object(pd.os, "lstat", side_effect=PermissionError("no")):
            self.assertEqual(pd.regular_file_state(file), "unknown")
        self.assertFalse(pd._is_link(self.ws / "none"))

    def test_a_rename_replaces_only_where_it_was_asked_to(self):
        a, b = self.ws / "a", self.ws / "b"
        a.write_text("new")
        b.write_text("old")
        with mock.patch.object(pd.os, "rename", side_effect=FileExistsError("there")):
            with self.assertRaises(FileExistsError):
                pd._rename(str(a), str(b), replace=False)
            pd._rename(str(a), str(b))
        self.assertEqual((b.read_text(), a.exists()), ("new", False))

    def test_a_record_that_is_no_file_is_malformed(self):
        with mock.patch.object(pool_record, "os", NtOs(without=("O_NOFOLLOW",))):
            self.assertIs(pool_record.read_record_state(self.ws), pool_record.RecordState.MALFORMED)


class Processes(unittest.TestCase):
    def test_a_beat_sets_its_time_by_name(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "beat"
            pool_beat.touch(path)
            os.utime(path, (1, 1))
            with mock.patch.object(pool_beat, "os", NtOs()):
                pool_beat.touch(path)
            self.assertGreater(path.stat().st_mtime, time.time() - 60)

    def test_no_answer_about_a_process_never_means_gone(self):
        with mock.patch.object(pool_beat.sys, "path", [p for p in sys.path if p != str(REPO / "src")]):
            for state, start, said in ((outbox.OwnerState.ALIVE, 7, (True, 7)), (outbox.OwnerState.DEAD, None, (False, None)),
                                       (outbox.OwnerState.UNKNOWN, None, (None, None))):
                found = types.SimpleNamespace(state=state, start_usec=start)
                with mock.patch.object(outbox, "process_identity", return_value=found):
                    self.assertEqual(pool_beat._windows_started(5), said)
                    with mock.patch.object(pool_beat, "os", NtOs()):
                        self.assertEqual(pool_beat.process_start_time(5), str(start or ""))

    def test_asking_whether_a_process_runs_sends_it_no_signal(self):
        for module, ask in ((pool_device_connect, "_alive"), (worker_bootstrap, "_pid_alive")):
            for answer, alive in ((True, True), (None, True), (False, False)):
                with self.subTest(module=module.__name__, answer=answer), \
                        mock.patch.object(module, "os", NtOs(without=("kill",))), \
                        mock.patch.object(outbox, "pid_alive", return_value=answer):
                    self.assertIs(getattr(module, ask)(4321), alive)

    def test_what_a_worker_starts_gets_a_hidden_console_of_its_own(self):
        started = []

        def popen(argv, **how):
            started.append(how)
            return mock.Mock(pid=1)
        ws = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, ws, True)
        with mock.patch.object(launch_hooks, "WINDOWS", True):
            self.assertTrue(spawn_worker.start_worker_beat(ws, W, 1, popen=popen))
            with mock.patch.object(pool_identity_request.subprocess, "Popen", popen):
                pool_identity_request._spawn(["x"], ws / "log")
        self.assertEqual([h["creationflags"] for h in started], [0x08000000 | 0x200] * 2)
        self.assertFalse([h for h in started if "start_new_session" in h])

    def test_a_host_without_uname_still_has_a_name(self):
        import platform
        with mock.patch.object(spawn_worker, "os", NtOs(without=("uname",))):
            self.assertEqual(spawn_worker.host_name(), platform.node())


class Commands(unittest.TestCase):
    def test_seat_settings_are_printed_as_utf8_lines(self):
        raw = io.BytesIO()
        out = io.TextIOWrapper(raw, encoding="cp1252", newline="\r\n")
        with mock.patch.object(codex_worker_mcp.sys, "platform", "win32"), \
                mock.patch.object(codex_worker_mcp, "seat_overrides", return_value=["-c", "x=\u4e2d"]), \
                mock.patch.object(sys, "stdout", out):
            self.assertEqual(codex_worker_mcp.main(["--codex-home", "h"]), 0)
            out.flush()
        self.assertEqual(raw.getvalue(), "-c\nx=\u4e2d\n".encode())

    def test_a_handler_is_found_and_run_by_its_kind(self):
        with tempfile.TemporaryDirectory() as d:
            for said, name, runner in ((b"C:/h.py\r\n", "C:/h.py", [sys.executable]), (b"C:/h.sh\r\n", "C:/h.sh", None)):
                with mock.patch.object(worker_lane, "os", NtOs()), mock.patch.object(
                        worker_lane.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, said, b"")):
                    self.assertEqual(worker_lane.handler_lookup(d), (name, ""))
                    self.assertEqual(worker_lane.handler_runner(name), runner or [worker_lane_bash()])


def worker_lane_bash() -> str:
    from util_paths import bash_exe
    return bash_exe()


if __name__ == "__main__":
    unittest.main()
