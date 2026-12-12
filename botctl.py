"""Single-instance supervisor and local lifecycle commands for TON Lease."""
from __future__ import annotations

import fcntl
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import threading
import time

from config import load_settings

ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)
SETTINGS = load_settings()
DATA = SETTINGS.data_dir
DATA.mkdir(parents=True, exist_ok=True)
PYTHON = str(ROOT / '.venv/bin/python')


def process_pid(name: str, marker: bytes) -> int | None:
    try:
        pid = int((DATA / name).read_text())
        if Path(f'/proc/{pid}/cwd').resolve() == ROOT and marker in Path(f'/proc/{pid}/cmdline').read_bytes():
            return pid
    except (OSError, ValueError):
        pass
    return None


def bot_locked() -> bool:
    with open(DATA / 'bot.lock', 'a+') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return False
        except BlockingIOError:
            return True


def run() -> None:
    os.umask(0o077)
    lock = open(DATA / 'supervisor.lock', 'a+')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit('Supervisor already running.')
    if bot_locked():
        raise SystemExit('A bot is already running without this supervisor; stop it first.')
    (DATA / 'supervisor.pid').write_text(str(os.getpid()))
    stop = threading.Event()
    child = None

    def request_stop(*_args):
        stop.set()
        if child is not None and child.poll() is None:
            child.terminate()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    delay = 3
    SETTINGS.log_dir.mkdir(parents=True, exist_ok=True)
    try:
        while not stop.is_set():
            began = time.monotonic()
            with open(SETTINGS.log_dir / 'process.log', 'ab') as log:
                child = subprocess.Popen([PYTHON, '-u', 'main.py'], cwd=ROOT,
                                         stdin=subprocess.DEVNULL, stdout=log, stderr=log)
                (DATA / 'process.pid').write_text(str(child.pid))
                if stop.is_set():
                    child.terminate()
                code = child.wait()
            if stop.is_set():
                break
            print(f'Bot exited ({code}); restarting in {delay}s.', flush=True)
            stop.wait(delay)
            delay = 3 if time.monotonic() - began > 300 else min(delay * 2, 60)
    finally:
        (DATA / 'supervisor.pid').unlink(missing_ok=True)
        lock.close()


def stop() -> None:
    owner = process_pid('supervisor.pid', b'botctl.py')
    child = process_pid('process.pid', b'main.py')
    if owner:
        os.kill(owner, signal.SIGTERM)
    elif child:
        os.kill(child, signal.SIGTERM)
    for _ in range(90):
        if not bot_locked() and process_pid('supervisor.pid', b'botctl.py') is None:
            print('Stopped.')
            return
        time.sleep(0.5)
    raise SystemExit('Graceful stop not finished; no forced kill performed.')


def start() -> None:
    if process_pid('supervisor.pid', b'botctl.py'):
        print('Supervisor already running.')
        return
    if bot_locked():
        raise SystemExit('Bot already running without supervisor. Use restart.')
    SETTINGS.log_dir.mkdir(parents=True, exist_ok=True)
    with open(SETTINGS.log_dir / 'supervisor.log', 'ab') as log:
        proc = subprocess.Popen([PYTHON, '-u', 'botctl.py', 'run'], cwd=ROOT,
                                stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    for _ in range(40):
        if bot_locked():
            print('Bot running under supervisor.')
            return
        if proc.poll() is not None:
            raise SystemExit('Supervisor exited; inspect data/logs/supervisor.log.')
        time.sleep(0.5)
    raise SystemExit('Supervisor started; bot startup not yet confirmed.')


def main() -> None:
    mode = sys.argv[1] if len(sys.argv) > 1 else 'status'
    if mode == 'run':
        run()
    elif mode == 'start':
        start()
    elif mode == 'stop':
        stop()
    elif mode == 'restart':
        if SETTINGS.database_path.exists():
            conn = sqlite3.connect(f'file:{SETTINGS.database_path}?mode=ro', uri=True)
            try:
                busy = conn.execute("SELECT COUNT(*) FROM rental_orders WHERE status IN ('paid','sending')").fetchone()[0]
            finally:
                conn.close()
            if busy:
                raise SystemExit('Payment fulfillment in progress; restart deferred.')
        stop()
        start()
    elif mode == 'status':
        print('Bot:', 'running' if bot_locked() else 'stopped')
        print('Supervisor:', 'running' if process_pid('supervisor.pid', b'botctl.py') else 'stopped')
    else:
        raise SystemExit('Usage: botctl.py start|stop|restart|status|run')


if __name__ == '__main__':
    main()
