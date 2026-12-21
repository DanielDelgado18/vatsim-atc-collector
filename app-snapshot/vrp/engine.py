"""Motor de cobertura y probabilidad.

Rejilla de 15 min desde un lunes 00Z. Cada unidad (aeropuerto, posición de VATGlasses, FIR) tiene una
máscara booleana de en-línea. Un volumen está cubierto si alguna de sus unidades dueñas lo está.

Probabilidad de cubierto a la hora t:
  - capa 1: perfil semanal (misma franja de la semana, ±15 min), pesos con vida media de 8 semanas,
            mezclado 80/20 con la misma hora de cualquier día.
  - capa 2: si t está a menos de 6 h y se conoce el estado ahora: frecuencia histórica de
            "sigue/se conecta k franjas después" partiendo del mismo estado, a la misma hora y tipo de día.
  - capa 3: bookings (>= 0,85) y eventos (>= 0,95).
"""
import time, math, collections, json
from pathlib import Path
import numpy as np
from . import topdown
from . import store
from .config import SLOT_MIN, HISTORY_DAYS

SLOT = SLOT_MIN * 60
WEEK = 7 * 24 * 60 // SLOT_MIN      # 672
DAY = 24 * 60 // SLOT_MIN           # 96
HALF_LIFE_W = 8
COND_MAX_H = 6.0


_CAL = json.load(open(Path(__file__).with_name("calibration.json")))
CAL_X, CAL_Y = np.array(_CAL["x"]), np.array(_CAL["y"])


def _merged_durs(ss):
    ss = sorted(ss); out = []; a = b = None
    for s_, e_ in ss:
        if a is None:
            a, b = s_, e_
        elif s_ <= b + 600:
            b = max(b, e_)
        else:
            out.append(b - a); a, b = s_, e_
    if a is not None:
        out.append(b - a)
    return np.array(out, float)


def calibrate(p):
    """Curva de calibración ajustada con el backtest (dic 2026)."""
    return float(np.interp(p, CAL_X, CAL_Y))


def dow_group(dow):  # 0=lunes
    return 0 if dow <= 3 else dow - 3   # L-J, V, S, D


class Engine:
    def __init__(self, airspace, mapper):
        self.a, self.m = airspace, mapper
        self.unit_iv = collections.defaultdict(list)   # unidad -> [(i0, i1)]
        self.unit_conf = collections.defaultdict(lambda: [0.0, 0.0])  # horas alta, horas total
        self.unresolved = collections.defaultdict(set)  # (pre,type) -> {cs}
        self._arr = {}
        self._or_cache = {}
        self._apt_units = {}
        self._vol_owner_cache = {}
        self.live_units = set()
        self.live_conf = {}
        self.live_callsigns = {}   # unidad -> [callsigns]
        self.events = []           # (start, end, set(icao), name, link)
        self.bookings = collections.defaultdict(list)  # unidad -> [(start, end, callsign)]
        self.T0 = None
        self.n = 0

    # ---------------- construcción ----------------
    def build(self, progress=None):
        now = time.time()
        t_from = now - HISTORY_DAYS * 86400
        rows = store.q("SELECT callsign, start, end, cid FROM sessions WHERE end > ? AND end - start >= 600", (int(t_from),))
        # lunes 00Z anterior a t_from
        d = time.gmtime(t_from)
        midnight = int(t_from) - (d.tm_hour * 3600 + d.tm_min * 60 + d.tm_sec)
        self.T0 = midnight - d.tm_wday * 86400
        # la grilla llega solo hasta donde hay histórico: después de eso no hay datos, no "nadie conectado"
        h_end = max((r[2] for r in rows), default=now)
        self.n = max(1, int((min(now, h_end) - self.T0) // SLOT))
        self.unit_iv.clear(); self._arr.clear(); self._vol_owner_cache.clear(); self.unresolved.clear()
        self._or_cache.clear(); self._apt_units.clear()
        self.unit_conf.clear()
        total = len(rows)
        per_cid = collections.defaultdict(list)
        per_cs = collections.defaultdict(list)
        for k, (cs, s, e, cid) in enumerate(rows):
            per_cs[cs].append((s, e))
            if cid:
                per_cid[cid].append((s, e))
            units, conf, _ = self.m.units(cs)
            if not units:
                continue
            i0 = max(0, int((s - self.T0) // SLOT)); i1 = min(self.n, int(math.ceil((e - self.T0) / SLOT)))
            if i1 <= i0:
                continue
            h = (e - s) / 3600
            for u in units:
                self.unit_iv[u].append((i0, i1))
                if u.startswith("P:"):
                    c = self.unit_conf[u]; c[1] += h
                    if conf == "alta":
                        c[0] += h
            if conf == "baja":
                parts = cs.split("_")
                key = (parts[0], parts[-1])
                if key in self.a.pos_index:
                    self.unresolved[key].add(cs)
                    self.unit_iv[f"C:{cs}"].append((i0, i1))
            if progress and k % 50000 == 0:
                progress(k / max(1, total))
        # historial por controlador: sesiones fusionadas (huecos < 10 min) -> duraciones
        self.cid_durs = {}
        for cid, ss in per_cid.items():
            ss.sort(); out = []; cs_ = ce_ = None
            for a_, b_ in ss:
                if cs_ is None: cs_, ce_ = a_, b_
                elif a_ <= ce_ + 600: ce_ = max(ce_, b_)
                else: out.append(ce_ - cs_); cs_, ce_ = a_, b_
            if cs_ is not None: out.append(ce_ - cs_)
            self.cid_durs[cid] = np.array(out)
        # duraciones por callsign (sesiones fusionadas) y global: supervivencia del controlador conectado
        self.cs_durs = {}
        for cs, ss in per_cs.items():
            self.cs_durs[cs] = _merged_durs(ss)
        self.glob_durs = np.sort(np.concatenate(list(self.cs_durs.values()))) if self.cs_durs else np.array([])
        # horas de ATC local por aeropuerto (para elegir candidatos)
        self.airport_hours = collections.Counter()
        for u, ivs in self.unit_iv.items():
            if u.startswith("A:"):
                self.airport_hours[u.split(":")[1]] += sum(b - a for a, b in ivs) * SLOT / 3600
        # grillas auxiliares
        j = np.arange(self.n)
        self.sow = j % WEEK
        self.sod = j % DAY
        self.dowg = np.array([dow_group(x) for x in range(7)])[(j // DAY) % 7]
        self.w = 0.5 ** ((self.n - 1 - j) / (WEEK * HALF_LIFE_W))
        return self

    # ---------------- máscaras ----------------
    def unit_arr(self, u):
        a = self._arr.get(u)
        if a is None:
            a = np.zeros(self.n, bool)
            for i0, i1 in self.unit_iv.get(u, ()):
                a[i0:i1] = True
            if len(self._arr) > 6000:
                self._arr.clear()
            self._arr[u] = a
        return a

    def owners_for_volume(self, v):
        """Dueños del volumen + callsigns no resueltos cuyos candidatos están TODOS en su cadena (conservador)."""
        o = self._vol_owner_cache.get(v.uid)
        if o is not None:
            return o
        owners = list(v.owners)
        pos = {u[2:] for u in owners if u.startswith("P:")}
        keys = set()
        for p in pos:
            rec = self.a.positions.get(p)
            if rec:
                for pr in rec["pre"]:
                    keys.add((pr, rec["type"]))
        for key in keys:
            cand = set(self.a.pos_index.get(key, []))
            if cand and cand <= pos:
                owners += [f"C:{cs}" for cs in self.unresolved.get(key, ())]
        self._vol_owner_cache[v.uid] = owners
        return owners

    def or_arr(self, units):
        key = tuple(units)
        c = self._or_cache.get(key)
        if c is not None:
            return c
        out = np.zeros(self.n, bool)
        for u in units:
            if u in self.unit_iv:
                out |= self.unit_arr(u)
        if len(self._or_cache) > 4000:
            self._or_cache.clear()
        self._or_cache[key] = out
        return out

    def conf_for(self, units):
        alta = tot = 0.0
        for u in units:
            c = self.unit_conf.get(u)
            if c:
                alta += c[0]; tot += c[1]
        if tot == 0:
            return "alta"
        return "alta" if alta / tot >= 0.8 else "media"

    # ---------------- entidades ----------------
    def airport_units(self, icao, level):
        """Unidades que dan servicio al aeropuerto con al menos ese nivel."""
        k = (icao, level)
        if k not in self._apt_units:
            self._apt_units[k] = self._airport_units(icao, level)
        return self._apt_units[k]

    def _airport_units(self, icao, level):
        twr = [f"A:{icao}:TWR"]
        app = twr + [f"A:{icao}:APP"]
        if level == "TWR":
            return twr
        ap = self.a.airports.get(icao)
        trc = self.a.tracons_at(ap["lat"], ap["lon"]) if ap else []
        if level == "APP":
            return app + trc
        units = app + trc + [f"A:{icao}:GND"]
        if ap:
            for fl in (20, 60):
                v = self.a.volume_at(ap["lat"], ap["lon"], fl)
                if v is not None:
                    units += self.owners_for_volume(v) if v.ds != "vatspy" else v.owners
        vg = self.a.vg_airports.get(icao)
        if vg:
            units += [f"P:{t if '/' in t else vg['ds'] + '/' + t}" for t in vg.get("topdown", [])]
        return list(dict.fromkeys(units))

    def local_units(self, icao):
        """ATC propio del aeropuerto: DEL/GND/TWR/APP y la TRACON que lo cubre (sin centros)."""
        return list(dict.fromkeys(self.airport_units(icao, "APP") + [f"A:{icao}:GND"]))

    def volume_units(self, v):
        return self.owners_for_volume(v) if v.ds != "vatspy" else v.owners

    # ---------------- top-down en vivo ----------------
    def _cs_serves(self, cs, icao):
        """¿Este controlador (por su texto) da servicio top-down a este aeropuerto?"""
        td = getattr(self, "live_td", {}).get(cs)
        if not td:
            return True
        ap = self.a.airports.get(icao)
        hit = lambda items: any(topdown.matches(i, icao, ap, self.a.resolve_airport) for i in items)
        if td["mode"] == "none":
            return False
        if td["mode"] == "only":
            # si ninguno de los nombrados es un aeropuerto conocido (p. ej. "KAZ, UZB" = países), no restringir
            if not any((self.a.resolve_airport(i.upper()) in self.a.airports) if i.isupper() else True
                       for i in td["include"]):
                return True
            return hit(td["include"])
        return not hit(td["exclude"])

    def live_ok(self, icao, u):
        """La unidad está en línea Y sirve a este aeropuerto (las posiciones propias siempre sirven)."""
        if u not in self.live_units:
            return False
        if u.startswith(f"A:{icao}:"):
            return True
        return any(self._cs_serves(cs, icao) for cs in self.live_callsigns.get(u, ()))

    def level_now(self, icao):
        for lvl in ("TWR", "APP"):
            if any(self.live_ok(icao, u) for u in self.airport_units(icao, lvl)):
                return lvl
        if f"A:{icao}:GND" in self.live_units:
            return "GND"
        if any(self.live_ok(icao, u) for u in self.airport_units(icao, "ANY")):
            return "CTR"
        return "NONE"

    def callsigns_now(self, units, icao=None):
        out = []
        for u in units:
            for cs in self.live_callsigns.get(u, []):
                if icao is None or u.startswith(f"A:{icao}:") or self._cs_serves(cs, icao):
                    out.append(cs)
        return sorted(set(out))

    # ---------------- probabilidad ----------------
    def profile(self, units):
        """Perfil semanal (672 franjas): 80% misma franja de la semana (±15 min) + 20% misma hora de cualquier día."""
        key = ("prof",) + tuple(units)
        pr = self._or_cache.get(key)
        if pr is not None:
            return pr
        arr = self.or_arr(units).astype(float)
        w = self.w
        num = np.bincount(self.sow, weights=w * arr, minlength=WEEK)
        den = np.bincount(self.sow, weights=w, minlength=WEEK)
        n3 = num + np.roll(num, 1) + np.roll(num, -1); d3 = den + np.roll(den, 1) + np.roll(den, -1)
        p_dow = np.divide(n3, d3, out=np.zeros(WEEK), where=d3 > 0)
        nd = np.bincount(self.sod, weights=w * arr, minlength=DAY); dd = np.bincount(self.sod, weights=w, minlength=DAY)
        p_any = np.divide(nd, dd, out=np.zeros(DAY), where=dd > 0)
        pr = 0.8 * p_dow + 0.2 * np.tile(p_any, 7)
        self._or_cache[key] = pr
        return pr

    def sow_of(self, t):
        return int(((t - self.T0) // SLOT) % WEEK)

    def _p0(self, arr, t, units=None):
        return float(self.profile(units)[self.sow_of(t)])

    def _pcond(self, arr, t, now, state):
        k = int(round((t - now) / SLOT))
        if k <= 0:
            return 1.0 if state else 0.0, 99
        i_now = int((now - self.T0) // SLOT)
        sod = i_now % DAY
        g = dow_group(int((i_now // DAY) % 7))
        n = self.n - k
        if n <= 0:
            return None, 0
        d = (self.sod[:n] - sod) % DAY
        m = ((d <= 2) | (d >= DAY - 2)) & (self.dowg[:n] == g) & (arr[:n] == state)
        idx = np.nonzero(m)[0]
        if len(idx) == 0:
            return None, 0
        w = self.w[idx]
        x = arr[idx + k]
        return float((w * x).sum() / w.sum()), len(idx)

    def prob(self, units, t, now=None, boost_icao=None):
        """Probabilidad de que alguna de las unidades esté en línea a la hora t (epoch s)."""
        now = now or time.time()
        arr = self.or_arr(units)
        p0 = self._p0(arr, t, units)
        p = p0
        dt_h = (t - now) / 3600
        state = (any(self.live_ok(boost_icao, u) for u in units) if boost_icao
                 else any(u in self.live_units for u in units))
        if getattr(self, "live_stale", False):
            dt_h = 99; state = False      # feed en vivo viejo: no se sabe quién está; solo el perfil
        if dt_h <= COND_MAX_H:
            if dt_h <= 0.05:
                p = 1.0 if state else min(p0, 0.05)
            else:
                pc, ns = self._pcond(arr, t, now, state)
                if pc is not None:
                    m = 3.0
                    pc = (pc * ns + p0 * m) / (ns + m)
                    a = 1.0 if dt_h <= 4 else max(0.0, (COND_MAX_H - dt_h) / 2)
                    p = a * pc + (1 - a) * p0
        # modelo por controlador: si está conectado, cuánto suele quedarse (validado: mejora a 1-3 h)
        if state and 0.05 < dt_h <= 6:
            pst = self._p_cid(units, t, now, arr, boost_icao)
            if pst is not None:
                a = 0.5 if dt_h <= 3 else 0.5 * (6 - dt_h) / 3
                p = a * pst + (1 - a) * p
        p = calibrate(p)
        # persistencia por callsign: si quien cubre esto está conectado, su propia historia manda
        # (evita que un mapeo distinto entre histórico y vivo haga "desaparecer" al controlador)
        if state and 0.05 < dt_h <= 6:
            pcs = self._p_callsign(units, t, now, arr, boost_icao)
            if pcs is not None:
                a = 1.0 if dt_h <= 3 else (6 - dt_h) / 3       # se desvanece de 3 a 6 h (sin salto a las 6 h)
                p = max(p, a * pcs + (1 - a) * p)
        # bookings
        for u in units:
            for s, e, _ in self.bookings.get(u, ()):
                if s - 900 <= t <= e:
                    p = max(p, 0.85)
        if boost_icao:
            for s, e, aps, _, _ in self.events:
                if boost_icao in aps and s - 1800 <= t <= e:
                    # si el evento ya empezó y no hay nadie conectado, el feed en vivo manda
                    if s < now and not state and dt_h < 1.0:
                        continue
                    p = max(p, 0.95)
        return min(1.0, max(0.0, p))

    def _p_callsign(self, units, t, now, arr, icao=None):
        """Supervivencia por callsign: P(sigue conectado en t | lleva X conectado), mezcla 50/50 de su
        propia historia y la global (validado: calibrado ±0,04 a 1-3 h), más el reemplazo si se va."""
        ps = []
        logons = getattr(self, "live_logon", {})
        seen = set()
        for u in units:
            if not (self.live_ok(icao, u) if icao else u in self.live_units):
                continue
            for cs in self.live_callsigns.get(u, ()):
                # solo hace falta cuando el histórico ubica al callsign en otro sector (si no, el modelo
                # normal ya usa su historia; el backtest mostró que aplicarlo siempre empeora un poco)
                if cs in seen or cs not in getattr(self, "live_mismatch", ()):
                    continue
                seen.add(cs)
                lg = logons.get(cs)
                if lg is None:
                    continue
                el = max(0.0, now - lg); need = el + (t - now)
                g = self.glob_durs; gg = g[g >= el]
                if len(gg) == 0:
                    continue
                pg = float((gg >= need).mean())
                d = self.cs_durs.get(cs); dd = d[d >= el] if d is not None else ()
                pc = float((dd >= need).mean()) if len(dd) >= 5 else pg
                ps.append(0.5 * pc + 0.5 * pg)
        if not ps:
            return None
        p_stay = 1 - float(np.prod([1 - x for x in ps]))
        poff, _ = self._pcond(arr, t, now, False)
        return p_stay + (1 - p_stay) * (poff or 0.0)

    def _p_cid(self, units, t, now, arr, icao=None):
        ps = []
        seen = set()
        for u in units:
            if icao and not self.live_ok(icao, u):
                continue
            for cid, logon in getattr(self, "live_cids", {}).get(u, ()):
                if cid in seen:
                    continue
                seen.add(cid)
                du = self.cid_durs.get(cid)
                if du is None or len(du) == 0:
                    continue
                el = max(0, now - logon); need = el + (t - now)
                ne = (du >= el).sum()
                if ne >= 3:
                    ps.append((du >= need).sum() / ne)
        if not ps:
            return None
        p_stay = 1 - float(np.prod([1 - x for x in ps]))
        poff, _ = self._pcond(arr, t, now, False)
        poff = poff if poff is not None else 0.0
        return p_stay + (1 - p_stay) * poff

    def event_for(self, icao, t):
        return [dict(name=n, start=_iso(s), end=_iso(e), airports=sorted(aps), link=lk)
                for s, e, aps, n, lk in self.events if icao in aps and s - 3 * 3600 <= t <= e + 3600]

    def typical_hours(self, units, t):
        """Texto tipo 'suele estar en línea los miércoles hasta las 22Z'."""
        arr = self.or_arr(units)
        s = int(((t - self.T0) // SLOT) % WEEK)
        prof = []
        for k in range(-8, 24):
            ss = (s + k) % WEEK
            m = self.sow == ss
            w = self.w[m]
            prof.append(float((w * arr[m]).sum() / w.sum()) if w.sum() else 0)
        on = [i for i, v in enumerate(prof) if v >= 0.5]
        if not on:
            return None
        # bloque contiguo que contiene t (índice 8) o el más cercano
        end = None
        if prof[8] >= 0.5:
            i = 8
            while i + 1 < len(prof) and prof[i + 1] >= 0.5:
                i += 1
            end = t + (i - 8 + 1) * SLOT
        return end


def _bookings_for(engine, icao, t_from, t_to):
    out = []
    for b in getattr(engine, "bookings_raw", []):
        if b["icao"] == icao and b["start"] <= t_to and b["end"] >= t_from:
            out.append(dict(type=b["type"], callsign=b["callsign"], start=_iso(b["start"]), end=_iso(b["end"])))
    out.sort(key=lambda x: x["start"])
    return out


def _iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
