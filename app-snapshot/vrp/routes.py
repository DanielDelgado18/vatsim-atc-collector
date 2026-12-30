"""Generador de rutas: candidatos por block time, puntaje S y perfil de ruta por volúmenes 3D."""
import math, time, collections
import numpy as np
from .config import AIRCRAFT
from .engine import _iso, SLOT, _bookings_for
from . import weather

R_NM = 3440.065
TAXI_OUT, TAXI_IN = 12, 8


def gc_nm(a, b):
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * R_NM * math.asin(min(1, math.sqrt(h)))


def gc_point(a, b, f):
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    d = 2 * math.asin(math.sqrt(math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2))
    if d == 0:
        return a
    A = math.sin((1 - f) * d) / math.sin(d); B = math.sin(f * d) / math.sin(d)
    x = A * math.cos(la1) * math.cos(lo1) + B * math.cos(la2) * math.cos(lo2)
    y = A * math.cos(la1) * math.sin(lo1) + B * math.cos(la2) * math.sin(lo2)
    z = A * math.sin(la1) + B * math.sin(la2)
    return (math.degrees(math.atan2(z, math.hypot(x, y))), math.degrees(math.atan2(y, x)))


def air_minutes(dist, tas):
    return dist * 1.06 / tas * 60 + 10


def in_region(icao, region):
    if region == "EUR":
        return icao[:1] in ("E", "L")
    if region == "NAM":
        return icao[:1] in ("K", "C") or icao[:2] in ("PA", "PH")
    return True


def cruise_fl(dist, ac):
    return int(min(ac["cruise_fl"], max(120, 100 + dist * 0.6)) // 10 * 10)


def profile_points(dep, arr, t_off, air_min, fl_cruise, step_min=3):
    """Puntos (t, lat, lon, fl) sobre la ortodrómica con ascenso/descenso simples."""
    n = max(4, int(air_min // step_min))
    climb = min(22, air_min * 0.35); desc = min(25, air_min * 0.4)
    pts = []
    for i in range(n + 1):
        f = i / n; m = f * air_min
        lat, lon = gc_point((dep["lat"], dep["lon"]), (arr["lat"], arr["lon"]), f)
        if m < climb:
            fl = fl_cruise * m / climb
        elif m > air_min - desc:
            fl = fl_cruise * (air_min - m) / desc
        else:
            fl = fl_cruise
        pts.append((t_off + m * 60, lat, lon, max(0, fl)))
    return pts


def eval_points(engine, pts, now, cache=None):
    """Para cada punto: volumen, probabilidad y tipo."""
    out = []
    for t, lat, lon, fl in pts:
        v = engine.a.volume_at(lat, lon, fl)
        if v is None:
            out.append(dict(t=t, lat=lat, lon=lon, fl=fl, v=None, kind="unknown", prob=None)); continue
        if v.kind == "oceanic":
            out.append(dict(t=t, lat=lat, lon=lon, fl=fl, v=v, kind="oceanic", prob=None)); continue
        key = (v.uid, int(t // SLOT))
        p = cache.get(key) if cache is not None else None
        if p is None:
            p = engine.prob(engine.volume_units(v), t, now)
            if cache is not None:
                cache[key] = p
        out.append(dict(t=t, lat=lat, lon=lon, fl=fl, v=v, kind=v.kind, prob=p))
    return out


def vol_label(v):
    if v is None:
        return "Sin datos de espacio aéreo"
    if v.ds == "vatspy":
        return v.name
    g = f" ({v.group})" if v.group and v.group not in v.name else ""
    return f"{v.name}{g}"


def segments(engine, ev, t_start):
    segs = []
    for p in ev:
        key = p["v"].uid if p["v"] is not None else None
        if segs and segs[-1]["_key"] == key:
            s = segs[-1]; s["_pts"].append(p); s["end_t"] = p["t"]
        else:
            segs.append(dict(_key=key, _pts=[p], start_t=p["t"], end_t=p["t"], v=p["v"], kind=p["kind"]))
    for i, s in enumerate(segs):
        if i + 1 < len(segs):
            s["end_t"] = segs[i + 1]["start_t"]
        probs = [p["prob"] for p in s["_pts"] if p["prob"] is not None]
        s["prob"] = sum(probs) / len(probs) if probs else None
        s["from_min"] = round((s["start_t"] - t_start) / 60)
        s["to_min"] = round((s["end_t"] - t_start) / 60)
    return [s for s in segs if s["to_min"] > s["from_min"] or len(segs) == 1]


def owner_now(engine, v):
    if v is None:
        return None
    for u in engine.volume_units(v):
        cs = engine.live_callsigns.get(u)
        if cs:
            return cs[0]
    return None


def _hav_matrix(lat1, lon1, lat2, lon2):
    la1, lo1 = np.radians(lat1)[:, None], np.radians(lon1)[:, None]
    la2, lo2 = np.radians(lat2)[None, :], np.radians(lon2)[None, :]
    h = np.sin((la2 - la1) / 2) ** 2 + np.cos(la1) * np.cos(la2) * np.sin((lo2 - lo1) / 2) ** 2
    return 2 * R_NM * np.arcsin(np.minimum(1, np.sqrt(h)))


def suggest(engine, req, now=None):
    now = now or time.time()
    ac = next((x for x in AIRCRAFT if x["id"] == req.get("aircraft")), AIRCRAFT[0])
    block = float(req.get("block_minutes") or 120); tol = float(req.get("tolerance_minutes") or 20)
    lvl = req.get("min_arr_level") or "ANY"
    limit = int(req.get("limit") or 15)
    origin = (req.get("origin") or "").upper().strip() or None
    destination = (req.get("destination") or "").upper().strip() or None
    real_only = bool(req.get("real_only"))
    real_min = 1 if req.get("real_include_weak") else 2   # vuelos registrados mínimos para contar como real
    avoid_wx = bool(req.get("avoid_bad_weather"))
    apts = engine.a.airports
    for x in (origin, destination):
        if x and x not in apts:
            raise ValueError(f"No conozco el aeropuerto {x}")
    from .ingest import _ts
    win = req.get("arrive_window") or None
    ws = _ts(win["start"]) if win and win.get("start") else None
    we = _ts(win["end"]) if win and win.get("end") else None

    ranked = [i for i, h in engine.airport_hours.most_common() if i in apts and h >= 30]
    fit = [i for i in ranked if engine.a.suitable(i, ac)]
    dests = [destination] if destination else fit[:700]
    deps = [origin] if origin else (fit[:700] if destination else fit[:250])
    if not dests:
        raise ValueError("No hay aeropuertos aptos para ese avión")

    d = req.get("depart") or {"mode": "now"}
    if isinstance(d, str):          # aceptar también "now" / "best" como texto
        d = {"mode": d}
    base = math.ceil((now + 20 * 60) / 300) * 300
    if we:
        # modo evento: salidas cada 30 min hasta que ya no se pueda llegar a tiempo
        last = min(we, now + 36 * 3600)
        times = [t for t in (base + k * 1800 for k in range(80)) if t <= last]
    elif d.get("mode") == "at" and d.get("time"):
        from .ingest import _ts
        times = [max(_ts(d["time"]), now)]
    elif d.get("mode") == "best":
        win = float(d.get("window_hours") or 6)
        times = [base + k * 1800 for k in range(int(win * 2) + 1)]
    else:
        times = [base]

    # ---- etapa 1 vectorizada: solo aeropuertos ----
    la_d = np.array([apts[i]["lat"] for i in deps]); lo_d = np.array([apts[i]["lon"] for i in deps])
    la_a = np.array([apts[i]["lat"] for i in dests]); lo_a = np.array([apts[i]["lon"] for i in dests])
    dist = _hav_matrix(la_d, lo_d, la_a, lo_a)
    amin = dist * 1.06 / ac["cruise_tas_kt"] * 60 + 10
    blk = amin + TAXI_OUT + TAXI_IN
    ok = (dist > 50) & (dist * 1.06 <= ac.get("range_nm", 9000))     # alcance del avión
    if origin and destination and not ok.any():
        raise ValueError(f"{origin}–{destination} no sirve: " + ("están a menos de 50 NM." if dist.max() <= 50
                         else f"supera el alcance del {ac['name']} (~{ac.get('range_nm', 0):,} NM).".replace(",", ".")))
    if origin and destination:
        pass   # los dos aeropuertos fijados: el block time no filtra
    elif not we and req.get("block_mode") == "atleast":
        ok &= (blk >= block) & (blk <= 18 * 60)       # "N h o más": sin tolerancia hacia abajo
    elif not we:
        ok &= (blk >= block - tol) & (blk <= block + tol)
    else:
        ok &= blk <= 18 * 60
    if not ok.any():
        rng = ac.get("range_nm")
        lim = f" El {ac['name']} llega a ~{rng:,} NM (~{(rng / 1.06 / ac['cruise_tas_kt'] * 60 + 35) / 60:.1f} h de block).".replace(",", ".") if rng else ""
        raise ValueError("No encontré pares de aeropuertos con ese block time." + lim + " Prueba con otro block time o más tolerancia.")
    di, aj = np.nonzero(ok)
    if real_only:
        rr = engine.a.real_routes
        keep = np.array([(rr.get((deps[i], dests[j])) or {}).get("flights", 0) >= real_min for i, j in zip(di, aj)], bool)
        di, aj = di[keep], aj[keep]
        if not len(di):
            raise ValueError("Ninguna ruta real cumple esos criterios. Quita «Solo rutas reales» o cambia el block time.")
    dep_ok = sorted(set(di.tolist())); arr_ok = sorted(set(aj.tolist()))

    # probabilidad de salida por (aeropuerto, hora): cualquier ATC (PD) y ATC local (PDL)
    PD = np.zeros((len(times), len(deps))); PDL = np.zeros_like(PD)
    for i in dep_ok:
        u = engine.airport_units(deps[i], "ANY"); ul = engine.local_units(deps[i])
        for k, t0 in enumerate(times):
            PD[k, i] = engine.prob(u, t0, now, boost_icao=deps[i])
            PDL[k, i] = engine.prob(ul, t0, now, boost_icao=deps[i])
    # probabilidad de llegada por (aeropuerto, franja de 15 min) en el rango necesario
    t_on_min = min(times) + (TAXI_OUT + amin[ok].min()) * 60 - 30 * 60
    t_on_max = max(times) + (TAXI_OUT + amin[ok].max()) * 60 + 10 * 60
    s0 = int(t_on_min // SLOT); s1 = int(t_on_max // SLOT) + 1
    nsl = s1 - s0 + 1
    PA = np.zeros((len(dests), nsl)); PAL = np.zeros_like(PA)
    for j in arr_ok:
        u = engine.airport_units(dests[j], lvl); ul = engine.local_units(dests[j])
        for q in range(nsl):
            tq = (s0 + q) * SLOT + SLOT / 2
            PA[j, q] = engine.prob(u, tq, now, boost_icao=dests[j])
            PAL[j, q] = PA[j, q] if lvl in ("APP", "TWR") else engine.prob(ul, tq, now, boost_icao=dests[j])
    cand = []
    for k, t0 in enumerate(times):
        t_on = t0 + (TAXI_OUT + amin[di, aj]) * 60
        acc = np.zeros(len(di)); accl = np.zeros(len(di))
        for m in (-30, -15, 0, 10):
            q = np.clip(((t_on + m * 60) // SLOT).astype(int) - s0, 0, nsl - 1)
            acc += PA[aj, q]; accl += PAL[aj, q]
        pa = acc / 4; pal = accl / 4
        pdv = PD[k, di]; pdl = PDL[k, di]
        sc = pdv * pa * local_q(pdl) * local_q(pal)
        if we:
            sc = np.where((t_on >= ws) & (t_on <= we), sc, -1.0)
        for x in np.argsort(-sc)[:400]:
            if sc[x] < 0:
                break
            cand.append((float(sc[x]), deps[di[x]], dests[aj[x]], float(dist[di[x], aj[x]]), float(amin[di[x], aj[x]]),
                         float(blk[di[x], aj[x]]), t0, float(pdv[x]), float(pa[x]), float(pdl[x]), float(pal[x])))
    cand.sort(reverse=True)

    # una hora de salida por par; diversidad
    seen_pair, per_dep, per_arr, short = set(), collections.Counter(), collections.Counter(), []
    for c in cand:
        _, dep, arr = c[:3]
        if (dep, arr) in seen_pair:
            continue
        if origin and per_arr[arr] >= 1:
            continue
        if destination and not origin and per_dep[dep] >= 1:
            continue
        if not origin and not destination and (per_dep[dep] >= 2 or per_arr[arr] >= 3):
            continue
        seen_pair.add((dep, arr)); per_dep[dep] += 1; per_arr[arr] += 1
        short.append(c)
        if len(short) >= max(40, limit * 3):
            break

    # ---- etapa 2: perfil de ruta por volúmenes 3D ----
    vcache = {}
    results = []
    for s1_, dep, arr, dist_, amin_, blk_, t0, pd, pa, pdl, pal in short:
        A, B = apts[dep], apts[arr]
        t_off = t0 + TAXI_OUT * 60
        flc = cruise_fl(dist_, ac)
        pts = profile_points(A, B, t_off, amin_, flc, step_min=3 if amin_ < 240 else 6)
        ev = eval_points(engine, pts, now, vcache)
        # cobertura en crucero: solo volúmenes en ruta; espacio sin datos (no oceánico) cuenta como 0
        cr = [p for p in ev if t_off + 8 * 60 <= p["t"] <= t_off + (amin_ - 12) * 60]
        mid = [p["prob"] if p["prob"] is not None else 0.0 for p in cr if p["kind"] in ("enroute", "fir", "unknown")]
        if not mid:
            mid = [p["prob"] for p in cr if p["prob"] is not None]
        if not mid:
            mid = [p["prob"] for p in ev if p["prob"] is not None]
        c_route = sum(mid) / len(mid) if mid else 0.0
        score = pd * pa * local_q(pdl) * local_q(pal) * (0.5 + 0.5 * c_route)
        results.append(dict(score=score, dep=dep, arr=arr, dist=dist_, amin=amin_, blk=blk_, t0=t0, pd=pd, pa=pa, pdl=pdl, pal=pal,
                            c_route=c_route, ev=ev, t_off=t_off, flc=flc))
    results.sort(key=lambda r: -r["score"])
    # clima en la llegada (TAF en lote para los candidatos)
    cands = results[:max(limit * 2, 30)]
    for r in cands:
        r["t_on"] = r["t0"] + (TAXI_OUT + r["amin"]) * 60
    weather.prefetch([r["arr"] for r in cands], [r["arr"] for r in cands if r["t_on"] - now <= 2 * 3600])
    for r in cands:
        r["wx"] = weather.assess(r["arr"], r["t_on"], engine.a.headings(r["arr"]), now)
    if avoid_wx:
        cands = [r for r in cands if r["wx"]["level"] != "malo"]
    out = [_format(engine, r, k + 1, lvl, now) for k, r in enumerate(cands[:limit])]
    notes = ["Probabilidades sin validación formal todavía (v0.2).",
             "Block time estimado por distancia; el real sale de SimBrief en «Verificar mi plan»."]
    if origin and not engine.a.suitable(origin, ac):
        notes.insert(0, f"Ojo: {origin} no parece apto para el {ac['name']} (pista o tamaño).")
    return {"generated_at": _iso(now), "query": req, "results": out, "notes": notes}


def _real_info(x):
    """Respaldo de la ruta en la base comunitaria de radares ADS-B (sin fechas: puede incluir rutas viejas)."""
    if not x:
        return None
    n = x["flights"]
    level = "fuerte" if n >= 4 else ("media" if n >= 2 else "débil")
    return dict(airlines=x["airlines"], flights=n, sample=x["sample"], level=level)


def local_q(pl):
    """Preferencia por ATC local (TWR/APP/GND/TRACON): solo centro vale ~55% de lo que vale con ATC local."""
    return 0.55 + 0.45 * pl


def _fmt_p(p):
    return f"{p:.2f}".replace(".", ",")


def _hhmm(t):
    return time.strftime("%H:%MZ", time.gmtime(t))


def _format(engine, r, rank, lvl, now):
    apts = engine.a.airports
    A, B = apts[r["dep"]], apts[r["arr"]]
    t_on = r["t0"] + (TAXI_OUT + r["amin"]) * 60
    eta = t_on + TAXI_IN * 60
    du, au = engine.airport_units(r["dep"], "ANY"), engine.airport_units(r["arr"], lvl)
    reasons = []
    lvl_dep = engine.level_now(r["dep"])
    if lvl_dep != "NONE":
        reasons.append(f"{r['dep']} tiene ATC ahora ({lvl_dep}); probabilidad de seguir a la salida: {_fmt_p(r['pd'])}.")
    else:
        reasons.append(f"{r['dep']} sin ATC ahora; probabilidad de que haya a la salida: {_fmt_p(r['pd'])}.")
    if r["pal"] < 0.3 and r["pa"] >= 0.5:
        reasons.append(f"En {r['arr']} lo más probable es solo centro (top-down), sin torre ni aproximación propias.")
    until = engine.typical_hours(au, t_on)
    msg = f"A tu llegada ({_hhmm(t_on)}) la probabilidad de ATC en {r['arr']} es {_fmt_p(r['pa'])}"
    if until:
        msg += f"; suele estar en línea a esta hora hasta las {_hhmm(until)}"
    reasons.append(msg + ".")
    evs = engine.event_for(r["arr"], t_on) + engine.event_for(r["dep"], r["t0"])
    for e in evs[:2]:
        reasons.append(f"Evento: {e['name']} ({e['start'][11:16]}–{e['end'][11:16]}Z).")
    shown = set()
    for u in au:
        for s, e, cs in engine.bookings.get(u, ()):
            if s - 900 <= t_on <= e and cs not in shown:
                shown.add(cs)
                reasons.append(f"Booking: {cs} reservado {_hhmm(s)}–{_hhmm(e)}.")
    reasons.append(f"Ruta: probabilidad media de ATC en crucero {round(r['c_route'] * 100)}%.")
    segs = segments(engine, r["ev"], r["t_off"])
    air_end = TAXI_OUT + round(r["amin"])
    prof = [dict(from_min=0, to_min=TAXI_OUT, name=f"{r['dep']} (rodaje y despegue)", kind="terminal", prob=round(r["pd"], 2))]
    prof += [dict(from_min=s["from_min"] + TAXI_OUT, to_min=min(s["to_min"] + TAXI_OUT, air_end), name=vol_label(s["v"]),
                  kind=s["kind"], prob=None if s["prob"] is None else round(s["prob"], 2)) for s in segs]
    if prof[-1]["to_min"] < air_end:
        prof[-1]["to_min"] = air_end
    prof.append(dict(from_min=air_end, to_min=round(r["blk"]), name=f"{r['arr']} (aterrizaje y rodaje)", kind="terminal",
                     prob=round(r["pa"], 2)))
    path = [[round(p["lat"], 3), round(p["lon"], 3)] for p in r["ev"]]
    conf = engine.conf_for(du + au)
    return dict(rank=rank,
                dep=dict(icao=r["dep"], name=A["name"], lat=A["lat"], lon=A["lon"]),
                arr=dict(icao=r["arr"], name=B["name"], lat=B["lat"], lon=B["lon"]),
                distance_nm=round(r["dist"]), block_minutes=round(r["blk"]), cruise_fl=r["flc"],
                dep_time=_iso(r["t0"]), eta=_iso(eta), score=round(r["score"], 3),
                p_dep=round(r["pd"], 2), p_arr=round(r["pa"], 2), c_route=round(r["c_route"], 2),
                p_dep_local=round(r["pdl"], 2), p_arr_local=round(r["pal"], 2),
                dep_level_now=lvl_dep, arr_level_now=engine.level_now(r["arr"]),
                dep_callsigns_now=engine.callsigns_now(engine.airport_units(r["dep"], "ANY"), r["dep"])[:6],
                arr_callsigns_now=engine.callsigns_now(engine.airport_units(r["arr"], "ANY"), r["arr"])[:6],
                confidence=conf, reasons=reasons, events=evs[:3], path=path, route_profile=prof,
                arr_weather=r.get("wx"),
                track=[[int(p["t"]), round(p["lat"], 3), round(p["lon"], 3), round(p["fl"])] for p in r["ev"]],
                real_airlines=(engine.a.real_routes.get((r["dep"], r["arr"])) or {}).get("airlines") or None,
                real_route=_real_info(engine.a.real_routes.get((r["dep"], r["arr"]))),
                dep_positions=getattr(engine, "live_by_airport", {}).get(r["dep"], []),
                arr_positions=getattr(engine, "live_by_airport", {}).get(r["arr"], []),
                dep_bookings=_bookings_for(engine, r["dep"], r["t0"] - 900, r["t0"] + 900),
                arr_bookings=_bookings_for(engine, r["arr"], t_on - 1800, t_on + 600))
