"""Clima a la hora de llegada: TAF (y METAR si la llegada es en menos de 2 h) de aviationweather.gov."""
import time, math, threading
import httpx

URL_TAF = "https://aviationweather.gov/api/data/taf"
URL_METAR = "https://aviationweather.gov/api/data/metar"
_cache = {}          # (kind, icao) -> (t, data)
_lock = threading.Lock()
TTL = 30 * 60


def _fetch(kind, icaos):
    now = time.time()
    need = [i for i in icaos if (kind, i) not in _cache or now - _cache[(kind, i)][0] > TTL]
    for k in range(0, len(need), 80):
        chunk = need[k:k + 80]
        try:
            r = httpx.get(URL_TAF if kind == "taf" else URL_METAR,
                          params={"ids": ",".join(chunk), "format": "json"}, timeout=20)
            if r.status_code != 200:
                continue                                   # fallo: no se guarda, se reintenta en la próxima
            data = r.json() if r.text.strip() else []
        except Exception:
            continue
        got = {d.get("icaoId"): d for d in data if isinstance(d, dict)}
        with _lock:
            for i in chunk:
                _cache[(kind, i)] = (now, got.get(i))
    return {i: _cache.get((kind, i), (0, None))[1] for i in icaos}


def _vis_sm(v):
    if v in (None, ""):
        return None
    if isinstance(v, str):
        s = v.strip().upper().replace("SM", "").replace("P", "")
        if s.endswith("+"):
            return 10.0
        try:                                    # "1/2", "1 1/2", "3"
            return sum(float(a) / float(b) if "/" in p else float(p)
                       for p in s.split() for a, b in [p.split("/") if "/" in p else (p, 1)])
        except (ValueError, ZeroDivisionError):
            return None
    return float(v)


def _ceiling(clouds):
    c = [x.get("base") for x in clouds or [] if x.get("cover") in ("BKN", "OVC", "OVX") and x.get("base") is not None]
    return min(c) if c else None


def _xwind(wdir, wspd, headings):
    if wdir in (None, "VRB") or not wspd or not headings:
        return None
    try:
        wd = float(wdir)
    except (TypeError, ValueError):
        return None
    return round(min(abs(wspd * math.sin(math.radians(wd - h))) for h in headings))


def _state_at(taf, t):
    """Condiciones base vigentes en t y lo peor de TEMPO/PROB que se solape con t ±30 min."""
    base = {}
    worst = {}
    for f in taf.get("fcsts") or []:
        a, b = f.get("timeFrom") or 0, f.get("timeTo") or 0
        chg = f.get("fcstChange")
        if chg in (None, "FM", "BECMG"):
            start = f.get("timeBec") or a if chg == "BECMG" else a
            if start <= t:
                for k in ("wdir", "wspd", "wgst", "visib", "wxString", "clouds"):
                    v = f.get(k)
                    if v not in (None, "", []) or chg in (None, "FM"):
                        base[k] = v
        elif a <= t + 1800 and b >= t - 1800:
            vis = _vis_sm(f.get("visib")); ceil = _ceiling(f.get("clouds"))
            if vis is not None:
                worst["vis"] = min(worst.get("vis", 99), vis)
            if ceil is not None:
                worst["ceil"] = min(worst.get("ceil", 99999), ceil)
            if f.get("wgst"):
                worst["gust"] = max(worst.get("gust", 0), f["wgst"])
            if f.get("wxString"):
                worst["wx"] = (worst.get("wx", "") + " " + f["wxString"]).strip()
    return base, worst


def assess(icao, t, headings, now=None):
    """Resumen del clima esperado en icao a la hora t (epoch). Nunca lanza: ante un error, 'sin datos'."""
    try:
        return _assess(icao, t, headings, now)
    except Exception as ex:
        return {"source": None, "level": "sin datos", "flags": [], "note": f"No pude leer el TAF/METAR ({type(ex).__name__})."}


def _assess(icao, t, headings, now=None):
    now = now or time.time()
    out = {"source": None, "level": "sin datos", "flags": []}
    if t - now <= 2 * 3600:
        m = _fetch("metar", [icao]).get(icao)
        if m:
            base = {"wdir": m.get("wdir"), "wspd": m.get("wspd"), "wgst": m.get("wgst"), "visib": m.get("visib"),
                    "wxString": m.get("wxString"), "clouds": m.get("clouds")}
            worst = {}
            out["source"] = "METAR"; out["raw"] = m.get("rawOb")
            return _summ(out, base, worst, headings)
    taf = _fetch("taf", [icao]).get(icao)
    if not taf or not (taf.get("validTimeFrom", 0) <= t <= taf.get("validTimeTo", 0)):
        out["note"] = "Sin TAF que cubra esa hora"
        return out
    base, worst = _state_at(taf, t)
    out["source"] = "TAF"; out["raw"] = taf.get("rawTAF")
    return _summ(out, base, worst, headings)


def _summ(out, base, worst, headings):
    wdir, wspd, wgst = base.get("wdir"), base.get("wspd") or 0, base.get("wgst")
    vis = _vis_sm(base.get("visib")); ceil = _ceiling(base.get("clouds")); wx = base.get("wxString") or ""
    xw = _xwind(wdir, wspd, headings)
    out.update(wind=(f"{wdir if wdir not in (None, 'VRB') else 'VRB'}/{wspd}" + (f"G{wgst}" if wgst else "")) if wspd else "calma",
               crosswind_kt=xw, vis_sm=vis, ceiling_ft=ceil, wx=wx or None, tempo=worst or None)
    bad, caution = [], []
    if "TS" in wx: bad.append("Tormenta")
    if vis is not None and vis < 1: bad.append("Visibilidad < 1 SM")
    if ceil is not None and ceil < 300: bad.append(f"Techo {ceil} ft")
    if xw is not None and xw > 25: bad.append(f"Viento cruzado {xw} kt")
    if wgst and wgst >= 40: bad.append(f"Ráfagas {wgst} kt")
    if xw is not None and 15 < xw <= 25: caution.append(f"Viento cruzado {xw} kt")
    if wgst and 25 <= wgst < 40: caution.append(f"Ráfagas {wgst} kt")
    if vis is not None and 1 <= vis < 3: caution.append("Visibilidad reducida")
    if ceil is not None and 300 <= ceil < 1000: caution.append(f"Techo {ceil} ft")
    if "TS" in (worst.get("wx") or ""): caution.append("Posible tormenta (TEMPO/PROB)")
    if worst.get("vis") is not None and worst["vis"] < 1: caution.append("Posible baja visibilidad")
    if worst.get("ceil") is not None and worst["ceil"] < 300: caution.append("Posible techo bajo")
    out["flags"] = bad + caution
    out["level"] = "malo" if bad else ("precaución" if caution else "bueno")
    return out


def prefetch(icaos, metar_icaos=()):
    """Trae en lote los TAF (y los METAR de las llegadas en menos de 2 h), las dos peticiones a la vez."""
    th = None
    if metar_icaos:
        th = threading.Thread(target=_fetch, args=("metar", sorted(set(metar_icaos))), daemon=True)
        th.start()
    _fetch("taf", sorted(set(icaos)))
    if th:
        th.join(25)
