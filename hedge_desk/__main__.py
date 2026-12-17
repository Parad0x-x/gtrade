import argparse
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

from . import coach
from .book import confirm_flat, connect, report
from .desk import poll
from .strategy import Settings


def main():
    parser = argparse.ArgumentParser(description="Local spot hedge proposals, never orders.")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("once", "run", "report", "flat", "app", "coach"):
        command = commands.add_parser(name)
        command.add_argument("--db", default="hedge.db")
        if name in ("once", "run", "app"):
            command.add_argument("--portfolio", default="portfolio.csv")
        if name in ("once", "run", "app", "coach"):
            command.add_argument("--settings", default="settings.txt")
        if name == "app":
            command.add_argument("--host", default="127.0.0.1")
            command.add_argument("--port", type=int, default=8040)
        if name == "flat":
            command.add_argument("opening_id", type=int, help="LIVE opening ID from report")
    args = parser.parse_args()
    coach.MODEL = Path(args.db).with_name(coach.MODEL.name)  # Data stays with the book, never in the program folder.
    try:
        with closing(connect(args.db)) as db:
            now = int(time.time())
            if args.command == "report":
                report(db, now)
                return 0
            if args.command == "flat":
                if not sys.stdin.isatty() or input("No hedge remains? Type FLAT: ") != "FLAT":
                    raise ValueError("Slot unchanged")
                confirm_flat(db, args.opening_id)
                return 0
            settings = Settings.load(args.settings)
            if args.command == "coach":
                model = coach.train(args.db, settings)
                print(f"Learned from {model['days']:,} market days of {model['coins']} coins and {model['own_days']} of the desk's own days.")
                print("Growth against never hedging, on years it had not seen, after fees:")
                for t in model["tests"]:
                    print(f"  year to {t['to']}: coach {t['coach']:+.1f}%, simple rules {t['rules']:+.1f}%, always hedged {t['always']:+.1f}%")
                print("Passed." if model["passed"] else "Not proven: it must beat no hedge, the rules and always hedging. Grok is told to treat it as a hint.")
                return 0
            if args.command == "app":
                from .app import serve
                return serve(args.db, settings, args.portfolio, args.host, args.port)
            while True:
                began = time.monotonic()
                if not poll(db, settings, args.portfolio):
                    return 1
                if args.command == "once":
                    return 0
                time.sleep(max(0, settings.poll_s - (time.monotonic() - began)))
    except (OSError, ValueError, sqlite3.Error, EOFError) as exc:
        print(f"Stopped: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
