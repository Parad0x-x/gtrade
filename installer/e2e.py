"""Installs dist/gtrade-Setup.exe into a throwaway profile on this PC and uses it. A simulation, not a second PC.

Python and Node.js are off PATH, the account API is a fake, and the real Coinbase price feeds are used. Windows Settings and startup
entries are per login, so it refuses to run where gtrade is really installed. Run: python installer/e2e.py
"""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import winreg
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

HERE = Path(__file__).resolve().parent
SETUP = HERE / "dist" / "gtrade-Setup.exe"
RUN = r"Software\Microsoft\Windows\CurrentVersion\Run"
APPS = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\gtrade"


def value(key, name):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
            return winreg.QueryValueEx(k, name)[0]
    except FileNotFoundError:
        return None


def check(what, ok):
    print(("ok    " if ok else "FAIL  ") + what, flush=True)
    if not ok:
        raise SystemExit(1)


def until(test, seconds=90):
    end = time.time() + seconds
    while time.time() < end:
        try:
            if out := test():
                return out
        except (OSError, ValueError, KeyError, IndexError):
            pass
        time.sleep(1)
    return None


def main():
    if value(APPS, "DisplayName") or value(RUN, "gtrade"):
        sys.exit("gtrade is installed for this login. Uninstall it before running this.")
    # A space and a non-English letter, like a real person's Windows folder.
    home = Path(tempfile.mkdtemp(prefix="hd e2e Zoë "))
    local, roaming = home / "Local", home / "Roaming"
    for d in (local, roaming / "Microsoft/Windows/Start Menu/Programs", home / "Temp"):
        d.mkdir(parents=True)
    windows = os.environ["SYSTEMROOT"]
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("PYTHON", "NODE", "TELEGRAM"))} | {
        "LOCALAPPDATA": str(local), "APPDATA": str(roaming), "TEMP": str(home / "Temp"), "TMP": str(home / "Temp"),
        "PATH": f"{windows}\\System32;{windows}", "FAKE_PUBLIC_KEY": str(home / "public.pem"),
        "NODE_OPTIONS": f"--import={(HERE / 'fake-coinbase.mjs').as_uri()}"}
    check("Python and Node.js are not on PATH", not any(shutil.which(x, path=env["PATH"]) for x in ("python", "node")))
    program, data = local / "Programs/gtrade", local / "gtrade"
    exe = program / "gtrade.exe"

    def setup():
        check("setup finishes", subprocess.run([SETUP, "/quiet"], env=env, timeout=180).returncode == 0)

    def start():
        # The exact command Windows runs at login.
        subprocess.Popen(value(RUN, "gtrade"), env=env)
        check("page answers", until(lambda: b"gtrade" in urlopen(url() + "/", timeout=3).read()))

    def url():
        return "http://127.0.0.1:" + (data / "port.txt").read_text()

    def state():
        return json.load(urlopen(url() + "/api/state", timeout=10))

    def post(path, body):
        try:
            return json.load(urlopen(Request(url() + path, json.dumps(body).encode(), {"X-Hedge-Desk": "1"}), timeout=60))
        except HTTPError as e:
            return json.load(e)

    def stop():
        # What an update does: ask the app to quit. The menu's Quit ends the same way.
        subprocess.run(["powershell", "-NoProfile", "-Command",
                        "[Threading.EventWaitHandle]::OpenExisting('Local\\gtrade-quit').Set()"], check=True, capture_output=True)
        address = url()

        def gone():
            try:
                urlopen(address, timeout=2).close()
            except HTTPError:
                return False
            except OSError:
                return True
        check("the app and its Python stop", until(gone, 30))

    def uninstall(*extra):
        subprocess.run([exe, "/uninstall", "/quiet", *extra], env=env, timeout=60)
        check("uninstall removes the program, Windows entry and startup", until(
            lambda: not program.exists() and not value(APPS, "DisplayName") and not value(RUN, "gtrade") and not list(roaming.rglob("*.lnk")), 60))

    try:
        setup()
        check("Windows entry, startup and Start menu are there", value(APPS, "DisplayName") == "gtrade" and value(RUN, "gtrade")
              and list(roaming.rglob("gtrade.lnk")))
        start()
        s = until(lambda: (s := state())["marks"] and s)
        check("first poll worked, on live prices", s and s["status"]["error"] is None)
        check("paper, rules engine, sample coins, trading off", s["settings"]["mode"] == "PAPER" and s["settings"]["engine"] == "rules"
              and s["connections"]["sample"] and not s["connections"]["trading"] and not s["connections"]["auto"])
        check("the Grok Bot link is left out", not s["connections"]["grok"] and not list(program.rglob("grokbot*")))

        make = ("const{generateKeyPairSync:g}=require('crypto');const k=g('ec',{namedCurve:'P-256'});require('fs').writeFileSync(process.argv[1],"
                "k.publicKey.export({type:'spki',format:'pem'}));console.log(k.privateKey.export({type:'sec1',format:'pem'}))")
        pem = subprocess.run([program / "node/node.exe", "-e", make, env["FAKE_PUBLIC_KEY"]], capture_output=True, text=True,
                             env={k: v for k, v in env.items() if k != "NODE_OPTIONS"}, check=True).stdout
        key = json.dumps({"name": "organizations/fake/apiKeys/fake", "privateKey": pem})
        check("fake view-only Coinbase key connects", post("/api/connect/coinbase", {"key": key}) == {"ok": True})
        s = until(lambda: (s := state())["marks"] and s)
        check("holdings come from the fake account", s and set(s["marks"][-1]["holdings"]) == {"BTC", "ETH"})
        check("key is encrypted on disk", "PRIVATE" not in (data / "connections.json").read_text())
        check("trading is refused without 72 hours", "72 hours" in post("/api/connect/trading", {"key": key, "confirm": "LIVE ON"}).get("error", ""))
        count = len(s["marks"])

        stop()
        start()
        s = until(lambda: len((s := state())["marks"]) > count and s)
        check("history and connection survive a restart", s and s["connections"]["coinbase"])
        count = len(s["marks"])

        setup()  # Over the running app, like a real update.
        start()
        s = until(lambda: len((s := state())["marks"]) > count and s)
        check("history and connection survive an update", s and s["connections"]["coinbase"])

        tray = subprocess.run(["powershell", "-NoProfile", "-Command",
                               f"(Get-Process gtrade | ? Path -eq '{exe}').Id"], capture_output=True, text=True).stdout.split()
        check("one tray app is running", len(tray) == 1)
        subprocess.run(["taskkill", "/f", "/pid", tray[0]], check=True, capture_output=True)
        check("a crash of the tray app leaves no Python behind", until(lambda: not subprocess.run(
            ["powershell", "-NoProfile", "-Command", f"Get-Process python -EA 0 | ? Path -like '{program}*'"], capture_output=True).stdout.strip(), 20))
        start()

        uninstall()
        books = list(data.glob("desk-coinbase-*.db"))
        check("uninstall kept the history and the connection", len(books) == 1 and (data / "connections.json").exists())
        db = sqlite3.connect(books[0])
        check("kept history is readable", db.execute("SELECT count(*) FROM snapshots").fetchone()[0] >= count)
        db.close()

        setup()
        start()
        check("reinstall picks up the kept data", state()["connections"]["coinbase"])
        uninstall("/deletedata")
        check("uninstall deletes the data when asked", until(lambda: not data.exists(), 30))
    finally:
        if exe.exists():
            subprocess.run([exe, "/uninstall", "/quiet", "/deletedata"], env=env)
            until(lambda: not program.exists(), 40)
        if (data / "desk.log").exists():
            print((data / "desk.log").read_text(encoding="utf-8")[-2000:])
        shutil.rmtree(home, ignore_errors=True)
    print("All passed.")


if __name__ == "__main__":
    main()
