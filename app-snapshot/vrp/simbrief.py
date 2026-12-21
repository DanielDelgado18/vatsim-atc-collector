"""Verificación del último OFP de SimBrief: salida, cada volumen en ruta a su hora y nivel, y llegada."""
import time, math
from .config import URL_SIMBRIEF
from .ingest import _ts
from .engine import _iso
from . import weather
from .routes import gc_point, gc_nm, eval_points, segments, vol_label, owner_now, _fmt_p, _hhmm


def fetch_ofp(client, userid=None, username=None):
    params = {"json": "v2"}
    if userid:
        params["userid"] = userid
    elif username:
        params["username"] = username
    else:
        raise ValueError("Configura tu SimBrief ID o tu alias en Ajustes")
    r = client.get(URL_SIMBRIEF, params=params, timeout=40)
    if r.status_code >= 400:
        raise ValueError("SimBrief no devolvió ningún plan")
    j = r.json()
    st = (j.get("fetch") or {}).get("status", "")
    if not str(st).lower().startswith("success"):
        raise ValueError(f"SimBrief: {st or 'no devolvió ningún plan'}")
    return j


def _hms(s):
    try:
        h, m, sec = (int(x) for x in str(s).split(":"))
        return h * 3600 + m * 60 + sec
    except Exception:
        return None


def _track(ofp, shift):
    o, d = ofp["origin"], ofp["destination"]
    t_off = _ts(ofp["times"]["est_off"]) + shift
    t_on = _ts(ofp["times"]["est_on"]) + shift
    pts = [(t_off, float(o["pos_lat"]), float(o["pos_long"]), 0.0)]
    for f in ofp.get("navlog") or []:
        tt = _hms(f.get("time_total"))
        if tt is None:
            continue
        try:
            pts.append((t_off + tt, float(f["pos_lat"]), float(f["pos_long"]), float(f.get("altitude_feet") or 0) / 100))
        except (TypeError, ValueError):
            continue
    pts.append((t_on, float(d["pos_lat"]), float(d["pos_long"]), 0.0))
    pts.sort(key=lambda p: p[0])
    # densificar cada ~2 min sobre ortodrómica
    out = []
    for a, b in zip(pts, pts[1:]):
        dt = b[0] - a[0]
        n = max(1, int(dt // 120))
        for i in range(n):
            f = i / n
            lat, lon = gc_point((a[1], a[2]), (b[1], b[2]), f)
            out.append((a[0] + dt * f, lat, lon, a[3] + (b[3] - a[3]) * f))
    out.append(pts[-1])
    return out, t_off, t_on


def evaluate(engine, ofp, now=None, dep_time=None):
    now = now or time.time()
    times = ofp["times"]
    t_out = _ts(times["est_out"]); t_in = _ts(times["est_in"])
    shift, note = 0, None
    if dep_time:
        shift = _ts(dep_time) - t_out
    elif t_out < now - 15 * 60:
        # plan viejo: se evalúa para la próxima salida a la misma hora del día
        k = math.ceil((now + 10 * 60 - t_out) / 86400)
        shift = k * 86400
        note = "Tu plan tiene horas pasadas; lo evalué para la próxima salida a la misma hora del día."
    res = _evaluate_shift(engine, ofp, now, shift)
    res["note"] = note
    # sugerencia: probar otras horas de salida
    best = None
    if not dep_time:
        cache = {}
        for dm in range(-90, 181, 15):
            if dm == 0:
                continue
            s2 = shift + dm * 60
            if t_out + s2 < now + 10 * 60:
                continue
            r2 = _evaluate_shift(engine, ofp, now, s2, light=True, cache=cache)
            if best is None or r2["score"] > best[1]:
                best = (s2, r2["score"], r2["p_arr"])
    sug = None
    if best and best[1] > res["summary"]["score"] + 0.08:
        dt = _iso(t_out + best[0])
        diff = round((best[0] - shift) / 60)
        sug = dict(dep_time=dt, score=round(best[1], 2),
                   text=f"Saliendo {abs(diff)} min {'antes' if diff < 0 else 'después'} ({dt[11:16]}Z) el puntaje sube a {_fmt_p(best[1])} y la llegada a {_fmt_p(best[2])}.")
    res["suggestion"] = sug
    try:
        o, d_ = ofp["origin"]["icao_code"], ofp["destination"]["icao_code"]
        res["arr_weather"] = weather.assess(d_, _ts(res["ofp"]["eta"]), engine.a.headings(d_), now)
        res["dep_weather"] = weather.assess(o, _ts(res["ofp"]["dep_time"]), engine.a.headings(o), now)
    except Exception:
        res["arr_weather"] = res["dep_weather"] = None
    from .engine import _bookings_for
    res["dep_positions"] = getattr(engine, "live_by_airport", {}).get(res["ofp"]["origin"], [])
    res["arr_positions"] = getattr(engine, "live_by_airport", {}).get(res["ofp"]["destination"], [])
    eta = _ts(res["ofp"]["eta"])
    res["arr_bookings"] = _bookings_for(engine, res["ofp"]["destination"], eta - 1800, eta + 600)
    return res


def _evaluate_shift(engine, ofp, now, shift, light=False, cache=None):
    o, d = ofp["origin"]["icao_code"], ofp["destination"]["icao_code"]
    t_out = _ts(ofp["times"]["est_out"]) + shift
    pts, t_off, t_on = _track(ofp, shift)
    ev = eval_points(engine, pts, now, cache if cache is not None else {})
    du, au = engine.airport_units(o, "ANY"), engine.airport_units(d, "ANY")
    p_dep = engine.prob(du, t_out, now, boost_icao=o)
    p_arr = sum(engine.prob(au, t_on + m * 60, now, boost_icao=d) for m in (-30, -15, 0, 10)) / 4
    core = [p["prob"] for p in ev if p["prob"] is not None and t_off + 5 * 60 <= p["t"] <= t_on - 5 * 60]
    frac = sum(core) / len(core) if core else 0.0
    score = p_dep * p_arr * (0.5 + 0.5 * frac)
    if light:
        return dict(score=score, p_arr=p_arr)
    segs = segments(engine, ev, t_off)
    seg_out = []
    for s in segs:
        v = s["v"]
        seg_out.append(dict(start=_iso(s["start_t"]), end=_iso(s["end_t"]), from_min=s["from_min"], to_min=s["to_min"],
                            volume=vol_label(v), group=(v.group if v else None),
                            fl_min=(v.fl_min if v else None), fl_max=(v.fl_max if v and v.fl_max < 999 else None),
                            kind=s["kind"], prob=None if s["prob"] is None else round(s["prob"], 2),
                            owner_now=owner_now(engine, v),
                            confidence=engine.conf_for(engine.volume_units(v)) if v else "baja"))
    # huecos: tramos seguidos con prob < 0,35 durante >= 6 min (sin contar oceánico)
    gaps, cur = [], None
    for p in ev:
        bad = p["prob"] is not None and p["prob"] < 0.35
        if bad:
            cur = cur or dict(s=p["t"], where=vol_label(p["v"]))
            cur["e"] = p["t"]
        elif cur:
            gaps.append(cur); cur = None
    if cur:
        gaps.append(cur)
    gaps = [dict(start=_iso(g["s"]), end=_iso(g["e"]), minutes=round((g["e"] - g["s"]) / 60), where=g["where"])
            for g in gaps if g["e"] - g["s"] >= 6 * 60]
    verdict = "bueno" if score >= 0.5 else ("regular" if score >= 0.25 else "malo")
    oce = sum(1 for p in ev if p["kind"] == "oceanic")
    txt = []
    txt.append(f"Salida {_fmt_p(p_dep)}, ruta {round(frac * 100)}% cubierta, llegada {_fmt_p(p_arr)}.")
    if gaps:
        g = max(gaps, key=lambda g: g["minutes"])
        txt.append(f"Hueco más largo: {g['minutes']} min en {g['where']}.")
    if oce:
        txt.append("Hay tramo oceánico: se muestra sin predicción.")
    gen = ofp.get("params", {}).get("time_generated")
    return dict(
        ofp=dict(callsign=ofp.get("atc", {}).get("callsign"), origin=o, origin_name=ofp["origin"].get("name"),
                 destination=d, destination_name=ofp["destination"].get("name"),
                 aircraft=ofp.get("aircraft", {}).get("icaocode"), route=ofp.get("general", {}).get("route"),
                 cruise_fl=int(float(ofp.get("general", {}).get("initial_altitude") or 0) // 100),
                 dep_time=_iso(t_out), eta=_iso(_ts(ofp["times"]["est_in"]) + shift),
                 block_minutes=round((_ts(ofp["times"]["est_in"]) - _ts(ofp["times"]["est_out"])) / 60),
                 generated=_iso(int(gen)) if str(gen).isdigit() else gen),
        verdict=verdict,
        summary=dict(p_dep=round(p_dep, 2), p_arr=round(p_arr, 2), enroute_covered_frac=round(frac, 2),
                     score=round(score, 2), text=" ".join(txt)),
        dep=dict(icao=o, level_now=engine.level_now(o), p=round(p_dep, 2), callsigns_now=engine.callsigns_now(du, o)[:6],
                 confidence=engine.conf_for(du)),
        arr=dict(icao=d, level_now=engine.level_now(d), p=round(p_arr, 2), callsigns_now=engine.callsigns_now(au, d)[:6],
                 confidence=engine.conf_for(au)),
        segments=seg_out, gaps=gaps,
        track=[dict(t=_iso(p["t"]), lat=round(p["lat"], 3), lon=round(p["lon"], 3), fl=round(p["fl"]),
                    prob=None if p["prob"] is None else round(p["prob"], 2)) for p in ev],
    )
