"""Sincronización con VATSIM y carga de datos locales."""
import csv, io, json, time, types, zipfile, shutil, calendar, datetime as dt
from pathlib import Path
import httpx
from . import store, topdown
from .config import (DATA, EXT, COLLECTOR, URL_HISTORY, URL_LIVE, URL_EVENTS, URL_BOOKINGS, REPOS, OURAIRPORTS,
                     HISTORY_DAYS, USER_AGENT)

HEAD = {"User-Agent": USER_AGENT, "Accept-Encoding": "gzip"}


def _ts(s):
    if not s:
        return None
    s = s.replace(" ", "T")
    if s.endswith("Z"):
        s = s[:-1]
    s = s.split(".")[0]
    return calendar.timegm(time.strptime(s[:19], "%Y-%m-%dT%H:%M:%S"))


# ---------------- histórico ----------------
def import_csv(path, progress=None):
    """Importa el CSV que ya se descargó (callsign,start,end,rating,...)."""
    rows = []
    with open(path, encoding="utf-8-sig") as f:
        r = csv.reader(f)
        next(r, None)
        for k, row in enumerate(r):
            try:
                s, e = _ts(row[1]), _ts(row[2])
            except Exception:
                continue
            if s and e:
                cid = int(row[5]) if len(row) > 5 and row[5].isdigit() else None
                rows.append((row[0], s, e, int(row[3] or 0), cid))
            if len(rows) >= 50000:
                store.xmany("INSERT OR REPLACE INTO sessions(callsign,start,end,rating,cid) VALUES(?,?,?,?,?)", rows); rows = []
                if progress: progress(k)
    if rows:
        store.xmany("INSERT OR REPLACE INTO sessions(callsign,start,end,rating,cid) VALUES(?,?,?,?,?)", rows)


def last_history_day():
    r = store.q("SELECT MAX(start) FROM sessions")
    return r[0][0]


def sync_history(client, progress=None, from_ts=None):
    """Descarga los días que faltan (desde el último día guardado hasta hoy)."""
    last = from_ts or last_history_day()
    today = dt.datetime.utcnow().date()
    start_day = (dt.datetime.utcfromtimestamp(last).date() if last else today - dt.timedelta(days=HISTORY_DAYS))
    days = [(start_day + dt.timedelta(days=i)) for i in range((today - start_day).days + 1)]
    for k, day in enumerate(days):
        offset = 0
        while True:
            params = {"start_date": f"{day}T00:00:00Z", "end_date": f"{day}T23:59:59Z", "limit": 5000, "offset": offset}
            r = client.get(URL_HISTORY, params=params, timeout=60)
            r.raise_for_status()
            j = r.json()
            items = j.get("items", [])
            rows = []
            for it in items:
                c = it.get("connection_id", {})
                s, e = _ts(c.get("start")), _ts(c.get("end"))
                if s and e:
                    cid = c.get("vatsim_id")
                    rows.append((c.get("callsign"), s, e, int(c.get("rating") or 0), int(cid) if str(cid).isdigit() else None))
            store.xmany("INSERT OR REPLACE INTO sessions(callsign,start,end,rating,cid) VALUES(?,?,?,?,?)", rows)
            offset += len(items)
            if not items or offset >= j.get("count", 0):
                break
        if progress:
            progress((k + 1) / len(days), f"Histórico de ATC: {day}")
        time.sleep(0.3)


# ---------------- diccionario de frecuencias ----------------
def load_collector_dict():
    f = COLLECTOR / "freq_dict.csv"
    if not f.exists():
        return 0
    rows = []
    with open(f, encoding="utf-8-sig") as fh:
        for r in csv.DictReader(fh):
            if r["frequency"] != topdown.NO_SVC_FREQ:
                rows.append((r["callsign"], r["frequency"], int(r.get("count") or 1), r.get("last_seen")))
    store.xmany("INSERT OR REPLACE INTO freq_dict VALUES(?,?,?,?)", rows)
    store.x("DELETE FROM freq_dict WHERE frequency=?", (topdown.NO_SVC_FREQ,))
    return len(rows)


def sync_cloud_collector(client):
    """Descarga los CSV del recolector en GitHub (data/sessions/AAAA-MM.csv) y los vuelca en
    ctl_sessions (texto y frecuencia por sesión) y en freq_dict. Re-descarga solo el mes actual y el anterior."""
    from .config import CLOUD_COLLECTOR, CLOUD_START
    y, m = map(int, CLOUD_START.split("-"))
    now = time.gmtime()
    months = []
    while (y, m) <= (now.tm_year, now.tm_mon):
        months.append(f"{y:04d}-{m:02d}"); m += 1
        if m > 12:
            y, m = y + 1, 1
    done = set((store.get_state("cloud:months") or "").split(","))
    n = 0
    for k, mo in enumerate(months):
        if mo in done and k < len(months) - 2:
            continue
        r = client.get(CLOUD_COLLECTOR.format(month=mo), timeout=60)
        if r.status_code == 404:
            continue
        r.raise_for_status()
        rows = list(csv.DictReader(io.StringIO(r.text)))
        store.xmany("INSERT OR REPLACE INTO ctl_sessions VALUES(?,?,?,?,?,?,?,?,?)",
                    [(x["callsign"], x["logon"], int(x["cid"] or 0), int(x["facility"] or 0), x["frequency"],
                      x["first_seen"], x["last_seen"], int(x["snapshots"] or 0), x["text"]) for x in rows])
        done.add(mo); n += len(rows)
    store.set_state("cloud:months", ",".join(sorted(x for x in done if x)))
    # diccionario de frecuencias: una "cuenta" por lectura en la que apareció
    store.x("""INSERT INTO freq_dict
               SELECT callsign, frequency, SUM(snapshots), MAX(last_seen) FROM ctl_sessions
               WHERE frequency != ? GROUP BY callsign, frequency
               ON CONFLICT(callsign, frequency) DO UPDATE SET
                 count=MAX(freq_dict.count, excluded.count), last_seen=MAX(freq_dict.last_seen, excluded.last_seen)""",
            (topdown.NO_SVC_FREQ,))
    return n


# ---------------- feed en vivo, eventos y bookings ----------------
def fetch_json(client, url, **kw):
    r = client.get(url, timeout=40, **kw)
    r.raise_for_status()
    return r.json()


def record_live_freqs(live):
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    rows = [(c["callsign"], c["frequency"], 1, now) for c in live.get("controllers", [])
            if c.get("facility", 0) > 0 and c.get("frequency") != topdown.NO_SVC_FREQ]
    store.xmany("""INSERT INTO freq_dict VALUES(?,?,?,?)
                   ON CONFLICT(callsign, frequency) DO UPDATE SET count=count+1, last_seen=excluded.last_seen""", rows)


def pos_type(cs):
    t = cs.upper().split("_")[-1]
    return {"DEP": "APP", "RMP": "GND"}.get(t, t)


def apply_live(engine, live):
    L = types.SimpleNamespace(live_units=set(), live_callsigns={}, live_conf={}, live_cids={}, live_since={},
                              live_td={}, live_info={}, live_logon={}, live_mismatch=set())
    for c in live.get("controllers", []):
        if c.get("facility", 0) <= 0 or c.get("frequency") == topdown.NO_SVC_FREQ:
            continue
        units, conf, _ = engine.m.units(c["callsign"], c.get("frequency"))
        L.live_td[c["callsign"]] = topdown.parse(c.get("text_atis"))
        # ¿el histórico (sin frecuencia) pone este callsign en otro sector que el feed en vivo?
        hist_u = engine.m.units(c["callsign"])[0]
        if {u for u in hist_u if u.startswith("P:")} != {u for u in units if u.startswith("P:")}:
            L.live_mismatch.add(c["callsign"])
        if _ts(c.get("logon_time")):
            L.live_logon[c["callsign"]] = _ts(c.get("logon_time"))
        L.live_info[c["callsign"]] = " ".join(c.get("text_atis") or [])[:300]
        for u in units:
            L.live_units.add(u)
            L.live_callsigns.setdefault(u, []).append(c["callsign"])
            s = _ts(c.get("logon_time"))
            if s:
                L.live_since[u] = min(L.live_since.get(u, s), s)
                if c.get("cid"):
                    L.live_cids.setdefault(u, []).append((int(c["cid"]), s))
        L.live_conf[c["callsign"]] = conf
    L.live_raw = live
    # dependencias por aeropuerto (DEL/GND/TWR/APP y ATIS)
    by = {}
    order = {"DEL": 0, "GND": 1, "TWR": 2, "APP": 3, "ATIS": 4}
    for c in live.get("controllers", []) + live.get("atis", []):
        cs = c.get("callsign", "").upper()
        t = pos_type(cs)
        if t not in order or c.get("facility", 1) == 0 and t != "ATIS":
            continue
        if t != "ATIS" and c.get("frequency") == topdown.NO_SVC_FREQ:
            continue
        icao = engine.a.resolve_airport(cs.split("_")[0])
        if not icao:
            continue
        by.setdefault(icao, []).append(dict(type=t, callsign=cs, frequency=c.get("frequency"),
                                            since=c.get("logon_time", "")[:19] + "Z" if c.get("logon_time") else None,
                                            atis_code=c.get("atis_code") if t == "ATIS" else None))
    for v in by.values():
        v.sort(key=lambda x: (order[x["type"]], x["callsign"]))
    L.live_by_airport = by
    ft = _ts((live.get("general") or {}).get("update_timestamp"))
    L.live_t = min(time.time(), ft) if ft else time.time()     # si el feed de VATSIM se congela, se nota
    # cambio atómico: quien esté leyendo ve el estado viejo completo o el nuevo completo
    for k, v in vars(L).items():
        setattr(engine, k, v)


def apply_events(engine, ev):
    out = []
    for e in (ev or {}).get("data", []):
        s, en = _ts(e.get("start_time")), _ts(e.get("end_time"))
        aps = {a.get("icao") for a in e.get("airports", []) if a.get("icao")}
        if s and en and aps:
            out.append((s, en, aps, e.get("name", "Evento"), e.get("link")))
    engine.events = out


def apply_bookings(engine, bk):
    engine.bookings.clear()
    engine.bookings_raw = []
    for b in bk or []:
        s, e = _ts(b.get("start")), _ts(b.get("end"))
        if not (s and e):
            continue
        units, _, icao = engine.m.units(b.get("callsign", ""))
        for u in units:
            engine.bookings[u].append((s, e, b.get("callsign")))
        engine.bookings_raw.append(dict(callsign=b.get("callsign"), start=s, end=e, icao=icao,
                                        type=pos_type(b.get("callsign", ""))))


# ---------------- datos de espacio aéreo ----------------
def ensure_ext(client, force=False, progress=None):
    """Descarga VATGlasses y VATSpy (zip de GitHub) si no están o tienen más de 7 días."""
    for name, url in REPOS.items():
        dest = EXT / name
        stamp = store.get_state(f"ext:{name}")
        fresh = stamp and time.time() - float(stamp) < 7 * 86400
        if dest.exists() and fresh and not force:
            continue
        if progress:
            progress(0.0, f"Descargando {name}")
        try:
            r = client.get(url, timeout=180, follow_redirects=True)
            r.raise_for_status()
        except Exception:
            if dest.exists():
                continue   # sin red: se usa la copia local
            raise
        tmp = EXT / f"_{name}"
        shutil.rmtree(tmp, ignore_errors=True)
        with zipfile.ZipFile(io.BytesIO(r.content)) as z:
            z.extractall(tmp)
        inner = next(p for p in tmp.iterdir() if p.is_dir())
        shutil.rmtree(dest, ignore_errors=True)
        inner.rename(dest)
        shutil.rmtree(tmp, ignore_errors=True)
        store.set_state(f"ext:{name}", time.time())


def ensure_ourairports(client):
    """Pistas y tipo de aeropuerto (OurAirports). Se refresca cada 30 días."""
    dest = EXT / "ourairports"; dest.mkdir(parents=True, exist_ok=True)
    for name, url in OURAIRPORTS.items():
        f = dest / name
        stamp = store.get_state(f"oa:{name}")
        if f.exists() and stamp and time.time() - float(stamp) < 30 * 86400:
            continue
        try:
            r = client.get(url, timeout=180); r.raise_for_status()
            f.write_bytes(r.content); store.set_state(f"oa:{name}", time.time())
        except Exception:
            if not f.exists():
                raise


def client():
    return httpx.Client(headers=HEAD, http2=False, follow_redirects=True)
