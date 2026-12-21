"""Callsign -> unidades que enciende. Usa la frecuencia si se conoce (feed en vivo o diccionario)
y, si no, deduce el sector de VATGlasses por el infijo del callsign.

Unidades:
  A:<ICAO>:GND | A:<ICAO>:TWR | A:<ICAO>:APP   servicio de aeropuerto
  P:<ds>/<id>                                  posición de VATGlasses (dueña de volúmenes)
  F:<prefijo>                                  algún CTR de ese FIR de VATSpy
"""
import collections
from .airspace import _nf
from . import store

LOCAL = {"DEL": "GND", "GND": "GND", "RMP": "GND", "TWR": "TWR"}
APPS = {"APP", "DEP"}
ENR = {"CTR", "FSS"}


class Mapper:
    def __init__(self, airspace):
        self.a = airspace
        self.freq_major = {}   # callsign -> frecuencia más vista
        self._cache = {}
        self.reload_freqs()

    def reload_freqs(self):
        best = {}
        for cs, f, n in store.q("SELECT callsign, frequency, count FROM freq_dict"):
            if cs not in best or n > best[cs][1]:
                best[cs] = (_nf(f), n)
        self.freq_major = {k: v[0] for k, v in best.items()}
        self._cache.clear()

    def _vg_guess(self, cs, pre, typ, mid, freq):
        keys = self.a.pos_index.get((pre, typ), [])
        if not keys:
            return None, None
        cand = [self.a.positions[k] for k in keys]
        if len(cand) == 1:
            return cand[0]["key"], "alta"
        f = freq or self.freq_major.get(cs)
        if f:
            m = [p for p in cand if p["freq"] == f]
            if len(m) >= 1:
                return min(m, key=lambda p: len(p["id"]))["key"], "alta"
        nofreq = [p for p in cand if not p["freq"]]
        if nofreq:
            return nofreq[0]["key"], "alta"
        exact = f"{pre}_{typ}" if not mid else f"{pre}_{mid}_{typ}"
        for p in cand:
            if p["id"] in (cs, exact):
                return p["key"], "alta"
        if mid:
            tiers = [lambda i: i == mid, lambda i: i.endswith(mid), lambda i: i.startswith(mid),
                     lambda i: mid.startswith(i) and len(i) >= 2, lambda i: mid in i]
            for t in tiers:
                h = [p for p in cand if t(p["id"])]
                if h:
                    return min(h, key=lambda p: len(p["id"]))["key"], "media"
            return None, "baja"
        h = [p for p in cand if p["id"] == pre or (len(p["id"]) >= 2 and pre.endswith(p["id"]))]
        if h:
            return min(h, key=lambda p: len(p["id"]))["key"], "media"
        return cand[0]["key"], "media"

    def units(self, cs, freq=None):
        """-> (lista de unidades, confianza, icao o None)"""
        k = (cs, _nf(freq))
        if k in self._cache:
            return self._cache[k]
        parts = [p for p in cs.upper().split("_")]
        if len(parts) < 2:
            self._cache[k] = ([], None, None); return self._cache[k]
        pre, typ = parts[0], parts[-1]
        mid = "".join(p for p in parts[1:-1] if p)
        if mid.isdigit():
            mid = mid.lstrip("0") or "0"
        units, conf, icao = [], "alta", None
        if typ in LOCAL or typ in APPS:
            icao = self.a.resolve_airport(pre)
            if icao:
                units.append(f"A:{icao}:{LOCAL.get(typ, 'APP')}")
            vg, c = self._vg_guess(cs, pre, typ, mid, _nf(freq))
            if vg:
                units.append(f"P:{vg}")
            if typ in APPS:
                units += self.a.tracon_units_for(parts)
            if not units:
                conf = "baja"
        elif typ in ENR:
            root = "_".join(parts[:-1])
            fu = self.a.fir_units_for(root)
            units.extend(fu)
            vg, c = self._vg_guess(cs, pre, typ, mid, _nf(freq))
            if vg:
                units.append(f"P:{vg}"); conf = c
            else:
                conf = c or ("media" if fu else "baja")
        res = (units, conf, icao)
        self._cache[k] = res
        return res
