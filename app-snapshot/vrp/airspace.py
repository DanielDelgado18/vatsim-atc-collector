"""Espacio aéreo: volúmenes 3D de VATGlasses (con su cadena de top-down), FIR de VATSpy de respaldo y aeropuertos."""
import json, glob, os, re, collections
from shapely.geometry import Polygon, Point, shape, mapping
from shapely.strtree import STRtree
from shapely import make_valid
from .config import EXT

OCEANIC_WORDS = ("oceanic", "oceano", "atlantic", "pacific")
OCEANIC_DS = {"nat", "lppo", "zak"}
OCEANIC_GROUPS = {"ZWY", "KZWY", "CZQO", "EGGX", "NAT", "LPPO", "ZAK", "KZAK", "OCEANIC", "OCA"}


def _dms(v):
    s = str(v).strip()
    neg = s.startswith("-")
    s = s.lstrip("+-")
    if "." in s and len(s.split(".")[0]) <= 3:
        d = float(s)
    else:
        s = s.split(".")[0]
        if len(s) in (6, 7):
            deg, mm, ss = int(s[:-4]), int(s[-4:-2]), int(s[-2:])
            d = deg + mm / 60 + ss / 3600
        else:
            d = float(s)
    return -d if neg else d


def _poly(points):
    try:
        coords = [(_dms(p[1]), _dms(p[0])) for p in points]
        if len(coords) < 3:
            return None
        g = Polygon(coords)
        if not g.is_valid:
            g = make_valid(g)
        if g.is_empty or g.area == 0:
            return None
        return g
    except Exception:
        return None


class Volume:
    __slots__ = ("uid", "ds", "name", "group", "fl_min", "fl_max", "geom", "owners", "kind", "dynamic", "area")

    def __init__(self, uid, ds, name, group, fl_min, fl_max, geom, owners, kind, dynamic=False):
        self.uid, self.ds, self.name, self.group = uid, ds, name, group
        self.fl_min, self.fl_max, self.geom, self.owners = fl_min, fl_max, geom, owners
        self.kind, self.dynamic = kind, dynamic
        self.area = geom.area


class Airspace:
    def __init__(self):
        self.positions = {}          # "ds/id" -> dict(pre, type, freq, name, ds, id)
        self.pos_index = collections.defaultdict(list)  # (pre, type) -> [pos keys]
        self.volumes = []            # Volume
        self.firs = []               # Volume (VATSpy), owners = ["F:<prefix>"]
        self.airports = {}           # icao -> dict(name, lat, lon, iata, fir)
        self.lid_index = {}          # IATA/LID -> icao
        self.fir_prefixes = []       # (prefix_root, fir_icao)
        self.vg_airports = {}        # icao -> vatglasses airport (topdown)
        self._tree = None
        self._fir_tree = None
        self.tracons = []            # dict(id, prefixes, name, geom)  (SimAware)
        self.tracon_prefix = {}      # prefijo de callsign -> [índices en tracons]
        self._tracon_tree = None

    # ---------- carga ----------
    def load(self):
        self._load_ourairports()
        self.load_real_routes()
        self._load_vatspy()
        self._load_vatglasses()
        geoms = [v.geom for v in self.volumes]
        self._tree = STRtree(geoms)
        self._fir_tree = STRtree([f.geom for f in self.firs])
        self._load_tracons()
        return self

    def _load_tracons(self):
        """Límites de TRACON de SimAware (los que usa VATSIM Radar): SCT_APP -> SoCal, A80 -> Atlanta..."""
        root = EXT / "simaware-tracon-project" / "Boundaries"
        if not root.exists():
            return
        for f in sorted(root.rglob("*.json")):
            try:
                d = json.load(open(f, encoding="utf-8"))
            except Exception:
                continue
            for ft in (d.get("features") if d.get("type") == "FeatureCollection" else [d]):
                try:
                    g = make_valid(shape(ft["geometry"]))
                except Exception:
                    continue
                p = ft.get("properties", {})
                prefs = p.get("prefix") or []
                if isinstance(prefs, str):
                    prefs = [prefs]
                i = len(self.tracons)
                self.tracons.append(dict(id=p.get("id") or f.stem, prefixes=[x.upper() for x in prefs],
                                         suffix=(p.get("suffix") or "").upper(), name=p.get("name") or f.stem, geom=g))
                for x in prefs:
                    self.tracon_prefix.setdefault(x.upper(), []).append(i)
        if self.tracons:
            self._tracon_tree = STRtree([t["geom"] for t in self.tracons])

    def tracon_units_for(self, parts):
        """Callsign de APP/DEP -> ['T:<idx>'] según prefijo (y sufijo de sector si SimAware lo define)."""
        for n in range(len(parts) - 1, 0, -1):
            idx = self.tracon_prefix.get("_".join(parts[:n]))
            if idx:
                mid = "_".join(parts[n:-1])
                spec = [i for i in idx if self.tracons[i]["suffix"] and mid.startswith(self.tracons[i]["suffix"])]
                gen = [i for i in idx if not self.tracons[i]["suffix"]]
                return [f"T:{i}" for i in (spec or gen or idx)]
        return []

    def tracons_at(self, lat, lon):
        if self._tracon_tree is None:
            return []
        pt = Point(lon, lat)
        return [f"T:{int(i)}" for i in self._tracon_tree.query(pt) if self.tracons[int(i)]["geom"].contains(pt)]

    def _load_ourairports(self):
        """icao -> (tipo, pista pavimentada más larga en ft). Si no hay datos, queda vacío."""
        import csv
        self.apt_info = {}
        d = EXT / "ourairports"
        if not (d / "airports.csv").exists() or not (d / "runways.csv").exists():
            return
        ident2icao = {}
        with open(d / "airports.csv", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                code = r.get("icao_code") or r.get("gps_code") or r.get("ident")
                if not code or r.get("type") in ("heliport", "closed", "balloonport", "seaplane_base"):
                    continue
                ident2icao[r["ident"]] = code
                self.apt_info[code] = {"type": r["type"], "rwy": 0, "hdg": []}
        soft = ("GRASS", "GRS", "TURF", "DIRT", "GRAVEL", "GRV", "SAND", "WATER", "SNOW", "ICE")
        with open(d / "runways.csv", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                code = ident2icao.get(r["airport_ident"])
                if not code or r.get("closed") == "1":
                    continue
                if any(x in (r.get("surface") or "").upper() for x in soft):
                    continue
                try:
                    L = int(float(r.get("length_ft") or 0))
                except ValueError:
                    continue
                if L > self.apt_info[code]["rwy"]:
                    self.apt_info[code]["rwy"] = L
                if L >= 4500:
                    for k in ("le_heading_degT", "he_heading_degT"):
                        try:
                            self.apt_info[code]["hdg"].append(float(r.get(k)))
                        except (TypeError, ValueError):
                            pass

    def load_real_routes(self):
        import csv
        from pathlib import Path
        self.real_routes = {}
        f = Path(__file__).with_name("real_routes.csv")
        if f.exists():
            with open(f, encoding="utf-8") as fh:
                for r in csv.DictReader(fh):
                    # flights = números de vuelo distintos registrados (respaldo de la ruta)
                    self.real_routes[(r["dep"], r["arr"])] = dict(
                        airlines=r["airlines"].split(), flights=int(r.get("flights") or 1),
                        sample=(r.get("sample") or "").split())

    def headings(self, icao):
        return (getattr(self, "apt_info", {}).get(icao) or {}).get("hdg", [])

    def suitable(self, icao, ac):
        info = getattr(self, "apt_info", {}).get(icao)
        if info is None:
            return not ac.get("large_only")   # sin datos: solo se descarta para aviones muy grandes
        if ac.get("large_only") and info["type"] != "large_airport":
            return False
        if ac["min_runway_ft"] >= 8000 and info["type"] == "small_airport":
            return False
        return info["rwy"] >= ac["min_runway_ft"]

    def _load_vatspy(self):
        root = EXT / "vatspy-data-project"
        dat = (root / "VATSpy.dat").read_text(encoding="utf-8", errors="ignore").splitlines()
        sec = None
        fir_rows = []
        for line in dat:
            line = line.strip()
            if not line or line.startswith(";"):
                continue
            if line.startswith("["):
                sec = line.strip("[]"); continue
            parts = line.split("|")
            if sec == "Airports" and len(parts) >= 7:
                icao, name, lat, lon, lid, fir, pseudo = parts[:7]
                if pseudo.strip() == "1":
                    continue
                try:
                    self.airports[icao] = dict(icao=icao, name=name, lat=float(lat), lon=float(lon), iata=lid, fir=fir)
                except ValueError:
                    continue
                if lid and lid not in self.lid_index:
                    self.lid_index[lid] = icao
                elif lid and icao[:1] in "KPC" and self.lid_index.get(lid, "")[:1] not in "KPC":
                    self.lid_index[lid] = icao
            elif sec == "FIRs" and len(parts) >= 4:
                fir_rows.append(parts[:4])
        bounds = json.loads((root / "Boundaries.geojson").read_text(encoding="utf-8"))
        bmap = {}
        for f in bounds["features"]:
            pid = f["properties"].get("id")
            try:
                g = shape(f["geometry"])
                if not g.is_valid:
                    g = make_valid(g)
                bmap[pid] = (g, f["properties"].get("oceanic") in ("1", 1, True))
            except Exception:
                pass
        for icao, name, prefix, boundary in fir_rows:
            if boundary not in bmap:
                continue
            g, oce = bmap[boundary]
            oce = oce or any(w in name.lower() for w in OCEANIC_WORDS)
            pref = prefix or icao
            self.fir_prefixes.append((pref, icao))
            self.firs.append(Volume(f"FIR:{pref}", "vatspy", name, icao, 0, 999, g, [f"F:{pref}"], "oceanic" if oce else "fir"))

    def _load_vatglasses(self):
        root = EXT / "vatglasses-data" / "data"
        def add_positions(ds, posd):
            for pid, p in (posd or {}).items():
                key = f"{ds}/{pid}"
                rec = dict(key=key, ds=ds, id=pid, pre=p.get("pre", []), type=p.get("type"),
                           freq=_nf(p.get("frequency")), name=p.get("callsign"))
                self.positions[key] = rec
                for pr in rec["pre"]:
                    self.pos_index[(pr, rec["type"])].append(key)

        def add_volumes(ds, items, own_override=None, dynamic=False, groups=None):
            groups = {k: (v.get("name", "") if isinstance(v, dict) else str(v)) for k, v in (groups or {}).items()}
            ds_ctr = [k for k, p in self.positions.items() if p["ds"] == ds and p["type"] == "CTR"]
            for a in items:
                key = a.get("_key") or a.get("id")
                owners = own_override.get(key, a.get("owner", [])) if own_override is not None else a.get("owner", [])
                owners = [o if "/" in o else f"{ds}/{o}" for o in owners]
                if dynamic:
                    owners = list(dict.fromkeys(owners + ds_ctr))
                grp = a.get("group", "")
                for i, s in enumerate(a.get("sectors", [])):
                    g = _poly(s.get("points", []))
                    if g is None:
                        continue
                    lo, hi = s.get("min", 0) or 0, s.get("max", 999)
                    hi = 999 if hi is None else hi
                    kind = "oceanic" if (ds in OCEANIC_DS or grp.upper() in OCEANIC_GROUPS
                                         or "ocean" in (str(a.get("id", "")) + grp + str(groups.get(grp, ""))).lower()) else (
                        "terminal" if grp in ("TWR", "APP") or hi < 200 else "enroute")
                    self.volumes.append(Volume(f"{ds}:{a.get('id')}:{i}", ds, a.get("id"), grp, lo, hi, g,
                                               [f"P:{o}" for o in owners], kind, dynamic))

        for f in sorted(glob.glob(str(root / "*.json"))):
            ds = os.path.basename(f)[:-5]
            try:
                d = json.load(open(f, encoding="utf-8"))
            except Exception:
                continue
            add_positions(ds, d.get("positions"))
            for icao, ap in (d.get("airports") or {}).items():
                self.vg_airports[icao] = dict(ap, ds=ds)
            add_volumes(ds, d.get("airspace") or [], groups=d.get("groups"))
        for dd in sorted(glob.glob(str(root / "*/"))):
            ds = os.path.basename(dd.rstrip("/\\"))
            try:
                p = json.load(open(os.path.join(dd, "positions.json"), encoding="utf-8"))
                a = json.load(open(os.path.join(dd, "airspace.json"), encoding="utf-8"))
            except Exception:
                continue
            add_positions(ds, p.get("positions"))
            own = {}
            dfl = os.path.join(dd, "ownership", "default.json")
            if os.path.exists(dfl):
                own = json.load(open(dfl, encoding="utf-8")).get("airspace", {})
            items = a.get("airspace") or {}
            items = [dict(v, _key=k) for k, v in items.items()] if isinstance(items, dict) else items
            for icao, ap in (a.get("airports") or {}).items():
                self.vg_airports[icao] = dict(ap, ds=ds)
            add_volumes(ds, items, own_override=own, dynamic=True, groups=a.get("groups"))

    # ---------- consultas ----------
    def volume_at(self, lat, lon, fl):
        """Volumen más específico que contiene el punto a ese nivel; si no hay, el FIR de VATSpy."""
        pt = Point(lon, lat)
        best = None
        for i in self._tree.query(pt):
            v = self.volumes[int(i)]
            if v.fl_min <= fl <= v.fl_max and v.geom.contains(pt):
                if best is None or (v.kind != "oceanic" and (best.kind == "oceanic" or v.area < best.area)):
                    best = v
        if best is not None:
            return best
        cands = [self.firs[int(i)] for i in self._fir_tree.query(pt)]
        cands = [f for f in cands if f.geom.contains(pt)]
        if not cands:
            return None
        return min(cands, key=lambda f: f.area)

    def fir_units_for(self, root):
        """'EDGG_SH' -> ['F:EDGG_SH', 'F:EDGG']: todos los prefijos de VATSpy que encajan
        (el sector y el FIR completo, para el top-down dentro del FIR)."""
        if not hasattr(self, "_fir_pref_set"):
            self._fir_pref_set = {p for p, _ in self.fir_prefixes}
        out, parts = [], root.split("_")
        for i in range(len(parts), 0, -1):
            pref = "_".join(parts[:i])
            if pref in self._fir_pref_set:
                out.append(f"F:{pref}")
        return out

    def resolve_airport(self, pre):
        if pre in self.airports:
            return pre
        if pre in self.lid_index:
            return self.lid_index[pre]
        if len(pre) == 3 and ("K" + pre) in self.airports:
            return "K" + pre
        return None


def _nf(f):
    try:
        return f"{float(f):.3f}"
    except (TypeError, ValueError):
        return None
