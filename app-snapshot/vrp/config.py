import os
from pathlib import Path

# Raíz del proyecto en el PC: Documentos\VATSIM Route Planner (backend/ está dentro)
ROOT = Path(os.environ.get("VRP_ROOT", Path(__file__).resolve().parents[2]))
DATA = ROOT / "data"
EXT = DATA / "ext"
CACHE = DATA / "cache"
COLLECTOR = ROOT / "collector"
DB_PATH = DATA / "vrp.sqlite"
STATIC = Path(__file__).resolve().parent / "static"

for p in (DATA, EXT, CACHE):
    p.mkdir(parents=True, exist_ok=True)

URL_HISTORY = "https://api.vatsim.net/v2/atc/history"
URL_LIVE = "https://data.vatsim.net/v3/vatsim-data.json"
URL_EVENTS = "https://my.vatsim.net/api/v2/events/latest"
URL_BOOKINGS = "https://atc-bookings.vatsim.net/api/booking"
CLOUD_COLLECTOR = "https://raw.githubusercontent.com/DanielDelgado18/vatsim-atc-collector/main/data/sessions/{month}.csv"
CLOUD_START = "2026-12"
URL_SIMBRIEF = "https://www.simbrief.com/api/xml.fetcher.php"
REPOS = {
    "vatglasses-data": "https://codeload.github.com/lennycolton/vatglasses-data/zip/refs/heads/main",
    "vatspy-data-project": "https://codeload.github.com/vatsimnetwork/vatspy-data-project/zip/refs/heads/master",
    "simaware-tracon-project": "https://codeload.github.com/vatsimnetwork/simaware-tracon-project/zip/refs/heads/main",
}
OURAIRPORTS = {
    "airports.csv": "https://raw.githubusercontent.com/davidmegginson/ourairports-data/main/airports.csv",
    "runways.csv": "https://raw.githubusercontent.com/davidmegginson/ourairports-data/main/runways.csv",
}
HISTORY_DAYS = 365
SLOT_MIN = 15  # resolución del modelo
USER_AGENT = "VATSIM-Route-Planner/0.1 (uso personal)"

AIRCRAFT = [
    {"id": "A320", "name": "Airbus A320", "cruise_tas_kt": 450, "cruise_fl": 360, "min_runway_ft": 6000, "large_only": False,
     "range_nm": 3300, "note": "Aeropuertos con pista de 6.000 ft o más; hasta ~3.300 NM"},
    {"id": "B787", "name": "Boeing 787-9", "cruise_tas_kt": 488, "cruise_fl": 400, "min_runway_ft": 8500, "large_only": False,
     "range_nm": 7500, "note": "Aeropuertos medianos o grandes con pista de 8.500 ft o más; hasta ~7.500 NM"},
    {"id": "A350", "name": "Airbus A350-900", "cruise_tas_kt": 488, "cruise_fl": 400, "min_runway_ft": 8500, "large_only": False,
     "range_nm": 8000, "note": "Aeropuertos medianos o grandes con pista de 8.500 ft o más; hasta ~8.000 NM"},
    # familia 777: -200ER, -200LR, -300ER (y F). Pista y alcance cubren a toda la familia; el 200LR es el de más alcance.
    {"id": "B777", "name": "Boeing 777 (familia)", "cruise_tas_kt": 490, "cruise_fl": 380, "min_runway_ft": 9000, "large_only": False,
     "range_nm": 8500, "note": "777-200ER/LR, 300ER: aeropuertos medianos o grandes con pista de 9.000 ft o más; hasta ~8.500 NM (200LR). "
                               "Para 300ER más allá de ~7.300 NM, revisa en SimBrief"},
    {"id": "A380", "name": "Airbus A380-800", "cruise_tas_kt": 488, "cruise_fl": 380, "min_runway_ft": 10000, "large_only": True,
     "range_nm": 8000, "note": "Solo aeropuertos grandes con pista de 10.000 ft o más; hasta ~8.000 NM"},
]
REGIONS = []  # v0.2: búsqueda mundial
LEVELS = [
    {"id": "ANY", "name": "Cualquier ATC (incluye top-down)"},
    {"id": "APP", "name": "Aproximación o mejor"},
    {"id": "TWR", "name": "Torre"},
]
