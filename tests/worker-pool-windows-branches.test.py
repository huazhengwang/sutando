#!/usr/bin/env python3
"""The worker pool's Windows branches, run on any host: no `fcntl`, no open-directory handles, no `ps`,
no `os.uname`. Windows itself is asked in codex-pool-worker-windows-live."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.hermetic_env import hermetic_env, isolate_os_environ  # noqa: E402
isolate_os_environ()
from _helpers.fake_kernel32 import NtOs, windows_files  # noqa: E402

import contextlib, ctypes, errno, importlib, importlib.util, io, os, shutil, subprocess  # noqa: E401, E402
import tempfile, time, types, unittest  # noqa: E401, E402
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "worker-pool" / "scripts"
sys.path[:0] = [str(REPO / "src"), str(SCRIPTS)]
import file_lock, outbox, worker_lane, codex_worker_mcp, pool_beat, pool_record  # noqa: E401, E402
import pool_delivery as pd, spawn_worker  # noqa: E401, E402

import launch_hooks, pool_device_connect, pool_identity_request, worker_bootstrap  # noqa: E401, E402

W = "w1"
# The copies the sparrow package has, loaded without the rest of it.
COPY = types.ModuleType("sparrow_copy")
COPY.__path__ = [str(REPO / "packages" / "ag2-sparrow" / "ag2_sparrow")]
sys.modules["sparrow_copy"] = COPY
importlib.import_module("sparrow_copy.pool_record")
importlib.import_module("sparrow_copy.held_path")
REAL = {held: (held._kernel32, held._error) for held in (pd.held_path, COPY.held_path)}
WITH_LOCKS = ("pool_account_move", "pool_advertise", "pool_delivery", "pool_manage", "pool_pr_route", "pool_remedy",
              "pool_room_handoff", "pool_roster", "pool_router", "pool_sessions", "spawn_worker", "worker_identity")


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
        files = windows_files()
        self.kernel = files.__enter__()
        self.addCleanup(files.__exit__, None, None, None)

    def assert_nothing_is_held(self):
        if self.kernel:
            self.assertEqual(self.kernel.open, {})
        for folder in (self.inbox, self.ws / "deliveries"):
            moved = folder.with_name("moved")
            folder.rename(moved)
            moved.rename(folder)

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
            self.assertTrue(os.path.samefile(folder, self.inbox))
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
        (self.inbox / pd.LOCK_NAME).mkdir()
        with self.assertRaises(OSError):
            with pd.arbitration(self.ws, W):
                self.fail("entered without a lock")
        self.assert_nothing_is_held()

    def test_a_hand_over_that_fails_lets_go_of_every_folder(self):
        (self.ws / "tasks" / "task-1.txt").write_text("id: task-1\ntask: x\n")
        (self.inbox / "task-1.txt").write_bytes(b"")

        def fail(*_a, **_k):
            raise OSError(errno.EIO, "the drive failed")
        for what, act in (("rename", lambda: pd.accept(self.inbox / "task-1.txt")),
                          ("replace", lambda: pd.mark_done(self.ws, W, "task-1", published=False)),
                          ("unlink", lambda: pd.clear_pending(self.ws, W, "task-1")),
                          ("listdir", lambda: pd.prune_archive(self.ws, W))):
            (self.inbox / pd.ARCHIVE_DIR).mkdir(exist_ok=True)
            with self.subTest(what=what):
                with mock.patch.object(pd.os, what, fail), self.assertRaises(OSError):
                    act()
                self.assert_nothing_is_held()
        with self.assertRaises(OSError), pd.arbitration(self.ws, W, _after_lock=fail):
            self.fail("entered")
        self.assert_nothing_is_held()

    def test_a_folder_or_lock_exchanged_under_the_lock_is_refused(self):
        for what in ("inbox", "lock"):
            with self.subTest(what=what):
                target = self.inbox if what == "inbox" else self.inbox / pd.LOCK_NAME
                real = pd.fcntl.flock

                def exchange(fd, flags):
                    real(fd, flags)
                    if flags & pd.fcntl.LOCK_EX:
                        target.rename(target.with_name(f"old-{what}"))
                        target.mkdir() if what == "inbox" else target.write_bytes(b"")
                with mock.patch.object(pd.fcntl, "flock", exchange), self.assertRaises(OSError) as caught:
                    with pd.arbitration(self.ws, W):
                        self.fail("entered another folder")
                if self.kernel:
                    self.assertEqual(caught.exception.errno, errno.ESTALE)
                else:  # Windows itself refuses the exchange
                    self.assertEqual(caught.exception.winerror in (5, 32), True, caught.exception)
                self.assert_nothing_is_held()

    def test_a_record_goes_into_this_workers_own_folder_only(self):
        pend = pd.mark_done(self.ws, W, "task-1", published=False)
        self.assertTrue(pend.exists())
        done = pd.mark_done(self.ws, W, "task-1", published=True)
        self.assertEqual((done.exists(), pend.exists()), (True, False))
        done.unlink()
        elsewhere = self.link(pend.parent)
        (elsewhere / pend.name).write_bytes(b"")
        for act in (lambda: pd.mark_done(self.ws, W, "task-1", published=False),
                    lambda: pd._drop_record(pend)):
            with self.assertRaises(OSError) as caught:
                act()
            self.assertEqual(caught.exception.errno, errno.ELOOP)
        self.assertEqual(os.listdir(elsewhere), [pend.name])
        self.assert_nothing_is_held()

    def test_a_finished_record_and_the_one_it_replaces_change_under_one_hold(self):
        pend = pd.mark_done(self.ws, W, "task-1", published=False)
        real, held = pd._record_dir, []

        def once(path):
            held.append(path.name)
            return real(path)
        with mock.patch.object(pd, "_record_dir", once):
            done = pd.mark_done(self.ws, W, "task-1", published=True)
        self.assertEqual((held, done.exists(), pend.exists()), ([done.name], True, False))

    def test_a_drive_that_is_not_ntfs_is_named_and_nothing_is_made(self):
        import create_worker
        for kw, name in (({"drive": "ReFS"}, "ReFS"), ({"root": "\\\\?\\UNC\\"}, "a network drive"),
                         ({"drive": ""}, "unknown file system")):
            with self.subTest(name=name), windows_files(**kw):
                new = self.ws / "new"
                with self.assertRaisesRegex(create_worker.Refused, f"this drive isn't supported yet .{name}"):
                    create_worker.preflight(new, REPO, None)
                with self.assertRaisesRegex(spawn_worker.SpawnRefused, "this drive isn't supported yet"):
                    spawn_worker.spawn(new, REPO, runtime="codex")
                self.assertFalse(new.exists())
                with self.assertRaises(OSError) as caught, pd.arbitration(self.ws, W):
                    self.fail("entered")
                self.assertEqual(caught.exception.errno, errno.EOPNOTSUPP)
        pd.require_supported_drives(self.ws)

    def test_a_claude_code_worker_is_refused_before_anything_is_made(self):
        import create_worker
        new, err = self.ws / "new", io.StringIO()
        for runtime in ("claude", None):  # None: a core that runs Claude Code
            with self.subTest(runtime=runtime), mock.patch.object(spawn_worker, "os", NtOs()), \
                    mock.patch.object(spawn_worker, "core_runtime", return_value="claude"):
                with self.assertRaisesRegex(spawn_worker.SpawnRefused, "aren't supported on Windows yet; use a Codex"):
                    spawn_worker.spawn(new, REPO, runtime=runtime)
                for more in ([], ["--dry-run"]):
                    with mock.patch.object(create_worker, "preflight"), contextlib.redirect_stderr(err), \
                            contextlib.redirect_stdout(err):
                        code = create_worker.main(["--workspace", str(new), "--repo", str(REPO), *more,
                                                   *(["--runtime", runtime] if runtime else [])])
                    self.assertEqual(code, create_worker.REFUSED)
        self.assertEqual(err.getvalue().count("use a Codex worker"), 4)
        self.assertFalse(new.exists())
        with mock.patch.object(spawn_worker, "os", types.SimpleNamespace(name="posix")):
            spawn_worker.require_creatable("claude")

    def test_a_folder_in_short_use_is_waited_for(self):
        for busy, opens in ((3, True), (99, False)):
            with self.subTest(busy=busy), windows_files(busy=busy), mock.patch("time.sleep"):
                if opens:
                    pd.held_path.folder(self.inbox).close()
                else:
                    self.assertRaises(OSError, pd.held_path.folder, self.inbox)

    def test_the_archive_is_made_pruned_and_never_followed(self):
        self.assertEqual(pd.prune_archive(self.ws, W), [], "no archive yet")
        held = pd._open_archive(str(self.inbox))
        archive = self.inbox / pd.ARCHIVE_DIR
        self.assertTrue(os.path.samefile(held, archive))
        held.close()
        old = archive / "task-1.txt"
        old.write_bytes(b"")
        os.utime(old, (1, 1))
        self.assertEqual(pd.prune_archive(self.ws, W), ["task-1.txt"])
        archive.rmdir()
        archive.write_text("a file")
        with self.assertRaises(NotADirectoryError):
            pd._open_dir(pd.ARCHIVE_DIR, str(self.inbox))
        archive.unlink()
        self.link(archive)
        with self.assertRaises(OSError) as caught:
            pd._open_archive(str(self.inbox))
        self.assertEqual(caught.exception.errno, errno.ELOOP)

    def test_the_entry_itself_is_judged(self):
        file = self.ws / "f"
        file.write_text("x")
        self.assertEqual(pd.regular_file_state(file), "regular")
        self.assertEqual(pd.regular_file_state(self.ws), "non-regular")
        self.assertEqual(pd.regular_file_state(self.ws / "none"), "absent")
        with mock.patch.object(pd.os, "lstat", side_effect=PermissionError("no")):
            self.assertEqual(pd.regular_file_state(file), "unknown")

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
        with mock.patch.object(pool_record, "os", NtOs(without=("O_NOFOLLOW",))), windows_files():
            folder = self.ws / "one" / "done" / "task-1.flag"
            folder.mkdir(parents=True)
            self.assertIs(pool_record.read_record_state(folder), pool_record.RecordState.MALFORMED)


class HeldPaths(unittest.TestCase):
    """`src/held_path.py` itself, and the copy the sparrow package has."""

    def each(self):
        for held in REAL:
            with self.subTest(held=held.__name__), windows_files(held) as kernel, \
                    tempfile.TemporaryDirectory(prefix="pool held ") as place:
                yield held, kernel, Path(place)
                self.assertFalse(kernel and kernel.open, "a handle was left open")

    def test_a_folder_is_held_by_its_real_path_and_let_go(self):
        for held, _kernel, place in self.each():
            inbox = place / "inbox"
            inbox.mkdir()
            folder = held.folder(inbox)
            self.assertTrue(os.path.samefile(folder, inbox))
            folder.confirm()
            folder.close()
            folder.close()
            (place / "file").write_text("x")
            self.assertRaises(NotADirectoryError, held.folder, place / "file")
            self.assertRaises(FileNotFoundError, held.folder, place / "none")

    def test_a_lock_file_is_made_held_and_never_a_folder(self):
        for held, _kernel, place in self.each():
            lock = held.lock_file(place / "lock")
            os.write(lock.fd, b"1")
            lock.close()
            self.assertEqual((place / "lock").read_bytes(), b"1")
            (place / "folder").mkdir()
            self.assertRaises(OSError, held.lock_file, place / "folder")

    def test_another_object_at_the_path_is_noticed(self):
        for held, kernel, place in self.each():
            lock = held.lock_file(place / "lock")
            lock._id = b"another"
            with self.assertRaises(OSError) as caught:
                lock.confirm()
            self.assertEqual(caught.exception.errno, errno.ESTALE)
            lock.close()
            if kernel:                                    # a lock file's name taken by a folder in between
                with mock.patch.object(held, "_is_folder", return_value=True), self.assertRaises(OSError):
                    held.lock_file(place / "lock")

    def test_the_nearest_folder_that_exists_names_the_drive(self):
        for held, _kernel, place in self.each():
            held.require_supported(place / "not" / "yet" / "there")
            with windows_files(held, drive="ReFS"), self.assertRaisesRegex(OSError, "isn't supported yet .ReFS"):
                held.require_supported(place / "not" / "yet")
            with windows_files(held, busy=99), mock.patch("time.sleep"):
                self.assertRaises(OSError, held.folder, place)

    def test_windows_is_asked_through_the_systems_own_library(self):
        for held, (kernel32, error) in REAL.items():
            with self.subTest(held=held.__name__):
                self.ask(held, kernel32, error)

    def ask(self, held, kernel32, error):
        k32 = mock.Mock()
        with mock.patch.object(ctypes, "WinDLL", lambda *a, **k: k32, create=True):
            self.assertIs(kernel32.__wrapped__(), k32)
        self.assertEqual(len(k32.CreateFileW.argtypes), 7)
        k32.configure_mock(**{f"{call}.return_value": 0 for call in (
            "GetFileInformationByHandleEx", "GetFinalPathNameByHandleW", "GetVolumeInformationByHandleW")})
        with mock.patch.object(ctypes, "get_last_error", lambda: 5, create=True), \
                mock.patch.object(ctypes, "FormatError", lambda code: "Access is denied. ", create=True), \
                mock.patch.object(held, "_kernel32", lambda: k32), mock.patch.object(held, "_error", error):
            for ask in (lambda: held._ask(1, 9, 8, "p"), lambda: held._real_path(1, "p"),
                        lambda: held._require_ntfs(1, "p")):
                with self.assertRaises(OSError) as caught:
                    ask()
                self.assertEqual(caught.exception.strerror, "Access is denied.")


class RecordReader(unittest.TestCase):
    """`pool_record` on Windows, in the skill and in the copy the sparrow package has."""

    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="pool records "))
        self.addCleanup(shutil.rmtree, self.ws, True)
        self.readers = [(pool_record, pd.held_path), (COPY.pool_record, COPY.held_path)]

    def record(self, where, worker):
        path = where / "workers" / worker / "done" / "task-1.flag"
        path.parent.mkdir(parents=True)
        path.write_text("")
        return path

    def link(self, at, to):
        if os.name != "nt":
            at.symlink_to(to, target_is_directory=True)
        else:
            import _winapi
            _winapi.CreateJunction(str(to), str(at))

    def each(self):
        for reader, held in self.readers:
            with self.subTest(reader=reader.__name__), windows_files(held), \
                    mock.patch.object(reader, "os", NtOs(without=("O_NOFOLLOW",))), \
                    tempfile.TemporaryDirectory(dir=self.ws) as place:
                yield reader, held, Path(place)

    def test_a_record_is_a_file_of_its_own(self):
        for reader, _held, place in self.each():
            path, state = self.record(place, "one"), reader.RecordState
            self.assertIs(reader.read_record_state(path), state.PRESENT)
            self.assertIs(reader.read_record_state(path.with_name("task-2.flag")), state.ABSENT)
            self.assertIs(reader.read_record_state(place / "workers" / "two" / "done" / "task-1.flag"), state.ABSENT)
            self.link(place / "elsewhere", place / "workers")       # the workspace itself may be behind one
            self.assertIs(reader.read_record_state(place / "elsewhere" / "one" / "done" / "task-1.flag"), state.PRESENT)

    def test_a_workers_folder_or_done_that_is_a_link_credits_nobody(self):
        for reader, _held, place in self.each():
            self.record(place, "one")
            self.link(place / "workers" / "two", place / "workers" / "one")
            (place / "workers" / "three").mkdir()
            self.link(place / "workers" / "three" / "done", place / "workers" / "one" / "done")
            for worker in ("two", "three"):
                with self.assertRaises(OSError) as caught:
                    reader.read_record_state(place / "workers" / worker / "done" / "task-1.flag")
                self.assertEqual(caught.exception.errno, errno.ELOOP)

    def test_a_name_that_differs_only_in_case_is_another_place(self):
        for reader, held, place in self.each():
            path, real = self.record(place, "one"), held._real_path
            with mock.patch.object(held, "_real_path", lambda handle, asked: real(handle, asked).replace("done", "DONE")), \
                    self.assertRaises(OSError) as caught:
                reader.read_record_state(path)
            self.assertEqual(caught.exception.errno, errno.ELOOP)

    def swapped(self, held, swap):
        """`swap` runs right before the record itself is opened."""
        real, done = held._open, []

        def opened(path, access, *rest, **kw):
            if access == held._READ and not done:
                done.append(swap())
            return real(path, access, *rest, **kw)
        return mock.patch.object(held, "_open", opened)

    def test_a_folder_swapped_for_a_link_before_the_open(self):
        for reader, held, place in self.each():
            self.record(place, "one")
            path = self.record(place, "two")

            def swap():
                path.parents[1].rename(place / "moved")
                self.link(path.parents[1], place / "workers" / "one")
            with self.swapped(held, swap), self.assertRaises(OSError) as caught:
                reader.read_record_state(path)
            self.assertEqual(caught.exception.errno, errno.ELOOP)

    def test_a_record_swapped_for_a_link_before_the_open(self):
        for reader, held, place in self.each():
            others, path = self.record(place, "one"), self.record(place, "two")

            def swap():
                path.unlink()
                try:
                    path.symlink_to(others)
                except OSError:
                    self.skipTest("no right to make a symlink here")
            with self.swapped(held, swap), self.assertRaises(OSError) as caught:
                reader.read_record_state(path)
            self.assertEqual(caught.exception.errno, errno.ELOOP)

    def test_a_record_replaced_while_it_was_open_is_read_again(self):
        for reader, held, place in self.each():
            path, real, lost = self.record(place, "one"), held._real_path, ["a file that is gone"]

            def name(handle, asked):
                said = real(handle, asked)
                return lost.pop() if lost and said.endswith("task-1.flag") else said
            with mock.patch.object(held, "_real_path", name):
                self.assertIs(reader.read_record_state(path), reader.RecordState.PRESENT)
            self.assertEqual(lost, [])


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

    def test_the_lane_and_the_watcher_run_a_python_handler_with_the_same_python(self):
        watcher = (REPO / "src/watch-tasks-stream.sh").read_text(encoding="utf-8")
        start = watcher.index("if ! sutando_host_windows || [ ! -f")
        choose = watcher[start:watcher.index("\nfi\n", start) + 4]
        case = next(line for line in watcher.splitlines() if 'in *.[pP][yY])' in line)
        with tempfile.TemporaryDirectory() as d:
            one, two = (Path(d) / name for name in ("one python", "two python"))
            one.write_bytes(b""), two.write_bytes(b"")
            for env, want in (({"SUTANDO_PY_BIN": one.as_posix(), "SUTANDO_PY": two.as_posix()}, one),
                              ({"SUTANDO_PY": two.as_posix()}, two),
                              ({"SUTANDO_PY_BIN": d + "/gone", "SUTANDO_PY": two.as_posix()}, two)):
                for handler, direct in (("/h/ROUTE.PY", False), ("/h/route.py", False), ("/h/route.sh", True)):
                    with self.subTest(env=env, handler=handler), mock.patch.dict(os.environ, env), \
                            mock.patch.object(worker_lane, "os", NtOs()):
                        # `require_python` takes SUTANDO_PY first (scripts/python-binary.sh).
                        got = subprocess.run([worker_lane_bash(), "-c", (
                            'sutando_host_windows() { return 0; }; require_python() { printf %s "$SUTANDO_PY"; }\n'
                            f'__REPO_ROOT=r\n{choose}handler="$1"; HANDLER_COMMAND=("$handler")\n{case}\n'
                            'printf "%s\\n" "${HANDLER_COMMAND[@]}"'), "x", handler],
                            capture_output=True, text=True, env=hermetic_env(**env))
                        lane = worker_lane.handler_runner(handler)
                        self.assertEqual(got.stdout.splitlines(), [*([] if direct else [want.as_posix()]), handler],
                                         got.stderr)
                        self.assertEqual(lane, [worker_lane_bash()] if direct else [want.as_posix()])

    def test_with_no_python_named_the_lane_asks_the_watchers_own_resolver(self):
        found = subprocess.run([worker_lane_bash(), "-c", '. "$1/scripts/python-binary.sh"; resolve_python "$1"', "x",
                                REPO.as_posix()], capture_output=True, text=True, env=hermetic_env()).stdout
        none = mock.patch.dict(os.environ, {"SUTANDO_PY_BIN": "", "SUTANDO_PY": ""})
        for answer, want in ((None, found), (OSError("no shell"), sys.executable),
                             (subprocess.CompletedProcess([], 1, b"", b""), sys.executable)):
            worker_lane._resolved_python.cache_clear()
            self.addCleanup(worker_lane._resolved_python.cache_clear)
            how = {"side_effect": answer} if isinstance(answer, Exception) else {"return_value": answer}
            with none, mock.patch.object(worker_lane.subprocess, "run", **how) if answer else contextlib.nullcontext():
                got = worker_lane.handler_python()
            self.assertTrue(os.path.samefile(got, want) if os.name != "nt" else os.path.isfile(got), (got, want))

    def test_a_handler_with_an_accent_in_its_path_is_found_in_any_locale(self):
        with tempfile.TemporaryDirectory() as d:
            handler = Path(d) / "caf\u00e9 \u4e2d" / "route.sh"
            handler.parent.mkdir()
            handler.write_text("#!/bin/sh\n", encoding="utf-8")
            handler.chmod(0o755)
            (Path(d) / "c.json").write_text('{"handler": "%s"}' % handler.as_posix(), encoding="utf-8")
            for locale in ("C", "en_US.ISO8859-1", "en_US.UTF-8"):
                got = subprocess.run([worker_lane_bash(), "-c", '. "$1"; read_task_event_handler_config "$2"', "x",
                                      (REPO / "src/agent/task-event-handler-lookup.sh").as_posix(),
                                      (Path(d) / "c.json").as_posix()], capture_output=True,
                                     env=hermetic_env(LC_ALL=locale, SUTANDO_PY_BIN=Path(sys.executable).as_posix()))
                self.assertEqual((got.returncode, got.stdout), (0, handler.as_posix().encode() + b"\n"), (locale, got.stderr))

    def test_only_an_exact_1_lets_a_worker_act_as_the_core(self):
        helper = (REPO / "skills/worker-pool/scripts/worker-mcp-credential.sh").as_posix()
        for answer, passed in (("1", True), ("", False), ("0", False), ("11", False), ("1 x", False),
                               ("Traceback", False), ("warning\n1", False)):
            # "python": the first call answers, the second shows the arguments it was given.
            script = ('. "$1"; py() { case "$1" in -c) printf "%s" "$ANSWER" ;; *) printf "%s\n" "$@" ;; esac; }\n'
                      'worker_mcp_credential /r py w')
            got = subprocess.run([worker_lane_bash(), "-c", script, "x", helper], capture_output=True, text=True,
                                 env=hermetic_env(ANSWER=answer))
            self.assertEqual("--allow-core" in got.stdout.split(), passed, (answer, got.stdout, got.stderr))


def worker_lane_bash() -> str:
    from util_paths import bash_exe
    return bash_exe()


if __name__ == "__main__":
    unittest.main()
