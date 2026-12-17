"""Recolector de ATC de VATSIM para VATSIM Route Planner.

Cada ejecución lee el feed en vivo de VATSIM cada INTERVAL segundos durante DURATION segundos y
guarda, por sesión de controlador (callsign + hora de logon):
  callsign, cid, facility, frequency, logon, first_seen, last_seen, snapshots, text
en data/sessions/AAAA-MM.csv (mes del logon). No guarda nombres.

`text` es el texto del controlador (controller info), donde a veces dicen
"I control CHA, GSO, AGS" o "no top-down": sirve para modelar el top-down real.
`frequency` 199.998 = conectado sin dar servicio.

Solo biblioteca estándar de Python.
"""
import csv, gzip, io, json, os, sys, time, urllib.request
from datetime import datetime, timezone
from pathlib import Path

FEED = "https://data.vatsim.net/v3/vatsim-data.json"
INTERVAL = int(os.environ.get("INTERVAL", 120))
DURATION = int(os.environ.get("DURATION", 55 * 60))
DATA = Path(__file__).parent / "data" / "sessions"
COLS = ["callsign", "cid", "facility", "frequency", "logon", "first_seen", "last_seen", "snapshots", "text"]


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fetch():
    req = urllib.request.Request(FEED, headers={"User-Agent": "vatsim-atc-collector (personal route planner)",
                                                "Accept-Encoding": "gzip"})
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read()
        if r.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
    return json.loads(raw)


def month_of(logon):
    return (logon or "")[:7] or time.strftime("%Y-%m", time.gmtime())


def load(month):
    f = DATA / f"{month}.csv"
    if not f.exists():
        return {}
    with open(f, newline="", encoding="utf-8") as fh:
        return {(r["callsign"], r["logon"]): r for r in csv.DictReader(fh)}


def save(month, rows):
    DATA.mkdir(parents=True, exist_ok=True)
    f = DATA / f"{month}.csv"
    tmp = f.with_suffix(".tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=COLS)
        w.writeheader()
        for r in sorted(rows.values(), key=lambda r: (r["logon"], r["callsign"])):
            w.writerow(r)
    tmp.replace(f)


def main():
    t_end = time.time() + DURATION
    books, n_ok, n_err = {}, 0, 0
    while True:
        t0 = time.time()
        try:
            live = fetch()
            now = iso(t0)
            for c in live.get("controllers", []):
                if c.get("facility", 0) <= 0:
                    continue
                logon = (c.get("logon_time") or "")[:19] + "Z"
                m = month_of(logon)
                if m not in books:
                    books[m] = load(m)
                k = (c["callsign"], logon)
                text = " | ".join(x.strip() for x in (c.get("text_atis") or []) if x and x.strip())[:600]
                r = books[m].get(k)
                if r is None:
                    r = books[m][k] = dict(callsign=c["callsign"], cid=c.get("cid", ""), facility=c.get("facility", ""),
                                           frequency=c.get("frequency", ""), logon=logon, first_seen=now,
                                           last_seen=now, snapshots=0, text=text)
                r["last_seen"] = now
                r["frequency"] = c.get("frequency", r["frequency"])   # puede pasar de 199.998 a la real
                r["snapshots"] = int(r["snapshots"]) + 1
                if text:
                    r["text"] = text
            n_ok += 1
        except Exception as ex:  # red caída, feed lento: se reintenta en la próxima vuelta
            n_err += 1
            print(f"{iso(t0)} error: {ex}", file=sys.stderr)
        if time.time() + INTERVAL > t_end:
            break
        time.sleep(max(1, INTERVAL - (time.time() - t0)))
    for m, rows in books.items():
        save(m, rows)
    print(f"lecturas ok={n_ok} errores={n_err} meses={sorted(books)} "
          f"sesiones={sum(len(v) for v in books.values())}")
    return 0 if n_ok else 1


if __name__ == "__main__":
    sys.exit(main())
