"""Restricciones de servicio top-down declaradas por el controlador en su texto (controller info).

Ejemplos reales del feed:
  "I control CHA, GSO, AGS"                      -> solo esos aeropuertos
  "providing top down service for MYNN, MYGF"    -> solo esos
  "ZDC does NOT provide terminal service for PHL"-> todos menos PHL
  "I do not control Orlando"                     -> todos menos los que se llamen Orlando
  "No top down" / "Enroute only"                 -> ninguno (pero "CPDLC ... (Enroute only)" no cuenta)
"""
import re

NO_SVC_FREQ = "199.998"   # conectado sin frecuencia: no está controlando

_CODE = r"[A-Z0-9]{3,4}\b"
_ITEM = rf"(?-i:{_CODE}|[A-Z][a-z]+(?:\s[A-Z][a-z]+)?)"
_SEP = r"(?:\s*(?:,\s*(?:and\s+)?|/|&|\band\b)\s*|\s+(?=(?-i:[A-Z0-9]{3,4}\b)))"   # también "KJFK KEWR KLGA"
_LIST = rf"({_ITEM}(?:{_SEP}{_ITEM})*)"

_ONLY = [
    re.compile(rf"\bI\s+(?:only\s+)?control\s+{_LIST}", re.I),
    re.compile(rf"(?:^|\|\s*)(?:only\s+)?controlling\s+{_LIST}", re.I),
    re.compile(rf"\btop[\s-]?down\s+(?:radar\s+|ATC\s+|ATS\s+)?(?:services?\s+)?(?:only\s+)?(?:for|to|at|over)\s+{_LIST}", re.I),
    re.compile(rf"\btop[\s-]?down(?:\s+fields)?\s*[-:]?\s+(?=(?-i:[A-Z0-9]{{3,4}}\b)){_LIST}", re.I),   # "Top-down RPLC, RPLL"
]
_NOT = [
    re.compile(rf"\b(?:do(?:es)?\s*n[o']?t|no|not)\s+(?:provid\w*\s+)?(?:top[\s-]?down|terminal service|control|coverage)\s*(?:services?\s+)?(?:for|of|at|over|to)?\s*{_LIST}", re.I),
    re.compile(rf"\bexcept(?:\s+for)?\s+{_LIST}", re.I),
    re.compile(rf"\bnot\s+(?:covering|controlling)\s+{_LIST}", re.I),
    re.compile(rf",\s*(?:but\s+)?not\s+{_LIST}", re.I),                 # "I control Tampa, not Orlando"
    re.compile(rf"\bnot\s+control\w*\s+(?-i:[A-Z]{{3,4}})\s+TRACON\s*\(({_ITEM}(?:{_SEP}{_ITEM})*)\)", re.I),   # "NOT CONTROL TPA TRACON (LAL, SRQ)"
]
_NONE = [
    re.compile(r"\bnot\s+provid\w*\s+(?:ATC|control)\s+(?:for|to)\s+IFR", re.I),            # FIS: solo información
    re.compile(r"\bVFR\b[^|]{0,25}\bonly\b", re.I),
    re.compile(r"\bno\s+top[\s-]?down\b(?!\s+(?:for|to|at|over)\s+[A-Z])", re.I),
    re.compile(r"\btop[\s-]?down\s+(?:service\s+)?(?:is\s+)?not\s+(?:provided|available)\b", re.I),
]
# "Covering BIKF & BIRK top-down", "Covering JFK top down": solo esos, salvo que el resto del segmento
# sea amplio ("and satellites", "other ... airports", FIRs, "if local ... offline")
_COVER = re.compile(rf"\b(?:covering|covers)\s+(?:top[\s-]?down\s+)?(?=(?-i:[A-Z0-9]{{3,4}}\b)){_LIST}([^|]*)", re.I)
_COVER_BROAD = re.compile(r"\bsat(?:s|el+ites?)\b|airports|sectors?\b|\bTMA\b|\bareas?\b|\bFIRs?\b|\bapron|"
                          r"\b(?:if|when|where)\s+(?:no\s+)?local|\bother\b|\d{3}\.\d|\bFL\s?\d{3}\s+and\s+above|"
                          r"\babove\s+FL|^\s*(?:covering|covers)\s+\S+\s+for\b|[A-Z]{4}/[A-Z]{2}\b", re.I)
_ENROUTE_ONLY = re.compile(r"\b(?:en[\s-]?route|enroute)\s+(?:services?\s+)?only\b", re.I)
# señales de cobertura amplia: si aparecen, una lista "solo X" no restringe (p. ej. "+ satellites")
_BROAD = re.compile(r"satellites|coverage within|\bcovering\s+(?:all\b|(?-i:[a-z]))|\bTRACONs?\b|all (?:towered )?airports", re.I)
_STOP = {"SFC", "GND", "UNL", "MSL", "AGL", "ATS", "FIS", "IFR", "VFR",
         "THE", "AND", "FOR", "ALL", "ATC", "NOT", "TOP", "DOWN", "ONLY", "WITH", "ABOVE", "BELOW", "CPDLC",
         "KUSA", "TRACON", "FEEDBACK", "CHARTS", "SERVICE", "TERMINAL",
         "DEL", "RMP", "TWR", "APP", "DEP", "CTR", "FSS", "RWY", "TWY"}


def _items(s):
    out = []
    for it in re.split(_SEP, s):
        it = it.strip()
        if it and len(it) >= 3 and it.upper() not in _STOP:
            out.append(it)
    return out


def parse(lines):
    """-> dict(mode='all'|'only'|'none', include=[...], exclude=[...]) con códigos o nombres tal cual."""
    res = dict(mode="all", include=[], exclude=[])
    for line in lines or []:
        line = line.replace("-", "-")
        for rx in _NONE:
            if rx.search(line):
                res["mode"] = "none"
        m = _ENROUTE_ONLY.search(line)
        if m and "CPDLC" not in line[:m.start()].upper():
            res["mode"] = "none"
        for rx in _NOT:
            for m in rx.finditer(line):
                res["exclude"] += _items(m.group(1))
        for m in _COVER.finditer(line):
            pre = line[max(0, m.start() - 25):m.start()].lower()
            its = _items(m.group(1))
            if (_COVER_BROAD.search(m.group(0)) or re.search(r"\bnot\b|n't|\balso\s*$", pre)
                    or not its or not all(re.fullmatch(r"[A-Z0-9]{3,4}", i) for i in its)):
                continue
            res["include"] += its
        for rx in _ONLY:
            for m in rx.finditer(line):
                pre = line[max(0, m.start() - 25):m.start()].lower()
                if re.search(r"\bnot\b|n't|\bno\s*$|\bno\s+\w+\s*$", pre):
                    continue
                res["include"] += _items(m.group(1))
    if res["include"] and res["mode"] != "none":
        res["mode"] = "all" if any(_BROAD.search(x or "") for x in lines) else "only"
        if res["mode"] == "all":
            res["include"] = []
    return res


def matches(item, icao, airport, resolve):
    """¿El elemento del texto (código o nombre) se refiere a este aeropuerto?"""
    if item.isupper() or any(ch.isdigit() for ch in item):
        r = resolve(item.upper())
        return r == icao or item.upper() == icao
    name = (airport or {}).get("name", "")
    return bool(re.search(rf"\b{re.escape(item)}\b", name, re.I))
