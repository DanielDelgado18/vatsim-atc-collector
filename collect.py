"""Recolector de ATC de VATSIM para VATSIM Route Planner.

Cada ejecución lee el feed en vivo de VATSIM cada INTERVAL segundos durante DURATION segundos y
guarda, por sesión de controlador (callsign + hora de logon):
  callsign, cid, facility, frequency, logon, first_seen, last_seen, snapshots, text
en data/sessions/AAAA-MM.csv (mes del logon). No guarda nombres.
Además, cada 10 min las reservas de ATC (data/bookings/, por mes de inicio) y cada 30 min los
eventos (data/events/), con first_seen/last_seen para saber anticipación y cancelaciones.

`text` es el texto del controlador (controller info), donde a veces dicen
"I control CHA, GSO, AGS" o "no top-down": sirve para modelar el top-down real.
`frequency` 199.998 = conectado sin dar servicio.

Solo biblioteca estándar de Python.
"""
import csv, gzip, io, json, os, sys, time, urllib.request
from datetime import datetime, timezone
from pathlib import Path

FEED = "https://data.vatsim.net/v3/vatsim-data.json"
BOOKINGS = "https://atc-bookings.vatsim.net/api/booking"
EVENTS = "https://my.vatsim.net/api/v2/events/latest"
EVERY_BOOKINGS = 600      # s
EVERY_EVENTS = 1800       # s
INTERVAL = int(os.environ.get("INTERVAL", 120))
DURATION = int(os.environ.get("DURATION", 55 * 60))
ROOT = Path(__file__).parent / "data"
DATA = ROOT / "sessions"
COLS = ["callsign", "cid", "facility", "frequency", "logon", "first_seen", "last_seen", "snapshots", "text"]
# reservas: first_seen dice con cuánta anticipación se reservó; si last_seen queda antes de start, la borraron
BK_COLS = ["id", "callsign", "cid", "type", "start", "end", "division", "subdivision", "first_seen", "last_seen"]
EV_COLS = ["id", "name", "type", "start", "end", "airports", "organisers", "first_seen", "last_seen"]


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fetch(url=FEED):
    req = urllib.request.Request(url, headers={"User-Agent": "vatsim-atc-collector (personal route planner)",
                                                "Accept-Encoding": "gzip"})
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read()
        if r.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
    return json.loads(raw)


class Table:
    """CSV mensual con clave; carga perezosa por mes."""
    def __init__(self, folder, cols, key):
        self.dir, self.cols, self.key, self.books = ROOT / folder, cols, key, {}

    def get(self, month):
        if month not in self.books:
            f = self.dir / f"{month}.csv"
            rows = {}
            if f.exists():
                with open(f, newline="", encoding="utf-8") as fh:
                    rows = {self.key(r): r for r in csv.DictReader(fh)}
            self.books[month] = rows
        return self.books[month]

    def upsert(self, month, row, now):
        rows = self.get(month); k = self.key(row)
        old = rows.get(k)
        row["first_seen"] = old["first_seen"] if old else now
        row["last_seen"] = now
        rows[k] = row

    def save(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        for m, rows in self.books.items():
            f = self.dir / f"{m}.csv"; tmp = f.with_suffix(".tmp")
            with open(tmp, "w", newline="", encoding="utf-8") as fh:
                w = csv.DictWriter(fh, fieldnames=self.cols); w.writeheader()
                for r in sorted(rows.values(), key=lambda r: (r.get("start") or r.get("logon", ""), str(r.get("id") or r.get("callsign", "")))):
                    w.writerow({c: r.get(c, "") for c in self.cols})
            tmp.replace(f)


def collect_bookings(tbl, now):
    for b in fetch(BOOKINGS):
        start = (b.get("start") or "").replace(" ", "T")[:19] + "Z"
        end = (b.get("end") or "").replace(" ", "T")[:19] + "Z"
        tbl.upsert(start[:7], dict(id=b.get("id"), callsign=b.get("callsign", ""), cid=b.get("cid", ""),
                                   type=b.get("type", ""), start=start, end=end, division=b.get("division", ""),
                                   subdivision=b.get("subdivision", "")), now)


def collect_events(tbl, now):
    for e in (fetch(EVENTS) or {}).get("data", []):
        st = (e.get("start_time") or "")[:19] + "Z"
        aps = " ".join(a.get("icao", "") for a in e.get("airports", []) if a.get("icao"))
        org = " ".join(f"{o.get('division') or ''}/{o.get('subdivision') or ''}" for o in e.get("organisers", []) or [])
        tbl.upsert(st[:7], dict(id=e.get("id"), name=(e.get("name") or "")[:200], type=e.get("type", ""), start=st,
                                end=(e.get("end_time") or "")[:19] + "Z", airports=aps, organisers=org), now)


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
    bk = Table("bookings", BK_COLS, lambda r: str(r["id"]))
    ev = Table("events", EV_COLS, lambda r: str(r["id"]))
    last_bk = last_ev = 0
    while True:
        t0 = time.time()
        for name, every, last, fn, tbl in (("bookings", EVERY_BOOKINGS, last_bk, collect_bookings, bk),
                                           ("events", EVERY_EVENTS, last_ev, collect_events, ev)):
            if t0 - last >= every:
                try:
                    fn(tbl, iso(t0))
                except Exception as ex:
                    print(f"{iso(t0)} error {name}: {ex}", file=sys.stderr)
                if name == "bookings":
                    last_bk = t0
                else:
                    last_ev = t0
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
    bk.save(); ev.save()
    print(f"reservas={sum(len(v) for v in bk.books.values())} eventos={sum(len(v) for v in ev.books.values())} "
          f"lecturas ok={n_ok} errores={n_err} meses={sorted(books)} "
          f"sesiones={sum(len(v) for v in books.values())}")
    return 0 if n_ok else 1


def merge_from(other_root):
    """Une los CSV de otra copia de data/ (p. ej. la nuestra antes de un conflicto) con los actuales.
    Por clave se queda con la fila vista más recientemente y el first_seen más antiguo."""
    other = Path(other_root)
    specs = [("sessions", COLS, lambda r: (r["callsign"], r["logon"])),
             ("bookings", BK_COLS, lambda r: str(r["id"])),
             ("events", EV_COLS, lambda r: str(r["id"]))]
    for folder, cols, key in specs:
        for f in sorted((other / folder).glob("*.csv")):
            t = Table(folder, cols, key)
            cur = t.get(f.stem)
            with open(f, newline="", encoding="utf-8") as fh:
                for r in csv.DictReader(fh):
                    k = key(r); c = cur.get(k)
                    if c is None:
                        cur[k] = r
                    else:
                        new = dict(r if r["last_seen"] >= c["last_seen"] else c)
                        new["first_seen"] = min(r["first_seen"], c["first_seen"])
                        if "snapshots" in new:
                            new["snapshots"] = max(int(r["snapshots"] or 0), int(c["snapshots"] or 0))
                        cur[k] = new
            t.save()


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--merge":
        merge_from(sys.argv[2]); sys.exit(0)
    sys.exit(main())
