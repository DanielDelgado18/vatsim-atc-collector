"""Servidor local FastAPI. Arranca, sincroniza en segundo plano y se apaga solo tras 2 min sin la pestaña abierta."""
import os, sys, json, time, threading, webbrowser, traceback, logging
from pathlib import Path
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from shapely.ops import unary_union
from shapely.geometry import mapping
from . import __version__, store, ingest, routes, simbrief
from .config import STATIC, DATA, AIRCRAFT, REGIONS, LEVELS, URL_LIVE, URL_EVENTS, URL_BOOKINGS
from .airspace import Airspace
from .mapping import Mapper
from .engine import Engine, _iso

PORT = int(os.environ.get("VRP_PORT", 8765))
IDLE_SHUTDOWN_S = 300
log = logging.getLogger("vrp")


class State:
    def __init__(self):
        self.state = "syncing"; self.msg = "Iniciando"; self.progress = 0.0
        self.a = None; self.m = None; self.e = None
        self.lock = threading.RLock()
        self.last_ping = time.time(); self.pinged = False
        self.live_updated = None; self.warnings = []
        self._live_geo = None


S = State()
app = FastAPI(title="VATSIM Route Planner", version=__version__)


def _prog(p, msg=None):
    S.progress = max(0.0, min(1.0, p))
    if msg:
        S.msg = msg


def _samples(name):
    d = os.environ.get("VRP_SAMPLES")
    if d and (Path(d) / name).exists():
        return json.load(open(Path(d) / name, encoding="utf-8-sig"))
    return None


def sync(full=True):
    """Pipeline completo. Cada paso tolera fallos de red: se sigue con lo que hay en local."""
    S.state = "syncing"; S.warnings = []
    try:
        with ingest.client() as c:
            if full or S.a is None:
                _prog(0.02, "Actualizando espacio aéreo (VATGlasses, VATSpy)")
                try:
                    ingest.ensure_ext(c)
                except Exception as ex:
                    S.warnings.append(f"Espacio aéreo sin actualizar: {ex}")
                try:
                    ingest.ensure_ourairports(c)
                except Exception as ex:
                    S.warnings.append(f"Datos de pistas sin actualizar: {ex}")
                _prog(0.06, "Cargando sectores 3D")
                a = Airspace().load()
                m = Mapper(a)
                S.a, S.m = a, m
            # histórico
            if not store.q("SELECT 1 FROM sessions LIMIT 1"):
                csvp = DATA / "atc_history.csv"
                if csvp.exists():
                    _prog(0.1, "Importando el histórico descargado (una sola vez)")
                    ingest.import_csv(csvp)
            if not store.get_state("cid_backfill") and (DATA / "atc_history.csv").exists():
                _prog(0.1, "Actualizando el histórico con el ID de cada controlador (una sola vez)")
                ingest.import_csv(DATA / "atc_history.csv")
                try:
                    lo = store.q("SELECT MAX(start) FROM sessions WHERE cid IS NOT NULL")[0][0]
                    ingest.sync_history(c, progress=lambda p, msg: _prog(0.12 + 0.03 * p, msg), from_ts=lo)
                    store.set_state("cid_backfill", 1)
                except Exception as ex:
                    S.warnings.append(f"ID de controladores incompleto: {ex}")
            try:
                ingest.sync_history(c, progress=lambda p, msg: _prog(0.15 + 0.5 * p, msg))
            except Exception as ex:
                S.warnings.append(f"Histórico sin actualizar: {ex}")
            # diccionario de frecuencias (recolector + feed en vivo)
            _prog(0.67, "Diccionario de frecuencias")
            n = ingest.load_collector_dict()
            try:
                ingest.sync_cloud_collector(c)
            except Exception as ex:
                S.warnings.append(f"Recolector en la nube sin descargar: {ex}")
            live = None
            try:
                live = ingest.fetch_json(c, URL_LIVE)
                ingest.record_live_freqs(live)
            except Exception as ex:
                live = _samples("live.json")
                if live is None:
                    S.warnings.append(f"Feed en vivo no disponible: {ex}")
            S.m.reload_freqs()
            _prog(0.72, "Construyendo el modelo")
            e = Engine(S.a, S.m).build(progress=lambda p: _prog(0.72 + 0.2 * p))
            if live:
                ingest.apply_live(e, live)
                S.live_updated = live.get("general", {}).get("update_timestamp")
            _prog(0.93, "Eventos y bookings")
            try:
                ev = ingest.fetch_json(c, URL_EVENTS)
            except Exception:
                ev = _samples("events.json")
            try:
                bk = ingest.fetch_json(c, URL_BOOKINGS)
            except Exception:
                bk = _samples("bookings.json")
            ingest.apply_events(e, ev); ingest.apply_bookings(e, bk)
            with S.lock:
                S.e = e; S._live_geo = None
        S.state = "ready"; S.msg = "Listo"; S.progress = 1.0
    except Exception as ex:
        traceback.print_exc()
        S.state = "error"; S.msg = f"Error: {ex}"


def refresh_live():
    if S.e is None:
        return
    try:
        with ingest.client() as c:
            live = ingest.fetch_json(c, URL_LIVE)
        ingest.record_live_freqs(live)
        with S.lock:
            ingest.apply_live(S.e, live); S._live_geo = None
            S.live_updated = live.get("general", {}).get("update_timestamp")
    except Exception as ex:
        S.last_live_error = str(ex)


def _engine():
    if S.e is None:
        raise HTTPException(503, "La app todavía está sincronizando; espera unos segundos.")
    return S.e


@app.on_event("startup")
def _startup():
    threading.Thread(target=sync, daemon=True).start()
    threading.Thread(target=_idle_watch, daemon=True).start()


def _idle_watch():
    last = time.time()
    while True:
        time.sleep(15)
        now = time.time()
        if now - last > 60:            # el PC estuvo suspendido: dar margen a que la pestaña vuelva a avisar
            S.last_ping = now
        last = now
        if S.pinged and now - S.last_ping > IDLE_SHUTDOWN_S:
            os._exit(0)


@app.middleware("http")
async def _touch(request: Request, call_next):
    if request.url.path.startswith("/api"):
        S.last_ping = time.time(); S.pinged = True
    return await call_next(request)


# ---------------- API ----------------
@app.get("/api/ping")
def ping():
    return {"ok": True}


@app.get("/api/status")
def status():
    r = store.q("SELECT MIN(start), MAX(start), COUNT(*) FROM sessions")
    lo, hi, n = r[0] if r else (None, None, 0)
    e = S.e
    live = getattr(e, "live_raw", None) if e else None
    return {
        "version": __version__, "state": S.state, "sync_message": S.msg, "sync_progress": round(S.progress, 3),
        "history": {"from": _iso(lo)[:10] if lo else None, "to": _iso(hi)[:10] if hi else None, "sessions": n},
        "live": {"updated": S.live_updated,
                 "controllers": len([c for c in (live or {}).get("controllers", []) if c.get("facility", 0) > 0]),
                 "pilots": len((live or {}).get("pilots", []))},
        "freq_dict_size": store.q("SELECT COUNT(DISTINCT callsign) FROM freq_dict")[0][0],
        "events_upcoming": len([x for x in (e.events if e else []) if x[1] > time.time()]),
        "bookings_upcoming": sum(1 for v in (e.bookings.values() if e else []) for b in v if b[1] > time.time()),
        "simbrief_userid": store.get_setting("simbrief_userid") or store.get_setting("simbrief_username"),
        "warnings": S.warnings,
    }


@app.post("/api/sync")
def do_sync():
    if S.state == "syncing":
        return {"started": False}
    threading.Thread(target=sync, kwargs={"full": False}, daemon=True).start()
    return {"started": True}


@app.get("/api/meta")
def meta():
    return {"aircraft": AIRCRAFT, "levels": LEVELS}


@app.get("/api/airports/search")
def airports_search(q: str = ""):
    e = _engine(); q = q.strip().upper()
    if len(q) < 2:
        return {"results": []}
    out = []
    for icao, ap in e.a.airports.items():
        if icao.startswith(q) or (len(q) >= 3 and q in ap["name"].upper()) or ap.get("iata") == q:
            out.append(dict(icao=icao, name=ap["name"], lat=ap["lat"], lon=ap["lon"],
                            atc_hours_year=round(e.airport_hours.get(icao, 0))))
    out.sort(key=lambda r: (not r["icao"].startswith(q), -r["atc_hours_year"]))
    return {"results": out[:12]}


@app.get("/api/live")
def live():
    e = _engine()
    if time.time() - (getattr(e, "_live_fetch_t", 0)) > 120 and not os.environ.get("VRP_SAMPLES"):
        e._live_fetch_t = time.time(); refresh_live()
    e.live_stale = time.time() - getattr(e, "live_t", 0) > LIVE_STALE_S and not os.environ.get("VRP_SAMPLES")
    with S.lock:
        if S._live_geo is None:
            S._live_geo = _build_live(e)
        return S._live_geo


def _td_label(td, cs=""):
    t = cs.upper().split("_")[-1]
    if t in ("TWR", "GND", "DEL"):
        return ""
    if cs.upper().startswith(("NAT_", "CZQO", "EGGX", "KZWY", "NY_")) and t == "FSS" or "OCA" in cs.upper():
        return "Oceánico: no da servicio a aeropuertos"
    if not td or td["mode"] == "all":
        return "Top-down a los aeropuertos sin ATC local" + (f" excepto {', '.join(td['exclude'])}" if td and td["exclude"] else "")
    if td["mode"] == "none":
        return "Solo en ruta: no da top-down"
    return "Top-down solo para " + ", ".join(td["include"])


def _build_live(e):
    from .engine import _bookings_for
    apts = []
    now = time.time()
    byap = getattr(e, "live_by_airport", {})
    booked = {b["icao"] for b in getattr(e, "bookings_raw", []) if b["icao"] and b["end"] >= now and b["start"] <= now + 12 * 3600}
    for icao in sorted(set(byap) | booked):
        ap = e.a.airports.get(icao)
        if not ap:
            continue
        pos = byap.get(icao, [])
        online = any(p["type"] != "ATIS" for p in pos)
        bk = [b for b in _bookings_for(e, icao, now, now + 12 * 3600)
              if not any(p["callsign"] == b["callsign"] for p in pos)]
        apts.append(dict(icao=icao, name=ap["name"], lat=ap["lat"], lon=ap["lon"], online=online,
                         level=e.level_now(icao), positions=pos, bookings=bk,
                         callsigns=[p["callsign"] for p in pos]))
    # sectores: cada volumen en ruta/terminal cuyo primer dueño en línea existe
    by_cs = {}
    for v in e.a.volumes:
        if v.kind == "oceanic" and not any(u in e.live_units for u in v.owners):
            continue
        for u in e.volume_units(v):
            if u in e.live_units:
                cs = e.live_callsigns.get(u, ["?"])[0]
                if u.startswith("A:"):
                    break
                pname = (e.a.positions.get(u[2:]) or {}).get("name") if u.startswith("P:") else None
                by_cs.setdefault(cs, dict(geoms=[], lo=999, hi=0, name=pname or v.group or v.name, conf=e.live_conf.get(cs, "alta")))
                d = by_cs[cs]; d["geoms"].append(v.geom); d["lo"] = min(d["lo"], v.fl_min); d["hi"] = max(d["hi"], v.fl_max)
                break
    # TRACON (SimAware) para APP/DEP sin sectores de VATGlasses
    for i, t in enumerate(e.a.tracons):
        u = f"T:{i}"
        if u in e.live_units:
            for cs in e.live_callsigns.get(u, []):
                if cs in by_cs and by_cs[cs]["name"] != t["name"]:
                    continue
                by_cs.setdefault(cs, dict(geoms=[], lo=0, hi=999, name=t["name"], conf=e.live_conf.get(cs, "alta")))
                by_cs[cs]["geoms"].append(t["geom"])
    # FIR de VATSpy para controladores sin sectores de VATGlasses
    covered = set(by_cs)
    for f in e.a.firs:
        for u in f.owners:
            if u in e.live_units:
                for cs in e.live_callsigns.get(u, ["?"]):
                    if cs in covered:
                        continue
                    by_cs.setdefault(cs, dict(geoms=[], lo=0, hi=999, name=f.name, conf=e.live_conf.get(cs, "alta")))
                    by_cs[cs]["geoms"].append(f.geom)
    feats = []
    for cs, d in by_cs.items():
        try:
            g = unary_union(d["geoms"]).simplify(0.02, preserve_topology=True)
        except Exception:
            continue
        feats.append({"type": "Feature",
                      "properties": {"id": cs, "name": d["name"], "callsign": cs, "fl_min": d["lo"],
                                     "fl_max": None if d["hi"] >= 999 else d["hi"], "confidence": d["conf"],
                                     "info": getattr(e, "live_info", {}).get(cs, ""),
                                     "topdown": _td_label(getattr(e, "live_td", {}).get(cs), cs)},
                      "geometry": mapping(g)})
    return {"updated": S.live_updated, "airports": apts, "sectors": {"type": "FeatureCollection", "features": feats}}


LIVE_MAX_AGE_S = 120      # antes de buscar, refrescar el feed si tiene más de 2 min
LIVE_STALE_S = 600        # más de 10 min sin feed: no usar el estado en vivo


def _ensure_live(e):
    if os.environ.get("VRP_SAMPLES"):
        return
    if time.time() - getattr(e, "live_t", 0) > LIVE_MAX_AGE_S and time.time() - getattr(e, "_live_fetch_t", 0) > 60:
        e._live_fetch_t = time.time(); refresh_live()
    e.live_stale = time.time() - getattr(e, "live_t", 0) > LIVE_STALE_S


@app.post("/api/routes/suggest")
def suggest(req: dict):
    e = _engine()
    _ensure_live(e)
    try:
        with S.lock:
            out = routes.suggest(e, req)
    except ValueError as ex:
        raise HTTPException(400, str(ex))
    if getattr(e, "live_stale", False):
        out["notes"].insert(0, "No pude actualizar el feed en vivo de VATSIM: estas probabilidades no tienen en cuenta quién está conectado ahora.")
    return out


@app.get("/api/settings")
def get_settings():
    return {"simbrief_userid": store.get_setting("simbrief_userid"),
            "simbrief_username": store.get_setting("simbrief_username")}


@app.post("/api/settings")
async def set_settings(request: Request):
    j = await request.json()
    for k in ("simbrief_userid", "simbrief_username"):
        if k in j:
            v = (str(j[k]).strip() or None) if j[k] is not None else None
            store.set_setting(k, v)
    return get_settings()


@app.get("/api/simbrief/verify")
def verify(dep_time: str | None = None):
    e = _engine()
    uid, uname = store.get_setting("simbrief_userid"), store.get_setting("simbrief_username")
    try:
        sample = _samples("simbrief.json")
        if sample is not None:
            ofp = sample
        else:
            with ingest.client() as c:
                ofp = simbrief.fetch_ofp(c, uid, uname)
        _ensure_live(e)
        with S.lock:
            return simbrief.evaluate(e, ofp, dep_time=dep_time)
    except ValueError as ex:
        raise HTTPException(400, str(ex))


@app.get("/api/events")
def events():
    e = _engine(); now = time.time()
    out = []
    for st, en, aps, name, link in sorted(e.events, key=lambda x: x[0]):
        if en < now or st > now + 7 * 86400:
            continue
        aps_ok = [a for a in sorted(aps) if a in e.a.airports]
        if not aps_ok:
            continue
        out.append(dict(name=name, start=_iso(st), end=_iso(en), link=link, ongoing=st <= now,
                        airports=[dict(icao=a, name=e.a.airports[a]["name"], lat=e.a.airports[a]["lat"],
                                       lon=e.a.airports[a]["lon"]) for a in aps_ok]))
    return {"events": out}


@app.get("/api/validation")
def validation():
    from pathlib import Path
    return json.load(open(Path(__file__).with_name("validation.json"), encoding="utf-8"))


# ---------------- registro de vuelos ----------------
def _auto_eval(e, f):
    """Compara la predicción con lo que pasó, usando el histórico (cuando ya hay datos de esa hora)."""
    from .engine import SLOT
    import numpy as np
    last = store.q("SELECT MAX(end) FROM sessions")[0][0] or 0
    if not f["eta"] or f["eta"] + 1800 > last:
        return None
    def cov(units, t):
        i = int((t - e.T0) // SLOT)
        if i < 0 or i >= e.n:
            return None
        return bool(e.or_arr(units)[i])
    dep = cov(e.airport_units(f["dep"], "ANY"), f["dep_time"])
    arr = any(cov(e.airport_units(f["arr"], "ANY"), f["eta"] + m * 60) for m in (-20, -10, 0))
    pts = json.loads(f["track"] or "[]")
    hits = []
    for t, lat, lon, fl in pts:
        v = e.a.volume_at(lat, lon, fl)
        if v is None or v.kind == "oceanic":
            continue
        c = cov(e.volume_units(v), t)
        if c is not None:
            hits.append(c)
    route = round(sum(hits) / len(hits), 2) if hits else None
    return dict(dep=dep, arr=arr, route=route)


@app.post("/api/flights")
async def add_flight(request: Request):
    j = await request.json()
    from .ingest import _ts
    tr = j.get("track") or []
    if tr and isinstance(tr[0], dict):
        tr = [[_ts(p["t"]), p["lat"], p["lon"], p.get("fl", 0)] for p in tr]
    store.x("""INSERT INTO flights(created, source, dep, arr, dep_time, eta, aircraft, p_dep, p_route, p_arr, score, track)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (time.time(), j.get("source", "suggest"), j["dep"], j["arr"], _ts(j["dep_time"]), _ts(j["eta"]),
             j.get("aircraft"), j.get("p_dep"), j.get("p_route"), j.get("p_arr"), j.get("score"), json.dumps(tr)))
    return {"ok": True, "id": store.q("SELECT MAX(id) FROM flights")[0][0]}


@app.get("/api/flights")
def list_flights():
    e = _engine()
    cols = ["id", "created", "source", "dep", "arr", "dep_time", "eta", "aircraft", "p_dep", "p_route", "p_arr", "score",
            "track", "auto_dep", "auto_route", "auto_arr", "user_dep", "user_route", "user_arr", "note"]
    rows = [dict(zip(cols, r)) for r in store.q(f"SELECT {','.join(cols)} FROM flights ORDER BY dep_time DESC")]
    out, pairs = [], []
    for f in rows:
        if f["auto_dep"] is None:
            ev = _auto_eval(e, f)
            if ev:
                store.x("UPDATE flights SET auto_dep=?, auto_route=?, auto_arr=? WHERE id=?",
                        (int(ev["dep"]) if ev["dep"] is not None else None, ev["route"], int(ev["arr"]), f["id"]))
                f["auto_dep"], f["auto_route"], f["auto_arr"] = ev["dep"], ev["route"], ev["arr"]
        actual = {"dep": f["user_dep"] if f["user_dep"] is not None else f["auto_dep"],
                  "arr": f["user_arr"] if f["user_arr"] is not None else f["auto_arr"],
                  "route": f["user_route"] if f["user_route"] is not None else f["auto_route"]}
        if actual["dep"] is not None:
            pairs += [(f["p_dep"], actual["dep"]), (f["p_arr"], actual["arr"])]
        out.append(dict(id=f["id"], source=f["source"], dep=f["dep"], arr=f["arr"], dep_time=_iso(f["dep_time"]),
                        eta=_iso(f["eta"]), aircraft=f["aircraft"],
                        predicted=dict(dep=f["p_dep"], route=f["p_route"], arr=f["p_arr"], score=f["score"]),
                        actual=actual, evaluated=actual["dep"] is not None,
                        user=dict(dep=f["user_dep"], route=f["user_route"], arr=f["user_arr"]), note=f["note"]))
    summ = None
    if pairs:
        pairs = [(p, int(bool(y))) for p, y in pairs if p is not None and y is not None]
        if pairs:
            summ = dict(n=len(pairs) // 2, predicted=round(sum(p for p, _ in pairs) / len(pairs), 2),
                        actual=round(sum(y for _, y in pairs) / len(pairs), 2),
                        brier=round(sum((p - y) ** 2 for p, y in pairs) / len(pairs), 3))
    return {"flights": out, "summary": summ}


@app.patch("/api/flights/{fid}")
async def edit_flight(fid: int, request: Request):
    j = await request.json()
    for k in ("user_dep", "user_route", "user_arr", "note"):
        if k in j:
            v = j[k]
            if k != "note" and v is not None:
                v = int(bool(v))
            store.x(f"UPDATE flights SET {k}=? WHERE id=?", (v, fid))
    return {"ok": True}


@app.delete("/api/flights/{fid}")
def del_flight(fid: int):
    store.x("DELETE FROM flights WHERE id=?", (fid,))
    return {"ok": True}


# ---------------- interfaz ----------------
if STATIC.exists():
    app.mount("/assets", StaticFiles(directory=STATIC / "assets"), name="assets") if (STATIC / "assets").exists() else None

    @app.get("/{path:path}")
    def spa(path: str):
        f = STATIC / path
        if path and f.is_file():
            return FileResponse(f)
        return FileResponse(STATIC / "index.html")


def main():
    import uvicorn, socket
    url = f"http://127.0.0.1:{PORT}/"
    # sin consola (pythonw): mandar la salida a un log
    if sys.stdout is None or sys.stderr is None:
        f = open(DATA / "app.log", "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stdout or f; sys.stderr = sys.stderr or f
    # si ya está corriendo, solo abrir el navegador
    with socket.socket() as s:
        if s.connect_ex(("127.0.0.1", PORT)) == 0:
            webbrowser.open(url); return
    if "--no-browser" not in sys.argv:
        threading.Timer(1.5, lambda: webbrowser.open(url)).start()
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")


if __name__ == "__main__":
    main()
