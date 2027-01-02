#!/usr/bin/env python3
"""Which process serves a worker's session on Windows, recorded so that its end can be proven.

The Windows multiplexer runs one server process per session and leaves one too busy to answer out of its
session list. The launcher records here that it is about to start one, then the server's process number
with its start time, each time with the run it is for. Only the end of the process recorded for the
worker's latest run means "gone"; a damaged record, or one of an earlier run, is unknown.

    worker_server.py --workspace W --worker ID starting | started PID"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "src"))

import windows_process  # noqa: E402
import worker_identity as wi  # noqa: E402

NEVER_STARTED, ENDED = "never-started", "ended"
_SYSTEM = 4  # the kernel's own process: its start time tells one run of Windows from the next


def _path(workspace, worker_id: str) -> Path:
    return wi.worker_dir(workspace, worker_id) / "tmux-server.json"


def _whole(value) -> bool:
    """Whether a saved or reported number can be a process number or a start time."""
    return type(value) is int and value > 0


def _windows_started():
    start = windows_process.creation_usec(_SYSTEM)[1]
    return start if _whole(start) else None


def _runs(workspace, worker_id: str) -> list:
    """The ids of this worker's runs, oldest first."""
    return [row["incarnation_id"] for row in wi.incarnations(workspace, worker_id)]


def _save(workspace, worker_id: str, state: str, run=None, **proof) -> None:
    last = (_runs(workspace, worker_id) or [None])[-1]
    record = {"state": state, "run": run or last, **({"after": last} if run else {}), **proof}
    for left in reversed(range(6)):
        try:
            return wi._write(_path(workspace, worker_id), record)
        except PermissionError:  # a reader has the file open: Windows does not replace it then
            if not left:
                raise
            time.sleep(0.05)


def never_started(workspace, worker_id: str) -> None:
    """A new worker: nothing was launched for it yet."""
    _save(workspace, worker_id, NEVER_STARTED)


def starting(workspace, worker_id: str, run=None) -> None:
    """Before the session is made: from here on a server may run, whether or not its number gets saved.
    `run` names a run that is about to be registered; without it, this is for the latest one."""
    _save(workspace, worker_id, "starting", run, windows_started=_windows_started())


def started(workspace, worker_id: str, pid: int) -> bool:
    """Save the server's number and start time, or that it has ended already; False when Windows does not say."""
    listed, began = windows_process.creation_usec(pid)
    if listed is None or listed and not _whole(began):
        return False
    if listed:
        _save(workspace, worker_id, "started", pid=pid, began=began)
    else:
        _save(workspace, worker_id, ENDED)
    return True


def gone(workspace, worker_id: str) -> "bool | None":
    """Whether the recorded server has ended; None when that cannot be told."""
    try:
        record = json.loads(_path(workspace, worker_id).read_text(encoding="utf-8"))
        state, run, runs = record["state"], record["run"], _runs(workspace, worker_id)
        # A start is recorded before its run is registered, so one cut off in between names the run that was to follow the latest.
        cut_off = (state == "starting" and isinstance(run, str) and run and run not in runs
                   and "after" in record and record["after"] == (runs or [None])[-1])
        if not cut_off and (not runs or run != runs[-1]):
            return None
        if state == "started":
            pid, before = record["pid"], record["began"]
            if not (_whole(pid) and _whole(before)):
                return None
            listed, now = windows_process.creation_usec(pid)
            if listed is False:
                return True
            return now != before if listed is True and _whole(now) else None
        if state == "starting":
            before, now = record["windows_started"], _windows_started()
            return True if _whole(before) and now and before != now else None  # Windows was restarted since
        return True if record in ({"state": NEVER_STARTED, "run": run}, {"state": ENDED, "run": run}) else None
    except (AttributeError, OSError, ValueError, KeyError, TypeError, wi.IdentityError):
        return None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--workspace", required=True)
    ap.add_argument("--worker", required=True)
    ap.add_argument("what", choices=("starting", "started"))
    ap.add_argument("pid", nargs="?", type=int, default=0)
    a = ap.parse_args(argv)
    try:
        if a.what == "starting":
            starting(a.workspace, a.worker)
        elif not started(a.workspace, a.worker, a.pid):
            print(f"worker-server: Windows does not say whether process {a.pid} runs", file=sys.stderr)
            return 1
    except OSError as e:
        print(f"worker-server: not saved: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
