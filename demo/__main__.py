"""Run with python -m demo from the source checkout."""
import sys
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread

from waitress import create_server

from ap_agent.database import Database
from ap_agent.workspace_payments import monitor
from . import build


def tick(path, stop):
    while not stop.wait(4):
        with closing(Database(path)) as store:
            monitor(store)  # Local mock jobs only.


def main():
    if len(sys.argv) != 1:
        raise SystemExit("The offline demonstration takes no arguments.")
    with TemporaryDirectory(prefix="ap-demo-") as tmp:
        app, path = build(Path(tmp))
        server = create_server(app, host="127.0.0.1", port=8750)
        stop = Event()
        worker = Thread(target=tick, args=(path, stop), daemon=True)
        worker.start()
        print("Offline Payables Desk at http://127.0.0.1:8750/ | Ctrl+C to end this session", flush=True)
        try:
            server.run()
        finally:
            stop.set()
            worker.join()
            server.close()


if __name__ == "__main__":
    main()
