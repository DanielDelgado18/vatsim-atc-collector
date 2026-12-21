"""SQLite: sesiones históricas, ajustes, diccionario de frecuencias, eventos y bookings."""
import sqlite3, json, threading, time
from .config import DB_PATH

_lock = threading.RLock()
_conn = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions(callsign TEXT, start INTEGER, end INTEGER, rating INTEGER, cid INTEGER,
  PRIMARY KEY(callsign, start));
CREATE INDEX IF NOT EXISTS ix_sessions_start ON sessions(start);
CREATE TABLE IF NOT EXISTS sync_state(source TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS freq_dict(callsign TEXT, frequency TEXT, count INTEGER, last_seen TEXT,
  PRIMARY KEY(callsign, frequency));
CREATE TABLE IF NOT EXISTS ctl_sessions(callsign TEXT, logon TEXT, cid INTEGER, facility INTEGER, frequency TEXT,
  first_seen TEXT, last_seen TEXT, snapshots INTEGER, text TEXT, PRIMARY KEY(callsign, logon));
CREATE TABLE IF NOT EXISTS blobs(key TEXT PRIMARY KEY, value TEXT, updated REAL);
CREATE TABLE IF NOT EXISTS flights(id INTEGER PRIMARY KEY AUTOINCREMENT, created REAL, source TEXT,
  dep TEXT, arr TEXT, dep_time INTEGER, eta INTEGER, aircraft TEXT,
  p_dep REAL, p_route REAL, p_arr REAL, score REAL, track TEXT,
  auto_dep INTEGER, auto_route REAL, auto_arr INTEGER,
  user_dep INTEGER, user_route INTEGER, user_arr INTEGER, note TEXT);
"""

def conn():
    global _conn
    with _lock:
        if _conn is None:
            _conn = sqlite3.connect(DB_PATH, check_same_thread=False)
            _conn.executescript(SCHEMA)
            cols = [r[1] for r in _conn.execute("PRAGMA table_info(sessions)")]
            if "cid" not in cols:
                _conn.execute("ALTER TABLE sessions ADD COLUMN cid INTEGER"); _conn.commit()
            _conn.execute("PRAGMA journal_mode=WAL")
        return _conn

def q(sql, args=()):
    with _lock:
        return conn().execute(sql, args).fetchall()

def x(sql, args=()):
    with _lock:
        c = conn(); c.execute(sql, args); c.commit()

def xmany(sql, rows):
    with _lock:
        c = conn(); c.executemany(sql, rows); c.commit()

def get_state(k, default=None):
    r = q("SELECT value FROM sync_state WHERE source=?", (k,))
    return r[0][0] if r else default

def set_state(k, v):
    x("INSERT OR REPLACE INTO sync_state VALUES(?,?)", (k, str(v)))

def get_setting(k, default=None):
    r = q("SELECT value FROM settings WHERE key=?", (k,))
    return r[0][0] if r else default

def set_setting(k, v):
    if v is None:
        x("DELETE FROM settings WHERE key=?", (k,))
    else:
        x("INSERT OR REPLACE INTO settings VALUES(?,?)", (k, str(v)))

def put_blob(k, obj):
    x("INSERT OR REPLACE INTO blobs VALUES(?,?,?)", (k, json.dumps(obj), time.time()))

def get_blob(k):
    r = q("SELECT value, updated FROM blobs WHERE key=?", (k,))
    return (json.loads(r[0][0]), r[0][1]) if r else (None, None)
