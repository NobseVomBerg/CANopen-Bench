"""Run with:  python -m canopen_bench  [--host 0.0.0.0] [--port 8000]

Hardware adapters (CPC-USB / IXXAT / PCAN) talk to the bus via
python-can/canopen; pick the adapter on the Setup page. Demo mode needs no
hardware — it generates virtual DUTs from the uploaded EDS files. The
CPC-USB adapter's driver package, cob-cpcusb, comes with the install.
"""
import argparse
import os
import signal
import socket
import sys
import time
from pathlib import Path

import uvicorn

from . import usersettings
from .app import create_app

#: How long uvicorn may wait for open connections when stopping. The state
#: channel is a WebSocket per browser tab, and a tab left open on another
#: screen never closes it — with uvicorn's default of "wait as long as it
#: takes", Ctrl+C began a shutdown that never ended. The process stayed
#: alive holding the supply's serial port, so the next start reported no
#: power supply found, and the way out was the task manager.
SHUTDOWN_S = 5

def default_host() -> str:
    """Both loopback addresses where the machine has two. A browser asks for
    ``localhost`` on ::1 first, and on Windows a refused connect there takes
    2 s before 127.0.0.1 gets its turn — per new connection. Where ::1 cannot
    be bound an older Python refuses to listen on ``localhost`` at all, hence
    the look first."""
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as probe:
            probe.bind(("::1", 0))
    except OSError:
        return "127.0.0.1"
    return "localhost"


#: Name of the lock file inside a data folder. Dot-prefixed, so it stays out
#: of the workspace list (Bench._workspace_names skips those).
LOCK_NAME = ".bench.lock"

#: Held open for the lifetime of the process: the lock lives on the open
#: file, so the operating system drops it the moment the process is gone,
#: crash and kill included — there is no stale lock to clean up and no pid
#: to test for liveness. Module level rather than a local in main(), or the
#: garbage collector closes the file and hands the folder to the next
#: starter while this bench is still running.
_lock_handle = None


def _lock(f) -> None:
    """Exclusive, non-blocking lock, per open file rather than per process.

    Both calls below lock a single open file rather than the process, so a
    second attempt from *this* process is refused the same way another
    process would be — which is what makes it testable without spawning
    one. POSIX ``lockf`` would not: its record locks belong to the process,
    so a second claim inside one test run would quietly succeed.
    """
    if os.name == "nt":
        import msvcrt
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def claim_data_folder(root: Path) -> int | None:
    """Claim a data folder for this process. None if it is ours now,
    otherwise the pid of the bench already holding it (0 if unreadable).

    Two benches on one data folder share a database, a plugin directory and
    whatever hardware is plugged into the machine. The damage is not loud:
    the second one to start takes the serial port, and the first one's
    search then finds nothing and reports "no known power supply found" —
    which sends the reader to the cable, the port and the instrument, when
    what was wrong was that the bench was running twice.

    The HTTP port needs no guard of its own: the operating system already
    refuses the second bind. The data folder is the resource with no such
    protection, and it is also the right granularity — a release bench on
    its own folder and port is meant to run beside an everyday one.
    """
    root.mkdir(parents=True, exist_ok=True)
    f = open(root / LOCK_NAME, "a+", encoding="utf-8")
    try:
        _lock(f)
    except OSError:
        # Only the first byte is locked on Windows, so the pid behind it
        # stays readable — the message can name what to stop.
        f.seek(1)
        held = f.read().strip()
        f.close()
        return int(held) if held.isdigit() else 0
    f.seek(0)
    f.truncate()
    f.write(f"\n{os.getpid()}")   # byte 0 is the locked one, the pid follows
    f.flush()
    global _lock_handle
    _lock_handle = f
    return None


def take_over(root: Path, pid: int, timeout_s: float = 8.0) -> bool:
    """Stop the bench holding this data folder, then claim it.

    Safe to do by pid: the folder is locked, and only the process holding
    that lock ever wrote the pid behind it, so it cannot be a number the
    system has since handed to something else. That is the whole reason
    the pid lives in the lock file rather than in one of its own.

    Windows has no polite signal for this — os.kill terminates there
    whatever is passed — so the bench does not get to run its shutdown.
    It does not need to: the port and the bus are handles, and handles go
    when the process does.
    """
    if not pid:
        return False
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass    # gone already, or not ours to signal — the wait below decides
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if claim_data_folder(root) is None:
            return True
        time.sleep(0.2)
    return False


def main() -> None:
    ap = argparse.ArgumentParser(description="CANopen Bench web tool")
    ap.add_argument("--host", default=None,
                    help="address to listen on; without it the loopback addresses, 127.0.0.1 and ::1")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--data", default=None,
                    help="this start's data folder, for this start only and not remembered: "
                         "a second bench beside the everyday one, a mounted Docker volume. "
                         "Normally it is chosen under Setup > Folders")
    ap.add_argument("--db", default=None,
                    help="expert override: explicit sqlite workspace db path. Normally "
                         "workspaces live as subfolders of the data folder (Setup > Folders, "
                         "or --data) "
                         "and are selected on the Setup page. Skips the one-bench-per-data-"
                         "folder check, since there is no data folder to speak of")
    ap.add_argument("--takeover", action="store_true",
                    help="stop the bench already running on this data folder and take it "
                         "over, instead of refusing to start. What it is really for is the "
                         "one left behind by a laptop that slept: it still holds the "
                         "supply's serial port, and no other program can hand that back")
    args = ap.parse_args()

    data = Path(args.data) if args.data else None
    if not args.db:
        root = data or usersettings.data_root()
        held_by = claim_data_folder(root)
        if held_by is not None and args.takeover:
            print(f"Stopping the bench on {root.resolve()} (process {held_by}) …")
            if take_over(root, held_by):
                held_by = None
            else:
                print(f"Process {held_by} did not stop.", file=sys.stderr)
        if held_by is not None:
            who = f"as process {held_by}" if held_by else "already"
            print(f"CANopen Bench is running {who} on {root.resolve()}.\n"
                  f"Two of them share that folder's database, plugins and the hardware "
                  f"plugged into this machine.\n"
                  f"Stop that one first, or start with --takeover to stop it from here.\n"
                  f"To run both, give this one a folder and a port of its own:\n"
                  f"  canopen-bench --data <folder> --port <other port>",
                  file=sys.stderr)
            raise SystemExit(1)
        # said before anybody goes looking for a workspace in another one;
        # Setup names it too, and changes it (usersettings.data_root)
        where = "--data, this start only" if data else f"remembered in {usersettings.settings_file()}"
        print(f"CANopen Bench data folder: {root.resolve()} ({where})", flush=True)

    uvicorn.run(create_app(args.db, data=data), host=args.host or default_host(), port=args.port,
                timeout_graceful_shutdown=SHUTDOWN_S)


if __name__ == "__main__":
    main()
