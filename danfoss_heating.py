#!/usr/bin/env python3
"""
Collecteur d'historique pour thermostats Danfoss Ally (API cloud officielle).

À chaque exécution, le script lit l'état actuel de tous vos appareils et AJOUTE
les relevés dans une base SQLite (danfoss_history.db). Lancé régulièrement
(cron), il construit l'historique que l'API ne fournit pas.

Prérequis :
  pip install requests
  Clés API (Key + Secret) créées sur https://developer.danfoss.com

Identifiants (au choix) :
  - variables d'environnement DANFOSS_API_KEY et DANFOSS_API_SECRET
  - ou fichier ~/.danfoss_env contenant deux lignes :
        DANFOSS_API_KEY=xxxx
        DANFOSS_API_SECRET=yyyy
    (pensez à : chmod 600 ~/.danfoss_env)

Utilisation :
  python danfoss_heating.py                  # collecte silencieuse (pour cron)
  python danfoss_heating.py -v               # collecte + affichage du résumé
  python danfoss_heating.py --export out.csv # exporte tout l'historique en CSV
  python danfoss_heating.py --db /chemin/historique.db

Exemple de cron (toutes les 10 minutes) :
  */10 * * * * /usr/bin/python3 /chemin/danfoss_heating.py >> /chemin/danfoss.log 2>&1
"""
import argparse
import base64
import csv
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone

import requests

BASE_URL = "https://api.danfoss.com"
TOKEN_URL = f"{BASE_URL}/oauth2/token"
DEVICES_URL = f"{BASE_URL}/ally/devices"

# Codes dont la valeur brute est en dixièmes de °C
TENTH_DEGREE_CODES = {
    "temp_current", "temp_set", "manual_mode_fast", "at_home_setting",
    "leaving_home_setting", "pause_setting", "holiday_setting",
    "manual_mode_setting", "upper_temp", "lower_temp", "va_temperature",
}

SUMMARY_CODES = ("temp_current", "temp_set", "mode", "work_state",
                 "output_status", "battery_percentage", "window_state")


def load_credentials():
    key = os.environ.get("DANFOSS_API_KEY")
    secret = os.environ.get("DANFOSS_API_SECRET")
    if key and secret:
        return key, secret
    path = os.path.expanduser("~/.danfoss_env")
    if os.path.exists(path):
        vals = {}
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    vals[k.strip()] = v.strip().strip('"').strip("'")
        key = vals.get("DANFOSS_API_KEY")
        secret = vals.get("DANFOSS_API_SECRET")
        if key and secret:
            return key, secret
    sys.exit("Identifiants manquants : définissez DANFOSS_API_KEY / DANFOSS_API_SECRET "
             "ou créez ~/.danfoss_env.")


def request_with_retry(method, url, retries=5, **kwargs):
    """Réessaie quelques fois en cas d'erreur réseau ou 5xx / 429."""
    last_exc = None
    for attempt in range(retries):
        try:
            r = requests.request(method, url, timeout=30, **kwargs)
            if r.status_code in (429, 500, 502, 503, 504):
                raise requests.HTTPError(f"HTTP {r.status_code}", response=r)
            r.raise_for_status()
            return r
        except requests.RequestException as e:
            last_exc = e
            if attempt < retries - 1:
                time.sleep(2 ** attempt * 3)  # 3, 6, 12, 24 s
    raise last_exc


def get_token(key, secret):
    creds = base64.b64encode(f"{key}:{secret}".encode()).decode()
    r = request_with_retry(
        "POST", TOKEN_URL,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "Authorization": f"Basic {creds}",
        },
        data={"grant_type": "client_credentials"},
    )
    return r.json()["access_token"]


def api_get(url, token):
    r = request_with_retry(
        "GET", url,
        headers={"Accept": "application/json", "Authorization": f"Bearer {token}"},
    )
    return r.json()


def normalize(value, code):
    if code in TENTH_DEGREE_CODES and isinstance(value, (int, float)) \
            and not isinstance(value, bool):
        return round(value / 10, 1)
    return value


def init_db(path):
    con = sqlite3.connect(path)
    con.execute("""
        CREATE TABLE IF NOT EXISTS readings (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            ts_utc     TEXT NOT NULL,
            device_id  TEXT NOT NULL,
            name       TEXT,
            code       TEXT NOT NULL,
            value_num  REAL,
            value_text TEXT
        )
    """)
    con.execute("CREATE INDEX IF NOT EXISTS idx_dev_code_ts "
                "ON readings(device_id, code, ts_utc)")
    con.commit()
    return con


def split_value(v):
    """Retourne (valeur numérique ou None, texte)."""
    if isinstance(v, bool):
        return (1.0 if v else 0.0), str(v)
    if isinstance(v, (int, float)):
        return float(v), str(v)
    return None, None if v is None else str(v)


def collect(db_path, verbose):
    key, secret = load_credentials()
    ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        token = get_token(key, secret)
        devices = api_get(DEVICES_URL, token).get("result", [])
    except requests.RequestException as e:
        # Panne passagère côté Danfoss : on le note en une ligne et on passe
        # au prochain cycle (la base n'est pas touchée).
        print(f"[{ts}] API Danfoss indisponible, cycle ignoré : {e}", file=sys.stderr)
        return False
    con = init_db(db_path)
    n = 0

    for dev in devices:
        dev_id = dev.get("id")
        name = dev.get("name", dev_id)
        if "gateway" in str(name).lower():
            continue  # la passerelle n'a pas de mesures et renvoie HTTP 500
        try:
            status = api_get(f"{DEVICES_URL}/{dev_id}/status", token).get("result", [])
        except requests.RequestException as e:
            print(f"[{ts}] échec lecture {name} ({dev_id}) : {e}", file=sys.stderr)
            continue

        values = {}
        for item in status:
            code = item.get("code")
            if not code:
                continue
            val = normalize(item.get("value"), code)
            values[code] = val
            num, txt = split_value(val)
            con.execute(
                "INSERT INTO readings (ts_utc, device_id, name, code, value_num, value_text) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (ts, dev_id, name, code, num, txt),
            )
            n += 1

        if verbose:
            print(f"\n== {name} ({dev_id}) ==")
            for k in SUMMARY_CODES:
                if k in values:
                    print(f"  {k:20s} {values[k]}")

    con.commit()
    con.close()
    print(f"[{ts}] {len(devices)} appareil(s), {n} relevé(s) ajouté(s) à {db_path}")
    return True


USEFUL_CODES = ("temp_current", "temp_set", "output_status", "mode", "SetpointChangeSource",
                "at_home_setting", "leaving_home_setting", "pause_setting",
                "holiday_setting", "manual_mode_fast", "humidity_value")


def export_csv(db_path, out_path, since=None, useful_only=False):
    """Export CSV (compressé en gzip si le nom finit par .gz).
    since : 'AAAA-MM-JJ' ; useful_only : seulement les codes utiles à l'analyse."""
    import gzip
    if not os.path.exists(db_path):
        sys.exit(f"Base introuvable : {db_path}")
    con = sqlite3.connect(db_path)
    where, params = [], []
    if since:
        where.append("ts_utc >= ?")
        params.append(since)
    if useful_only:
        where.append("code IN (%s)" % ",".join("?" * len(USEFUL_CODES)))
        params.extend(USEFUL_CODES)
    sql = ("SELECT ts_utc, device_id, name, code, value_num, value_text FROM readings"
           + (" WHERE " + " AND ".join(where) if where else "")
           + " ORDER BY ts_utc, device_id, code")
    cur = con.execute(sql, params)
    opener = (lambda p: gzip.open(p, "wt", newline="", encoding="utf-8")) \
        if out_path.endswith(".gz") else (lambda p: open(p, "w", newline="", encoding="utf-8"))
    with opener(out_path) as f:
        w = csv.writer(f)
        w.writerow(["ts_utc", "device_id", "name", "code", "value_num", "value_text"])
        w.writerows(cur)
    con.close()
    print(f"Export écrit : {out_path} ({os.path.getsize(out_path) / 1e6:.1f} Mo)")


def main():
    p = argparse.ArgumentParser(description="Historique thermostats Danfoss Ally")
    p.add_argument("--db", default="danfoss_history.db", help="fichier SQLite")
    p.add_argument("--export", metavar="CSV", help="exporte l'historique en CSV puis quitte")
    p.add_argument("--depuis", metavar="AAAA-MM-JJ", help="avec --export : seulement depuis cette date")
    p.add_argument("--utile", action="store_true",
                   help="avec --export : seulement les mesures utiles à l'analyse (bien plus léger)")
    p.add_argument("-v", "--verbose", action="store_true", help="affiche le résumé")
    args = p.parse_args()

    if args.export:
        export_csv(args.db, args.export, args.depuis, args.utile)
    else:
        collect(args.db, args.verbose)  # un cycle raté n'est pas une erreur


if __name__ == "__main__":
    main()
