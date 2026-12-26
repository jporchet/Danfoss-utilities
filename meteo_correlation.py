#!/usr/bin/env python3
"""
Corrélation chauffage / météo (station MeteoSuisse Genève-Cointrin, GVE).

Lit l'historique collecté par danfoss_heating.py (SQLite), télécharge les mesures
10 minutes de la station GVE (données ouvertes MeteoSuisse, heures en UTC),
associe à chaque relevé la météo la plus proche, puis écrit :
  - un CSV détaillé (chauffage + météo) pour vos propres analyses
  - un résumé affiché : part de temps de chauffe par pièce selon la
    température extérieure, et corrélation.

Prérequis : pip install requests

Utilisation :
  python meteo_correlation.py --db danfoss_history.db
  python meteo_correlation.py --db danfoss_history.db --out jointure.csv
  python meteo_correlation.py --db danfoss_history.db --weather-file gve.csv
      (--weather-file : CSV MeteoSuisse déjà téléchargé, au lieu du téléchargement)

Sorties supplémentaires (analyse par jour, plus parlante que par relevé) :
  chauffage_jour.csv     une ligne par pièce et par jour (heures de chauffe, météo)
  chauffage_meteo.html   graphiques : heures de chauffe/jour selon la température
                         extérieure moyenne du jour, par pièce (à ouvrir dans un
                         navigateur, aucune dépendance)
  soleil_jour.csv        ensoleillement par jour des façades est (chambres) et ouest (salon),
                         calculé avec la position du soleil et le rayonnement de Cointrin
  Tous les fichiers générés sont écrits dans le dossier 'exports' situé à côté du
  script (créé au besoin). Autre dossier : --outdir /chemin/dossier
  --min-readings N       nombre minimum de relevés pour retenir un jour (défaut 100,
                         soit environ 17 h de données à raison d'un relevé / 10 min)

Compteur d'énergie (optionnel) : déposez les fichiers .ods du gérant dans le dossier
'energie' situé à côté du script (ou --energie /chemin). Le script lit l'index du
compteur repéré par son étiquette (--compteur JMP), calcule la consommation par jour,
la compare à la température extérieure (jour, veille, ou moyenne des deux : la
meilleure relation est retenue) et ajoute un graphique. Fichiers produits :
  energie_jour.csv       une ligne par jour (consommation, météo, heures de chauffe)
  Les envois qui se chevauchent sont fusionnés sans doublon.
  --unite kWh            unité affichée (l'index est supposé déjà dans cette unité)

Courbes « consigne et température » : pour chaque pièce, un graphique du temps avec
la consigne DU MODE en cours (présent, absent, pause, vacances, manuel), la température
mesurée, la température extérieure (Cointrin), une bande indiquant le mode et, en fond
rose, les moments où le chauffage est actif. Le programme horaire est ignoré : seul le
mode relevé à chaque capture compte, avec la consigne réglée pour ce mode. Le résumé
donne la part du temps où la température est à ±0,5 °C de cette consigne.
  --courbe-jours N       nombre de jours affichés (défaut 7)

Archivage : à chaque exécution, une copie du fichier HTML est enregistrée dans le dossier
'archive' (à côté du script, créé au besoin ; autre dossier : --archive /chemin), avec la
date et l'heure de modification du fichier dans son nom, par exemple
chauffage_meteo_2026-12-16_12-05-30.html.

Repères d'événements (ex. un réglage de vanne) : une ligne verticale avec son libellé
est tracée sur les courbes. Deux façons de les déclarer, cumulables :
  - fichier 'evenements.txt' à côté du script, une ligne par événement :
        2026-12-13 14:00 | Circuit 5 (baie vitrée) partiellement fermé
    (heure locale ; l'heure peut être omise ; les lignes commençant par # sont ignorées)
  - option répétable : --evenement "2026-12-13 14:00=Circuit 5 partiellement fermé"
"""
import argparse
import bisect
import csv
import glob
import io
import math
import os
import re
import shutil
import sqlite3
import sys
import zipfile
import xml.etree.ElementTree as ET
from html import escape
from collections import defaultdict
from datetime import datetime, timedelta, timezone, tzinfo

STAC_ITEM = ("https://data.geo.admin.ch/api/stac/v1/collections/"
             "ch.meteoschweiz.ogd-smn/items/gve")

# Paramètres MeteoSuisse (10 min) -> nom de colonne de sortie
PARAMS = {
    "tre200s0": "temp_ext",        # température de l'air à 2 m (valeur instantanée)
    "gre000z0": "rayonnement",     # rayonnement global (W/m2, moyenne 10 min)
    "fu3010z0": "vent_kmh",        # vitesse du vent (km/h, moyenne 10 min)
}

MAX_GAP = timedelta(minutes=10)    # écart max entre relevé et mesure météo
BINS = [(-99, 0, "< 0 °C"), (0, 5, "0 à 5 °C"), (5, 10, "5 à 10 °C"),
        (10, 99, "≥ 10 °C")]


# Mode du thermostat -> code de la consigne attachée à ce mode
MODE_SETTING = {"at_home": "at_home_setting", "leaving_home": "leaving_home_setting",
                "pause": "pause_setting", "holiday": "holiday_setting",
                "manual": "manual_mode_fast"}
MODE_LABEL = {"at_home": "présent", "leaving_home": "absent", "pause": "pause",
              "holiday": "vacances", "manual": "manuel"}
MODE_CLASS = {"at_home": "m-home", "leaving_home": "m-away", "pause": "m-pause",
              "holiday": "m-holiday", "manual": "m-manual"}


# ---------------------------------------------------------------- météo
def parse_weather_csv(text):
    """CSV MeteoSuisse (séparateur ;) -> liste triée de (datetime UTC, dict)."""
    rows = csv.reader(io.StringIO(text), delimiter=";")
    header = [h.strip().strip('"') for h in next(rows)]
    ts_col = next((i for i, h in enumerate(header) if "timestamp" in h.lower()), 0)
    cols = {p: header.index(p) for p in PARAMS if p in header}
    if "tre200s0" not in cols:
        sys.exit("Colonne de température (tre200s0) introuvable dans le CSV météo. "
                 f"Colonnes présentes : {header}")
    out = {}
    for r in rows:
        if len(r) <= ts_col or not r[ts_col].strip():
            continue
        try:
            ts = datetime.strptime(r[ts_col].strip().strip('"'), "%d.%m.%Y %H:%M")
        except ValueError:
            continue
        ts = ts.replace(tzinfo=timezone.utc)
        vals = {}
        for p, i in cols.items():
            try:
                vals[PARAMS[p]] = float(r[i])
            except (ValueError, IndexError):
                vals[PARAMS[p]] = None
        out[ts] = vals
    return sorted(out.items())


def download_weather():
    import requests
    r = requests.get(STAC_ITEM, timeout=30, headers={"Accept": "application/json"})
    r.raise_for_status()
    assets = r.json().get("assets", {})
    wanted = [(k, v["href"]) for k, v in assets.items()
              if "_t_recent" in k or "_t_now" in k]
    if not wanted:
        sys.exit("Aucun fichier 10 minutes (recent/now) trouvé pour la station GVE. "
                 f"Fichiers listés : {list(assets)[:20]}")
    merged = {}
    # 'recent' d'abord, puis 'now' qui écrase les doublons (plus récent)
    for key, href in sorted(wanted, key=lambda kv: "_t_now" in kv[0]):
        resp = requests.get(href, timeout=60)
        resp.raise_for_status()
        text = resp.content.decode("cp1252", errors="replace")
        merged.update(dict(parse_weather_csv(text)))
        print(f"Météo : {key} ({len(merged)} mesures cumulées)")
    return sorted(merged.items())


# ---------------------------------------------------------------- chauffage
def load_heating(db_path):
    """Retourne {device: {"name":..., "rows":[(ts, temp, consigne, chauffe)]}}."""
    con = sqlite3.connect(db_path)
    cur = con.execute(
        "SELECT ts_utc, device_id, name, code, value_num, value_text FROM readings "
        "WHERE code IN ('temp_current','temp_set','output_status','mode',"
        "'SetpointChangeSource','at_home_setting','leaving_home_setting',"
        "'pause_setting','holiday_setting','manual_mode_fast') "
        "ORDER BY ts_utc")
    snap = defaultdict(dict)   # (ts, device) -> valeurs
    names = {}
    for ts, dev, name, code, num, txt in cur:
        names[dev] = name
        d = snap[(ts, dev)]
        if code == "output_status":
            # égalité exacte : "Inactive" contient "active"
            d["chauffe"] = 1 if (txt or "").strip().lower() == "active" else 0
        elif code == "mode":
            d["mode"] = (txt or "").strip().lower() or None
        elif code == "SetpointChangeSource":
            d["src"] = (txt or "").strip().lower() or None
        else:
            d[code] = num
    con.close()
    devices = defaultdict(list)
    for (ts, dev), d in snap.items():
        if "chauffe" not in d or d.get("temp_current") is None:
            continue
        t = datetime.fromisoformat(ts)
        mode = d.get("mode")
        extra = {"mode": mode, "src": d.get("src"),
                 "mset": d.get(MODE_SETTING.get(mode)) if mode else None}
        devices[dev].append(((t, d["temp_current"], d.get("temp_set"), d["chauffe"]),
                             extra))
    out = {}
    for dev, items in devices.items():
        items.sort(key=lambda it: it[0][0])
        out[dev] = {"name": names[dev], "rows": [it[0] for it in items],
                    "extra": [it[1] for it in items]}
    return out


# ---------------------------------------------------------------- jointure
def nearest(times, weather, t):
    i = bisect.bisect_left(times, t)
    best = None
    for j in (i - 1, i):
        if 0 <= j < len(times):
            gap = abs(times[j] - t)
            if gap <= MAX_GAP and (best is None or gap < best[0]):
                best = (gap, weather[j][1])
    return best[1] if best else None


def pearson(xs, ys):
    n = len(xs)
    if n < 3:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    sx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    sy = math.sqrt(sum((y - my) ** 2 for y in ys))
    if sx == 0 or sy == 0:
        return None
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / (sx * sy)


# ---------------------------------------------------------------- par jour
class _ZurichTZ(tzinfo):
    """Europe/Zurich sans base de fuseaux horaires (NAS, Windows sans tzdata) :
    heure d'été du dernier dimanche de mars au dernier dimanche d'octobre, 01:00 UTC."""
    H1, H2 = timedelta(hours=1), timedelta(hours=2)

    @staticmethod
    def _last_sunday(year, month):
        d = datetime(year, month, 31)
        return d - timedelta(days=(d.weekday() + 1) % 7)

    def _dst_utc(self, year):
        return (self._last_sunday(year, 3).replace(hour=1),
                self._last_sunday(year, 10).replace(hour=1))

    def utcoffset(self, dt):
        w = dt.replace(tzinfo=None)
        start, end = self._dst_utc(w.year)
        if start + self.H1 <= w < end + self.H1:
            return self.H2
        if end + self.H1 <= w < end + self.H2:      # 02:00-03:00 d'octobre, ambigu
            return self.H1 if dt.fold else self.H2
        return self.H1

    def dst(self, dt):
        return self.H1 if self.utcoffset(dt) == self.H2 else timedelta(0)

    def tzname(self, dt):
        return "CEST" if self.utcoffset(dt) == self.H2 else "CET"

    def fromutc(self, dt):
        u = dt.replace(tzinfo=None)
        start, end = self._dst_utc(u.year)
        off = self.H2 if start <= u < end else self.H1
        return (u + off).replace(tzinfo=self, fold=1 if end <= u < end + self.H1 else 0)


def local_tz():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo("Europe/Zurich"), "Europe/Zurich"
    except Exception:
        return _ZurichTZ(), "Europe/Zurich (règles intégrées)"


def daily_summary(joined, min_readings):
    """Agrège par pièce et par jour local. Retourne (lignes, jours_exclus)."""
    tz, tzname = local_tz()
    groups = defaultdict(list)
    for name, ts, temp, setp, on, w in joined:
        groups[(name, ts.astimezone(tz).date())].append((on, temp, w))
    rows, excluded = [], 0
    for (name, day), items in sorted(groups.items()):
        if len(items) < min_readings:
            excluded += 1
            continue
        n = len(items)
        ext = [w["temp_ext"] for _, _, w in items if w.get("temp_ext") is not None]
        rad = [w["rayonnement"] for _, _, w in items if w.get("rayonnement") is not None]
        wind = [w["vent_kmh"] for _, _, w in items if w.get("vent_kmh") is not None]
        rows.append({
            "piece": name, "jour": day.isoformat(), "releves": n,
            "heures_chauffe": round(24 * sum(o for o, _, _ in items) / n, 2),
            "temp_piece_moy": round(sum(t for _, t, _ in items) / n, 2),
            "temp_ext_moy": round(sum(ext) / len(ext), 2) if ext else None,
            "rayonnement_moy": round(sum(rad) / len(rad), 1) if rad else None,
            "vent_kmh_moy": round(sum(wind) / len(wind), 1) if wind else None,
        })
    return rows, excluded, tzname


def regression(xs, ys):
    """Pente (h par °C), ordonnée, corrélation. None si pas assez de points."""
    n = len(xs)
    if n < 3:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx == 0:
        return None
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
    return slope, my - slope * mx, pearson(xs, ys)


def svg_scatter(title, pts, reg, w=380, h=270, ymax=24,
                ylabel="heures de chauffe / jour", unit="h",
                xlabel="température extérieure moyenne du jour (°C)"):
    l, r, t, b = 48, 14, 34, 40
    pw, ph = w - l - r, h - t - b
    out = [f'<svg viewBox="0 0 {w} {h}" role="img" aria-label="{escape(title)}">',
           f'<text x="{l}" y="20" class="ttl">{escape(title)}</text>']
    if not pts:
        out.append(f'<text x="{w // 2}" y="{h // 2}" text-anchor="middle" '
                   'class="ax">pas assez de jours complets</text></svg>')
        return "".join(out)
    xs = [x for x, _ in pts]
    x0, x1 = min(xs), max(xs)
    if x1 - x0 < 2:
        x0, x1 = x0 - 1, x1 + 1
    y0, y1 = 0, ymax
    X = lambda v: l + (v - x0) / (x1 - x0) * pw
    Y = lambda v: t + ph - (v - y0) / (y1 - y0) * ph
    for yv in [ymax * i / 4 for i in range(5)]:
        out.append(f'<line x1="{l}" x2="{l + pw}" y1="{Y(yv):.1f}" y2="{Y(yv):.1f}" class="grid"/>'
                   f'<text x="{l - 6}" y="{Y(yv) + 4:.1f}" text-anchor="end" class="ax">{yv:g}</text>')
    for i in range(5):
        xv = x0 + (x1 - x0) * i / 4
        out.append(f'<text x="{X(xv):.1f}" y="{t + ph + 16}" text-anchor="middle" '
                   f'class="ax">{xv:.1f}</text>')
    out.append(f'<text x="{l + pw / 2}" y="{h - 6}" text-anchor="middle" class="ax">'
               f'{escape(xlabel)}</text>')
    out.append(f'<text x="12" y="{t + ph / 2}" text-anchor="middle" class="ax" '
               f'transform="rotate(-90 12 {t + ph / 2})">{escape(ylabel)}</text>')
    if reg:
        slope, icpt, _ = reg
        out.append(f'<line x1="{X(x0):.1f}" y1="{Y(slope * x0 + icpt):.1f}" '
                   f'x2="{X(x1):.1f}" y2="{Y(slope * x1 + icpt):.1f}" class="reg"/>')
    for x, y in pts:
        out.append(f'<circle cx="{X(x):.1f}" cy="{Y(y):.1f}" r="4" class="pt">'
                   f'<title>{x:.1f} °C : {y:.1f} {escape(unit)}</title></circle>')
    out.append("</svg>")
    return "".join(out)


def write_html(path, rows, tzname, min_readings, energy=None, curves=None, solar=None):
    rooms = sorted({r["piece"] for r in rows})
    cards, lines = [], []
    curve_cards = ''.join(
        f'<div class="card wide">{c["svg"]}<p class="sub">{escape(c["text"])}</p></div>'
        for c in (curves or []))
    solar_html = ""
    if solar:
        tb = solar["table"]
        trs = "".join(
            f'<tr><td>{r["jour"][8:10]}.{r["jour"][5:7]}{" (partiel)" if r["partiel"] else ""}</td>'
            f'<td>{r["global_kwh_m2"]:.2f}</td>'
            f'<td>{r["est_kwh_m2"]:.2f}</td><td>{r["est_soleil_direct_h"]:.1f} / {r["est_soleil_possible_h"]:.1f}</td>'
            f'<td>{r["ouest_kwh_m2"]:.2f}</td><td>{r["ouest_soleil_direct_h"]:.1f} / {r["ouest_soleil_possible_h"]:.1f}</td></tr>'
            for r in reversed(tb))
        lk = "".join(
            f'<li>{escape(room)} (façade {f}) : '
            + (f'corrélation {c:+.2f} sur {n} jours' if c is not None
               else f'trop peu de jours ({n})') + '</li>'
            for room, f, c, n in solar["links"])
        solar_html = (
            '<h2>Ensoleillement des façades</h2>'
            '<p class="lead">Calculé avec la position du soleil à Châtelaine et le rayonnement mesuré à Cointrin '
            '(les nuages sont donc pris en compte). Valeurs sur une paroi verticale. La façade ouest tient compte de l\'ombre du balcon supérieur, la façade est de l\'immeuble et du cèdre d\'en face (réglages dans le script). '
            'Ni les bâtiments voisins, ni la taille exacte des fenêtres, ni les murs latéraux du balcon ne sont connus : à lire comme un indice d\'ensoleillement, pas comme un apport de chaleur exact.</p>'
            '<div class="cards">'
            f'<div class="card">{svg_solar_profile(solar["prof"], solar["facades"])}</div>'
            f'<div class="card"><p class="sub">{escape(solar["text"])}</p>'
            '<p class="sub">Soleil direct : heures où le soleil frappe la façade avec plus de 120 W/m2 de rayonnement direct, '
            'sur les heures où il est géométriquement face à elle.</p>'
            f'<ul class="sub">{lk}</ul>'
            '<p class="sub">Corrélation : heures de chauffe par jour une fois retiré l\'effet du froid, comparées au soleil de la façade. '
            'Négative = plus de soleil, moins de chauffe.</p></div>'
            f'<div class="card wide">{svg_solar_days(solar["series"], solar["g"], solar["tz"])}</div>'
            '<div class="card wide"><table class="tb"><thead><tr><th>Jour</th><th>Global horiz. kWh/m2</th>'
            '<th>Est kWh/m2</th><th>Est direct/possible h</th><th>Ouest kWh/m2</th><th>Ouest direct/possible h</th></tr></thead>'
            f'<tbody>{trs}</tbody></table></div></div>')
    if energy:
        cards.append(f'<div class="card">{svg_scatter(energy["title"], energy["pts"], energy["reg"], ymax=energy["ymax"], ylabel=energy["ylabel"], unit=energy["unite"], xlabel=energy["xlabel"])}'
                     f'<p class="sub">{escape(energy["text"])}</p></div>')
        lines.append(("Énergie", energy["text"]))
    for room in rooms:
        pts = [(r["temp_ext_moy"], r["heures_chauffe"]) for r in rows
               if r["piece"] == room and r["temp_ext_moy"] is not None]
        reg = regression([x for x, _ in pts], [y for _, y in pts])
        if reg and reg[2] is not None:
            txt = (f"{len(pts)} jours · pente {reg[0]:+.2f} h par °C · "
                   f"corrélation {reg[2]:+.2f}")
        else:
            txt = f"{len(pts)} jour(s) : trop peu ou température trop stable"
        cards.append(f'<div class="card">{svg_scatter(room, pts, reg)}'
                     f'<p class="sub">{escape(txt)}</p></div>')
        lines.append((room, txt))
    curves_html = ('<h2>Consigne et température mesurée</h2><p class="lead">Fond rose : chauffage actif. Orange : consigne réglée pour le mode en cours (le programme horaire est ignoré). Plus la courbe bleue colle à la courbe orange, mieux la consigne est respectée. Icônes « ciel » (par tranche de 3 h, 6 h ou par jour selon la durée affichée) : soleil = dégagé, soleil et nuage = éclaircies, nuage clair = nuageux, nuage foncé = couvert, croissant = nuit ; estimées d\'après le rayonnement mesuré à Cointrin, ce n\'est pas une observation de la nébulosité.</p><div class="cards">' + curve_cards + '</div>') if curve_cards else ''
    doc = f"""<!doctype html><html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Chauffage et météo</title><style>
:root{{--bg:#fff;--fg:#1c1c1e;--mut:#6b7280;--grid:#e5e7eb;--pt:#2563eb;--reg:#dc2626;--sp:#ea580c;--cur:#2563eb;--extc:#059669;--heat:rgba(220,38,38,.13);--evc:#111827;--mh:#16a34a;--ma:#64748b;--mp:#eab308;--mv:#a855f7;--mm:#f97316;--mo:#9ca3af;--se:#e69f00;--sw:#0072b2;--gh:#9ca3af;--isun:#f0a500;--icld:#b6bcc6;--icld2:#6b7280;--imoon:#8b95a7}}
@media(prefers-color-scheme:dark){{:root{{--bg:#111318;--fg:#e8e8ea;--mut:#9aa0a6;--grid:#2a2d35;--pt:#60a5fa;--reg:#f87171;--sp:#fb923c;--cur:#60a5fa;--extc:#34d399;--heat:rgba(248,113,113,.18);--evc:#f3f4f6;--mh:#4ade80;--ma:#94a3b8;--mp:#facc15;--mv:#c084fc;--mm:#fb923c;--mo:#9ca3af;--se:#f5b83d;--sw:#56a8e0;--gh:#9aa0a6;--isun:#fbbf24;--icld:#7b8494;--icld2:#aab2bf;--imoon:#9aa5b8}}}}
body{{background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,sans-serif;margin:0;padding:20px 16px;max-width:900px;margin:auto}}
h1{{font-size:20px;margin:0 0 4px}}p.lead{{color:var(--mut);margin:0 0 18px}}
.cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:16px}}
.card{{border:1px solid var(--grid);border-radius:10px;padding:8px}}
svg{{width:100%;height:auto}}.ttl{{font-weight:600;font-size:13px;fill:var(--fg)}}
.ax{{font-size:10px;fill:var(--mut)}}.grid{{stroke:var(--grid)}}
line.grid{{stroke:var(--grid);stroke-width:1}}.pt{{fill:var(--pt);fill-opacity:.85}}
.reg{{stroke:var(--reg);stroke-width:1.5;stroke-dasharray:4 3}}
.cards .wide{{grid-column:1/-1}}h2{{font-size:17px;margin:26px 0 4px}}
.sp{{fill:none;stroke:var(--sp);stroke-width:1.8}}.cur{{fill:none;stroke:var(--cur);stroke-width:1.4}}
.extl{{fill:none;stroke:var(--extc);stroke-width:1.4}}.evt{{stroke:var(--evc);stroke-width:1.5;stroke-dasharray:5 3}}
.evl{{font-size:10px;font-weight:600;fill:var(--evc);stroke:var(--bg);stroke-width:3;paint-order:stroke}}
.heat{{fill:var(--heat)}}.msp{{fill:none;stroke:var(--sp);stroke-width:1.2;stroke-dasharray:4 3;opacity:.8}}
.m-home{{fill:var(--mh)}}.m-away{{fill:var(--ma)}}.m-pause{{fill:var(--mp)}}.m-holiday{{fill:var(--mv)}}.m-manual{{fill:var(--mm)}}.m-other{{fill:var(--mo)}}
line.day{{stroke:var(--grid);stroke-width:1;stroke-dasharray:2 3}}
p.sub{{margin:4px 6px 4px;font-size:12px;color:var(--mut)}}
.se{{fill:none;stroke:var(--se);stroke-width:1.8}}.sw{{fill:none;stroke:var(--sw);stroke-width:1.8}}.gh{{fill:none;stroke:var(--gh);stroke-width:1.2}}
.isun{{fill:var(--isun)}}.irays line{{stroke:var(--isun);stroke-width:1.1;stroke-linecap:round}}
.icld{{fill:var(--icld)}}.icld2{{fill:var(--icld2)}}.imoon{{fill:var(--imoon)}}.imask{{fill:var(--bg)}}
ul.sub{{padding-left:22px;margin:4px 6px;font-size:12px;color:var(--mut)}}
table.tb{{border-collapse:collapse;width:100%;font-size:12px}}table.tb th,table.tb td{{border-bottom:1px solid var(--grid);padding:3px 6px;text-align:right}}table.tb th:first-child,table.tb td:first-child{{text-align:left}}</style></head><body>
<h1>Chauffage et température extérieure (Genève-Cointrin)</h1>
<p class="lead">Un point = un jour complet (chauffage : au moins {min_readings} relevés), jours en heure {escape(tzname)}.
Plus la pente est négative, plus la consommation ou le chauffage augmente quand il fait froid. Avec peu de jours, restez prudent.</p>
<div class="cards">{''.join(cards)}</div>
{curves_html}
{solar_html}
</body></html>"""
    with open(path, "w", encoding="utf-8") as f:
        f.write(doc)
    return lines


# ---------------------------------------------------------------- soleil
LAT, LON = 46.2108, 6.1067          # 46°12'39" N, 6°6'24" E (Châtelaine)
FACADE_CLASS = {"est": "se", "ouest": "sw"}


def solar_position(t, lat=LAT, lon=LON):
    """Hauteur et azimut du soleil (degrés, azimut depuis le nord, sens horaire)."""
    d = t.timestamp() / 86400.0 + 2440587.5 - 2451545.0
    L = (280.460 + 0.9856474 * d) % 360
    g = math.radians((357.528 + 0.9856003 * d) % 360)
    lam = math.radians(L + 1.915 * math.sin(g) + 0.020 * math.sin(2 * g))
    eps = math.radians(23.439 - 0.0000004 * d)
    ra = math.atan2(math.cos(eps) * math.sin(lam), math.cos(lam))
    dec = math.asin(math.sin(eps) * math.sin(lam))
    gmst = (280.46061837 + 360.98564736629 * d) % 360
    ha = math.radians((gmst + lon) % 360) - ra
    phi = math.radians(lat)
    alt = math.asin(math.sin(phi) * math.sin(dec)
                    + math.cos(phi) * math.cos(dec) * math.cos(ha))
    az = math.atan2(math.sin(ha), math.cos(ha) * math.sin(phi)
                    - math.tan(dec) * math.cos(phi)) + math.pi
    return math.degrees(alt), math.degrees(az) % 360


def balcony_lit_fraction(alt, cos_inc, depth, height, glazing):
    """Part de la hauteur vitrée (0 à 'glazing' m au-dessus du sol du balcon) qui reçoit
    le soleil direct malgré le surplomb (balcon de l'étage supérieur) : le bord du
    surplomb, à 'height' m et 'depth' m en avant de la vitre, projette son ombre
    jusqu'à height - depth * tan(angle de profil) sur la vitre."""
    if not depth or cos_inc <= 0.01:
        return 1.0
    tan_p = math.sin(math.radians(alt)) / cos_inc
    return max(0.0, min(1.0, (height - depth * tan_p) / glazing))


def facade_irradiance(g, alt, az, facade_az, t, shade=None):
    """Éclairement (W/m2) sur une façade verticale à partir du rayonnement global
    horizontal g. Retourne (total, direct_normal, cos_incidence).
    Séparation direct/diffus : corrélation d'Erbs ; sol réfléchissant : albédo 0,2."""
    sa = math.sin(math.radians(alt))
    cos_inc = max(0.0, math.cos(math.radians(alt))
                  * math.cos(math.radians(az - facade_az)))
    if alt <= 1 or g is None:
        return 0.0, 0.0, cos_inc
    doy = t.timetuple().tm_yday
    g0 = 1361 * (1 + 0.033 * math.cos(2 * math.pi * doy / 365)) * sa
    kt = min(1.0, max(0.0, g / g0)) if g0 > 1 else 0.0
    if kt <= 0.22:
        kd = 1 - 0.09 * kt
    elif kt <= 0.80:
        kd = 0.9511 - 0.1604 * kt + 4.388 * kt ** 2 - 16.638 * kt ** 3 + 12.336 * kt ** 4
    else:
        kd = 0.165
    dh = kd * g
    dni = min(1000.0, max(0.0, (g - dh) / sa)) if alt > 3 else 0.0
    lit = balcony_lit_fraction(alt, cos_inc, *shade) if shade else 1.0
    total = dni * cos_inc * lit + 0.5 * dh + 0.5 * 0.2 * g
    return total, dni * lit, cos_inc


def parse_horizon(items):
    """'140-230:60' -> (azimut min, azimut max, hauteur de l'obstacle en degrés)."""
    out = []
    for it in items:
        try:
            rng, alt = it.split(":")
            a, b = rng.split("-")
            out.append((float(a), float(b), float(alt)))
        except ValueError:
            sys.exit(f"--horizon-chambres : format attendu AZ1-AZ2:HAUTEUR (reçu {it!r})")
    return out


def facade_for(room):
    n = room.lower()
    if "salon" in n or "cuisine" in n or "séjour" in n or "sejour" in n:
        return "ouest"
    if "chambre" in n:
        return "est"
    return None


def analyse_soleil(args, weather, rows, tz):
    facades = {"est": args.facade_chambres, "ouest": args.facade_salon}
    horizon = parse_horizon(args.horizon_chambres or ["90-140:5", "140-230:60"])
    wx = [(t, w) for t, w in weather if w.get("rayonnement") is not None]
    if not wx:
        print("\nSoleil : pas de mesure de rayonnement dans la météo, section ignorée.")
        return None
    last_day = wx[-1][0].astimezone(tz).date()
    first_day = last_day - timedelta(days=args.soleil_jours - 1)
    days = defaultdict(lambda: {"n": 0, "g": 0.0,
                                "kwh": {"est": 0.0, "ouest": 0.0},
                                "dir": {"est": 0.0, "ouest": 0.0},
                                "pot": {"est": 0.0, "ouest": 0.0}})
    hours = {f: defaultdict(list) for f in facades}
    series = {f: [] for f in facades}
    gser = []
    dt_h = 1 / 6.0
    for t, w in wx:
        loc = t.astimezone(tz)
        if loc.date() < first_day:
            continue
        tm = t - timedelta(minutes=5)      # la mesure moyenne les 10 min précédentes
        alt, az = solar_position(tm)
        g = max(0.0, w["rayonnement"])
        D = days[loc.date()]
        D["n"] += 1
        D["g"] += g * dt_h / 1000
        gser.append((t, g))
        for f, fa in facades.items():
            sh = (args.balcon_profondeur, args.balcon_hauteur, args.vitrage_hauteur) \
                if f == "ouest" and args.balcon_profondeur else None
            tot, dni, cosi = facade_irradiance(g, alt, az, fa, tm, sh)
            if f == "est" and any(a1 <= az <= a2 and alt < ah for a1, a2, ah in horizon):
                tot -= dni * cosi      # soleil direct masqué par l'immeuble / le cèdre
                dni = 0.0
            D["kwh"][f] += tot * dt_h / 1000
            potentiel = alt > 1 and cosi > 0.05
            if potentiel and sh:
                potentiel = balcony_lit_fraction(alt, cosi, *sh) > 0.05
            if potentiel:
                D["pot"][f] += dt_h
                if dni > 120:                # critère OMM d'ensoleillement
                    D["dir"][f] += dt_h
            hours[f][loc.hour].append(tot)
            series[f].append((t, tot))
    if not days:
        return None
    # profils horaires moyens (heure locale)
    prof = {f: [(h, sum(v) / len(v)) for h, v in sorted(hours[f].items())]
            for f in facades}
    # tableau journalier
    table = []
    for day in sorted(days):
        D = days[day]
        table.append({
            "jour": day.isoformat(), "partiel": D["n"] < 130, "mesures": D["n"],
            "global_kwh_m2": round(D["g"], 2),
            "est_kwh_m2": round(D["kwh"]["est"], 2),
            "ouest_kwh_m2": round(D["kwh"]["ouest"], 2),
            "est_soleil_direct_h": round(D["dir"]["est"], 1),
            "est_soleil_possible_h": round(D["pot"]["est"], 1),
            "ouest_soleil_direct_h": round(D["dir"]["ouest"], 1),
            "ouest_soleil_possible_h": round(D["pot"]["ouest"], 1)})
    with open(args.soleil_out, "w", newline="", encoding="utf-8") as fh:
        wr = csv.DictWriter(fh, fieldnames=list(table[0]))
        wr.writeheader()
        wr.writerows(table)
    # lien avec le chauffage : on retire l'effet de la température extérieure
    links = []
    byday = {r["jour"]: r for r in table if not r["partiel"]}
    for room in sorted({r["piece"] for r in rows}):
        f = facade_for(room)
        if not f:
            continue
        pts = [(r["temp_ext_moy"], r["heures_chauffe"], byday[r["jour"]][f + "_kwh_m2"])
               for r in rows if r["piece"] == room and r["jour"] in byday
               and r["temp_ext_moy"] is not None]
        reg = regression([a for a, _, _ in pts], [b for _, b, _ in pts])
        if len(pts) < 6 or not reg:
            links.append((room, f, None, len(pts)))
            continue
        res = [b - (reg[1] + reg[0] * a) for a, b, _ in pts]
        links.append((room, f, pearson([c for _, _, c in pts], res), len(pts)))
    # texte
    ok = [r for r in table if not r["partiel"]] or table
    mean = lambda k: sum(r[k] for r in ok) / len(ok)
    txt = (f"Moyenne sur {len(ok)} jour(s) complet(s) : "
           f"façade est {mean('est_kwh_m2'):.2f} kWh/m2 par jour "
           f"({mean('est_soleil_direct_h'):.1f} h de soleil direct sur "
           f"{mean('est_soleil_possible_h'):.1f} h possibles), "
           f"façade ouest {mean('ouest_kwh_m2'):.2f} kWh/m2 par jour "
           f"({mean('ouest_soleil_direct_h'):.1f} h sur "
           f"{mean('ouest_soleil_possible_h'):.1f} h possibles).")
    print("\n" + "=" * 60)
    print(f"Ensoleillement des façades ({len(table)} derniers jours ; "
          f"est {args.facade_chambres:.0f}°, ouest {args.facade_salon:.0f}°)")
    print("  " + txt)
    for room, f, c, n in links:
        if c is None:
            print(f"  {room:20s} (façade {f}) : trop peu de jours ({n}) pour juger")
        else:
            print(f"  {room:20s} (façade {f}) : corrélation heures de chauffe "
                  f"(hors effet du froid) / soleil de la façade = {c:+.2f} ({n} jours)")
    return {"table": table, "prof": prof, "series": series, "g": gser,
            "text": txt, "links": links, "tz": tz, "facades": facades}


def svg_solar_profile(prof, facades, w=420, h=250):
    l, r, t0, b = 44, 12, 40, 214
    hrs = [h_ for f in prof for h_, _ in prof[f]]
    h0, h1 = (min(hrs), max(hrs) + 1) if hrs else (7, 18)
    h0, h1 = max(5, min(h0, 7)), min(21, max(h1, 18))
    vmax = max([v for f in prof for _, v in prof[f]] + [50])
    top = max(50, math.ceil(vmax / 50) * 50)
    X = lambda x: l + (x - h0) / (h1 - h0) * (w - l - r)
    Y = lambda v: b - v / top * (b - t0)
    o = [f'<svg viewBox="0 0 {w} {h}" role="img" aria-label="Profil horaire des façades">',
         f'<text x="{l}" y="16" class="ttl">Éclairement moyen par heure du jour</text>']
    lx = l
    for f in prof:
        cls = FACADE_CLASS[f]
        lab = f"façade {f} ({facades[f]:.0f}°)"
        o.append(f'<line x1="{lx}" x2="{lx + 18}" y1="30" y2="30" class="{cls}"/>'
                 f'<text x="{lx + 23}" y="33" class="ax">{lab}</text>')
        lx += 23 + 6.2 * len(lab) + 14
    for v in range(0, top + 1, max(50, top // 4 // 50 * 50 or 50)):
        o.append(f'<line x1="{l}" x2="{w - r}" y1="{Y(v):.1f}" y2="{Y(v):.1f}" class="grid"/>'
                 f'<text x="{l - 5}" y="{Y(v) + 3:.1f}" class="ax" text-anchor="end">{v}</text>')
    for hh in range(h0, h1 + 1, 2):
        o.append(f'<text x="{X(hh):.1f}" y="{b + 14}" class="ax" text-anchor="middle">{hh} h</text>')
    o.append(f'<text x="{l}" y="{h - 8}" class="ax">W/m2 sur la façade, heure locale (début de l\'heure)</text>')
    for f, pts in prof.items():
        keep = [(hh, v) for hh, v in pts if h0 <= hh <= h1]
        d = " ".join(("M" if i == 0 else "L") + f"{X(hh + 0.5):.1f},{Y(v):.1f}"
                     for i, (hh, v) in enumerate(keep))
        o.append(f'<path d="{d}" class="{FACADE_CLASS[f]}"/>')
    o.append("</svg>")
    return "".join(o)


def svg_solar_days(series, gser, tz, ndays=4, w=860, h=250):
    t1 = gser[-1][0]
    t0 = t1 - timedelta(days=ndays)
    l, r, top, bot = 46, 14, 44, 214
    span = (t1 - t0).total_seconds()
    X = lambda t: l + (t - t0).total_seconds() / span * (w - l - r)
    pts = {f: [(t, v) for t, v in s if t >= t0] for f, s in series.items()}
    g = [(t, v) for t, v in gser if t >= t0]
    vmax = max([v for p_ in pts.values() for _, v in p_] + [v for _, v in g] + [50])
    topv = max(100, math.ceil(vmax / 100) * 100)
    Y = lambda v: bot - v / topv * (bot - top)
    o = [f'<svg viewBox="0 0 {w} {h}" role="img" aria-label="Éclairement des façades">',
         f'<text x="{l}" y="18" class="ttl">Éclairement des façades, derniers jours</text>']
    lx = l
    for cls, lab in (("se", "façade est (chambres)"), ("sw", "façade ouest (salon/cuisine)"),
                     ("gh", "rayonnement global horizontal (Cointrin)")):
        o.append(f'<line x1="{lx}" x2="{lx + 18}" y1="32" y2="32" class="{cls}"/>'
                 f'<text x="{lx + 23}" y="35" class="ax">{lab}</text>')
        lx += 23 + 6.2 * len(lab) + 14
    for v in range(0, topv + 1, 100 if topv <= 600 else 200):
        o.append(f'<line x1="{l}" x2="{w - r}" y1="{Y(v):.1f}" y2="{Y(v):.1f}" class="grid"/>'
                 f'<text x="{l - 5}" y="{Y(v) + 3:.1f}" class="ax" text-anchor="end">{v}</text>')
    loc0 = t0.astimezone(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    for i in range(ndays + 2):
        dd = loc0 + timedelta(days=i)
        tt = dd.astimezone(timezone.utc)
        if t0 <= tt <= t1:
            o.append(f'<line x1="{X(tt):.1f}" x2="{X(tt):.1f}" y1="{top}" y2="{bot}" class="day"/>')
        mid = dd + timedelta(hours=12)
        mt = mid.astimezone(timezone.utc)
        if t0 <= mt <= t1:
            o.append(f'<text x="{X(mt):.1f}" y="{bot + 16}" class="ax" text-anchor="middle">{dd:%d.%m}</text>')
    o.append(f'<text x="{l}" y="{h - 6}" class="ax">W/m2 ; minuit local en pointillés</text>')
    for cls, p_ in (("gh", g), ("se", pts.get("est", [])), ("sw", pts.get("ouest", []))):
        o.append(f'<path d="{_path(p_, X, Y, timedelta(minutes=30))}" class="{cls}"/>')
    o.append("</svg>")
    return "".join(o)



# ---------------------------------------------------------------- archivage
def archive_html(path, archive_dir):
    """Copie le HTML dans archive_dir, nom suffixé par sa date/heure de modification."""
    os.makedirs(archive_dir, exist_ok=True)
    tz, _ = local_tz()
    mtime = datetime.fromtimestamp(os.path.getmtime(path), tz)
    base, ext = os.path.splitext(os.path.basename(path))
    dest = os.path.join(archive_dir, f"{base}_{mtime:%Y-%m-%d_%H-%M-%S}{ext}")
    shutil.copy2(path, dest)
    return dest


# ---------------------------------------------------------------- événements
def parse_event(text, tz):
    """'AAAA-MM-JJ[ HH:MM] | libellé' ou '... = libellé' -> (datetime UTC, libellé)."""
    sep = "|" if "|" in text else "="
    if sep not in text:
        return None
    when, label = (x.strip() for x in text.split(sep, 1))
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(when, fmt)
        except ValueError:
            continue
        return dt.replace(tzinfo=tz).astimezone(timezone.utc), label
    return None


def load_events(args, tz):
    texts = list(args.evenement)
    if os.path.isfile(args.evenements_fichier):
        with open(args.evenements_fichier, encoding="utf-8-sig") as f:
            texts += [ln.strip() for ln in f
                      if ln.strip() and not ln.strip().startswith("#")]
    events = []
    for t in texts:
        ev = parse_event(t, tz)
        if ev:
            events.append(ev)
        else:
            print(f"Événement ignoré (format attendu « AAAA-MM-JJ HH:MM | libellé ») : {t}")
    return sorted(events)


# ---------------------------------------------------------------- courbes
def room_quality(rows):
    """Écart température - consigne : moyenne, part dans ±0,5 °C, trop froid, trop chaud."""
    d = [t - s_ for _, t, s_, _ in rows if s_ is not None]
    if not d:
        return None
    n = len(d)
    return {"n": n, "mean": sum(d) / n,
            "ok": 100 * sum(1 for x in d if abs(x) <= 0.5) / n,
            "cold": 100 * sum(1 for x in d if x < -0.5) / n,
            "hot": 100 * sum(1 for x in d if x > 0.5) / n}


def _path(points, X, Y, gap, step=False):
    """Tracé SVG ; une coupure de plus de 'gap' interrompt la ligne."""
    d, prev = [], None
    for t, v in points:
        if v is None:
            prev = None
            continue
        if prev is None or t - prev[0] > gap:
            d.append(f"M{X(t):.1f},{Y(v):.1f}")
        else:
            if step:
                d.append(f"L{X(t):.1f},{Y(prev[1]):.1f}")
            d.append(f"L{X(t):.1f},{Y(v):.1f}")
        prev = (t, v)
    return " ".join(d)


def svg_timeseries(title, rows, ext_pts, t0, t1, tz, extra=None, events=None,
                   w=860, h=345, sky=None):
    if sky:
        h += 24
    gap = timedelta(minutes=30)
    l, r = 46, 14
    top0, top1 = 58, 218
    bot0, bot1 = 252, 316
    pw = w - l - r
    span = (t1 - t0).total_seconds() or 1
    X = lambda t: l + (t - t0).total_seconds() / span * pw
    temps = [x for _, x, _, _ in rows] + [s_ for _, _, s_, _ in rows if s_ is not None]
    lo, hi = math.floor(min(temps) - 0.5), math.ceil(max(temps) + 0.5)
    step = 1 if hi - lo <= 8 else 2
    hi = lo + math.ceil((hi - lo) / step) * step
    Y = lambda v: top1 - (v - lo) / (hi - lo) * (top1 - top0)
    ext = [x for _, x in ext_pts]
    elo, ehi = (math.floor(min(ext)), math.ceil(max(ext))) if ext else (0, 2)
    if ehi - elo < 2:
        ehi = elo + 2
    YE = lambda v: bot1 - (v - elo) / (ehi - elo) * (bot1 - bot0)

    o = [f'<svg viewBox="0 0 {w} {h}" role="img" aria-label="{escape(title)}">',
         f'<text x="{l}" y="18" class="ttl">{escape(title)}</text>']
    # légende
    lx = l
    for cls, label in (("sp", "consigne du mode"), ("cur", "température mesurée"),
                       ("extl", "extérieur (Cointrin)")):
        o.append(f'<line x1="{lx}" x2="{lx + 18}" y1="32" y2="32" class="{cls}"/>'
                 f'<text x="{lx + 23}" y="35" class="ax">{label}</text>')
        lx += 23 + 6.2 * len(label) + 16
    o.append(f'<rect x="{lx}" y="27" width="14" height="9" class="heat"/>'
             f'<text x="{lx + 19}" y="35" class="ax">chauffage actif</text>')
    modes_present = []
    if extra:
        for e in extra:
            if e["mode"] and e["mode"] not in modes_present:
                modes_present.append(e["mode"])
        lx2 = l
        o.append(f'<text x="{lx2}" y="51" class="ax">mode :</text>')
        lx2 += 40
        for m in modes_present:
            lab = MODE_LABEL.get(m, m)
            o.append(f'<rect x="{lx2}" y="43" width="14" height="8" '
                     f'class="{MODE_CLASS.get(m, "m-other")}"/>'
                     f'<text x="{lx2 + 19}" y="51" class="ax">{escape(lab)}</text>')
            lx2 += 19 + 6.2 * len(lab) + 14
    # grilles horizontales (pièce) et jours
    v = lo
    while v <= hi + 1e-9:
        o.append(f'<line x1="{l}" x2="{l + pw}" y1="{Y(v):.1f}" y2="{Y(v):.1f}" class="grid"/>'
                 f'<text x="{l - 6}" y="{Y(v) + 4:.1f}" text-anchor="end" class="ax">{v:g}</text>')
        v += step
    for v in sorted({elo, (elo + ehi) / 2, ehi}):
        o.append(f'<line x1="{l}" x2="{l + pw}" y1="{YE(v):.1f}" y2="{YE(v):.1f}" class="grid"/>'
                 f'<text x="{l - 6}" y="{YE(v) + 4:.1f}" text-anchor="end" class="ax">{v:g}</text>')
    d = t0.astimezone(tz).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    while d <= t1:
        x = X(d)
        o.append(f'<line x1="{x:.1f}" x2="{x:.1f}" y1="{top0}" y2="{bot1}" class="day"/>'
                 f'<text x="{x:.1f}" y="{bot1 + 14}" text-anchor="middle" class="ax">'
                 f'{d:%d/%m}</text>')
        d = d + timedelta(days=1)
    o.append(f'<text x="12" y="{(top0 + top1) / 2:.0f}" text-anchor="middle" class="ax" '
             f'transform="rotate(-90 12 {(top0 + top1) / 2:.0f})">pièce (°C)</text>')
    o.append(f'<text x="12" y="{(bot0 + bot1) / 2:.0f}" text-anchor="middle" class="ax" '
             f'transform="rotate(-90 12 {(bot0 + bot1) / 2:.0f})">ext. (°C)</text>')
    # bandes de chauffe
    bands = []
    for i, (t, _, _, on) in enumerate(rows):
        if not on:
            continue
        nxt = rows[i + 1][0] if i + 1 < len(rows) else None
        end = nxt if nxt is not None and nxt - t <= gap else t + timedelta(minutes=10)
        if bands and t <= bands[-1][1] + timedelta(minutes=1):
            bands[-1][1] = max(bands[-1][1], end)
        else:
            bands.append([t, end])
    for a, b in bands:
        o.append(f'<rect x="{X(a):.1f}" y="{top0}" width="{max(1.0, X(b) - X(a)):.1f}" '
                 f'height="{top1 - top0}" class="heat"/>')
    # bande du mode (présent / absent / pause / vacances / manuel)
    if extra and modes_present:
        runs = []
        for i, (row, e) in enumerate(zip(rows, extra)):
            t = row[0]
            nxt = rows[i + 1][0] if i + 1 < len(rows) else None
            end = nxt if nxt is not None and nxt - t <= gap else t + timedelta(minutes=10)
            if runs and runs[-1][2] == e["mode"] and t <= runs[-1][1] + timedelta(minutes=1):
                runs[-1][1] = max(runs[-1][1], end)
            else:
                runs.append([t, end, e["mode"]])
        for a, b, m in runs:
            o.append(f'<rect x="{X(a):.1f}" y="{top1 + 6}" width="{max(1.0, X(b) - X(a)):.1f}" '
                     f'height="8" class="{MODE_CLASS.get(m, "m-other")}"/>')
    # courbes
    o.append(f'<path d="{_path([(t, s_) for t, _, s_, _ in rows], X, Y, gap, step=True)}" class="sp"/>')
    o.append(f'<path d="{_path([(t, x) for t, x, _, _ in rows], X, Y, gap)}" class="cur"/>')
    if ext_pts:
        o.append(f'<path d="{_path(ext_pts, X, YE, gap)}" class="extl"/>')
    for k, (et, elabel) in enumerate(e for e in (events or []) if t0 <= e[0] <= t1):
        x = X(et)
        left = x > l + pw * 0.65
        o.append(f'<line x1="{x:.1f}" x2="{x:.1f}" y1="{top0}" y2="{bot1}" class="evt"/>'
                 f'<text x="{x + (-4 if left else 4):.1f}" y="{top0 + 11 + 12 * (k % 3)}" '
                 f'text-anchor="{"end" if left else "start"}" class="evl">'
                 f'{escape(elabel)} ({et.astimezone(tz):%d/%m %H:%M})</text>')
    if sky:
        cy = bot1 + 34
        o.append(f'<text x="{l - 6}" y="{cy + 3}" text-anchor="end" class="ax">ciel</text>')
        for t, kind, kc in sky:
            if t0 <= t <= t1:
                tip = SKY_LABEL[kind] + (f" (indice {kc:.2f})" if kc is not None else "")
                o.append(f'<g><title>{escape(tip)}</title>{sky_icon(kind, round(X(t), 1), cy)}</g>')
    o.append("</svg>")
    return "".join(o)


# ---------------------------------------------------------------- ciel
SKY_LABEL = {"clair": "dégagé", "eclaircies": "éclaircies", "nuageux": "nuageux",
             "couvert": "couvert", "nuit": "nuit"}


def clear_sky_ghi(alt):
    """Rayonnement global par ciel clair (modèle de Haurwitz), W/m2."""
    cz = math.sin(math.radians(alt))
    return 1098.0 * cz * math.exp(-0.057 / cz) if cz > 0.05 else 0.0


def sky_slots(weather, t0, t1, tz, hours=3):
    """Tranches de 'hours' h : (milieu, type, indice de ciel clair). L'état du ciel est
    déduit du rayonnement mesuré rapporté au rayonnement par ciel clair : ce n'est pas
    une observation de nébulosité. Nuit = soleil sous l'horizon ; crépuscule = rien."""
    slots = defaultdict(lambda: {"g": 0.0, "cs": 0.0, "n": 0, "alts": []})
    for t, w in weather:
        if not (t0 <= t <= t1) or w.get("rayonnement") is None:
            continue
        loc = t.astimezone(tz)
        key = (loc.date(), loc.hour // hours)
        a, _ = solar_position(t - timedelta(minutes=5))
        S = slots[key]
        S["alts"].append(a)
        if a > 6:
            S["g"] += max(0.0, w["rayonnement"])
            S["cs"] += clear_sky_ghi(a)
            S["n"] += 1
    out = []
    for (day, k), S in sorted(slots.items()):
        mid = datetime(day.year, day.month, day.day, tzinfo=tz) \
            + timedelta(hours=k * hours + hours / 2)
        if S["n"] >= 2 and S["cs"] > 0:
            kc = S["g"] / S["cs"]
            kind = ("clair" if kc >= 0.70 else "eclaircies" if kc >= 0.45
                    else "nuageux" if kc >= 0.20 else "couvert")
            out.append((mid.astimezone(timezone.utc), kind, kc))
        elif hours < 24 and S["alts"] and sum(S["alts"]) / len(S["alts"]) < -6:
            out.append((mid.astimezone(timezone.utc), "nuit", None))
    return out


def sky_icon(kind, cx, cy):
    cloud = lambda dx, dy, cls: (
        f'<g class="{cls}"><circle cx="{cx + dx - 2.6:.1f}" cy="{cy + dy + 1:.1f}" r="2.4"/>'
        f'<circle cx="{cx + dx + 0.3:.1f}" cy="{cy + dy - 0.9:.1f}" r="3.1"/>'
        f'<circle cx="{cx + dx + 3:.1f}" cy="{cy + dy + 1:.1f}" r="2.3"/>'
        f'<rect x="{cx + dx - 5:.1f}" y="{cy + dy + 1:.1f}" width="10" height="2.4" rx="1.2"/></g>')
    if kind == "clair":
        rays = "".join(
            f'<line x1="{cx + 4.4 * math.cos(a):.1f}" y1="{cy + 4.4 * math.sin(a):.1f}" '
            f'x2="{cx + 6 * math.cos(a):.1f}" y2="{cy + 6 * math.sin(a):.1f}"/>'
            for a in [i * math.pi / 4 for i in range(8)])
        return (f'<circle cx="{cx}" cy="{cy}" r="3.1" class="isun"/>'
                f'<g class="irays">{rays}</g>')
    if kind == "eclaircies":
        return (f'<circle cx="{cx - 2.2:.1f}" cy="{cy - 2.2:.1f}" r="3" class="isun"/>'
                + cloud(1.2, 1.8, "icld"))
    if kind == "nuageux":
        return cloud(0, 0.5, "icld")
    if kind == "couvert":
        return cloud(0, 0.5, "icld2")
    if kind == "nuit":
        return (f'<circle cx="{cx}" cy="{cy}" r="3.2" class="imoon"/>'
                f'<circle cx="{cx + 1.7:.1f}" cy="{cy - 1.1:.1f}" r="2.7" class="imask"/>')
    return ""



# ---------------------------------------------------------------- énergie
MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6, "jul": 7,
          "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
          "janv": 1, "févr": 2, "fevr": 2, "avr": 4, "mai": 5, "juin": 6,
          "juil": 7, "août": 8, "aout": 8, "sept": 9, "déc": 12}
TZ_OFFSETS = {"CEST": 2, "CET": 1, "UTC": 0, "GMT": 0}
TS_RE = re.compile(r"^\s*(\d{1,2})-([^\W\d_]{3,5})\.?-(\d{2,4})\s+(\d{1,2}):(\d{2})"
                   r"(?::(\d{2}))?\s*(AM|PM)?\s*([A-Z]{2,4})?\s*$", re.I)


def parse_energy_ts(s):
    """'21-Oct-26 12:00:00 AM CEST' -> datetime UTC (None si illisible)."""
    m = TS_RE.match(s)
    if not m:
        return None
    d, mon, y, hh, mm, ss, ap, abbr = m.groups()
    mon = MONTHS.get(mon.lower())
    if not mon:
        return None
    y = int(y)
    y += 2000 if y < 100 else 0
    hh = int(hh)
    if ap:
        hh = hh % 12 + (12 if ap.upper() == "PM" else 0)
    try:
        naive = datetime(y, mon, int(d), hh, int(mm), int(ss or 0))
    except ValueError:
        return None
    if abbr and abbr.upper() in TZ_OFFSETS:
        return (naive - timedelta(hours=TZ_OFFSETS[abbr.upper()])).replace(
            tzinfo=timezone.utc)
    return naive.replace(tzinfo=local_tz()[0]).astimezone(timezone.utc)


def read_ods(path):
    """Lit un .ods sans dépendance : liste de lignes {numéro de colonne: valeur}."""
    nt = "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}"
    no = "{urn:oasis:names:tc:opendocument:xmlns:office:1.0}"
    with zipfile.ZipFile(path) as z:
        root = ET.fromstring(z.read("content.xml"))
    rows = []
    for row in root.iter(nt + "table-row"):
        cells, col = {}, 0
        for c in row:
            if c.tag not in (nt + "table-cell", nt + "covered-table-cell"):
                continue
            rep_ = int(c.get(nt + "number-columns-repeated", "1"))
            vt = c.get(no + "value-type")
            val = None
            if vt in ("float", "percentage", "currency"):
                val = float(c.get(no + "value"))
            elif vt == "string":
                val = c.get(no + "string-value") or "".join(c.itertext())
            if val is not None and rep_ < 50:
                for k in range(rep_):
                    cells[col + k] = val
            col += rep_
        if cells:
            rows.append(cells)
    return rows


def load_energy(path, label):
    """Index du compteur repéré par son étiquette -> liste triée (datetime UTC, index)."""
    files = (sorted(glob.glob(os.path.join(path, "*.ods")))
             if os.path.isdir(path) else [path])
    series = {}
    for fpath in files:
        rows = read_ods(fpath)
        c0 = None
        for cells in rows:
            for col, v in cells.items():
                if isinstance(v, str) and v.strip().upper() == label.upper():
                    c0 = col
                    break
            if c0 is not None:
                break
        if c0 is None:
            print(f"Énergie : étiquette « {label} » absente de "
                  f"{os.path.basename(fpath)}, première colonne utilisée.")
            c0 = 0
        n = 0
        for cells in rows:
            ts = cells.get(c0)
            if not isinstance(ts, str):
                continue
            t = parse_energy_ts(ts)
            if t is None:
                continue
            vals = [cells[c] for c in range(c0 + 1, c0 + 5)
                    if isinstance(cells.get(c), float)]
            if vals:
                series[t] = vals[0]
                n += 1
        print(f"Énergie : {os.path.basename(fpath)} -> {n} relevés d'index")
    return sorted(series.items())


def daily_energy(series, tz):
    """Consommation par jour local = différence d'index entre deux relevés consécutifs
    (espacés d'environ 24 h), attribuée au jour local du milieu de l'intervalle."""
    out, skipped = {}, 0
    for (t0, v0), (t1, v1) in zip(series, series[1:]):
        hrs = (t1 - t0).total_seconds() / 3600
        if not 20 <= hrs <= 28 or v1 < v0:
            skipped += 1
            continue
        mid = (t0 + (t1 - t0) / 2).astimezone(tz).date()
        out[mid] = out.get(mid, 0) + (v1 - v0)
    return out, skipped


def weather_daily(weather, tz):
    """Moyennes par jour local ; les jours trop incomplets sont écartés."""
    groups = defaultdict(list)
    for t, w in weather:
        groups[t.astimezone(tz).date()].append(w)
    counts = {d: sum(1 for w in it if w.get("temp_ext") is not None)
              for d, it in groups.items()}
    if not counts:
        return {}
    need = 0.8 * sorted(counts.values())[len(counts) // 2]
    out = {}
    for d, items in groups.items():
        if counts[d] < need or counts[d] == 0:
            continue

        def avg(k):
            vals = [w[k] for w in items if w.get(k) is not None]
            return sum(vals) / len(vals) if vals else None
        out[d] = {"temp_ext": avg("temp_ext"), "rayonnement": avg("rayonnement"),
                  "vent_kmh": avg("vent_kmh")}
    return out


def analyse_energie(args, weather, rows):
    """Compare la consommation par jour à la météo. Retourne le dict du graphique."""
    tz, tzname = local_tz()
    series = load_energy(args.energie, args.compteur)
    print("\n" + "=" * 60)
    if len(series) < 2:
        print("Énergie : pas assez de relevés d'index pour calculer une consommation.")
        return None
    kwh, skipped = daily_energy(series, tz)
    wday = weather_daily(weather, tz)

    # heures de chauffe totales (toutes pièces) quand toutes les pièces sont présentes
    rooms = {r["piece"] for r in rows}
    per_day = defaultdict(list)
    for r in rows:
        per_day[r["jour"]].append(r["heures_chauffe"])
    heat = {datetime.fromisoformat(d).date(): round(sum(h), 2)
            for d, h in per_day.items() if len(h) == len(rooms)}

    erows = []
    for d in sorted(kwh):
        w = wday.get(d)
        if not w or w["temp_ext"] is None:
            continue
        wp = wday.get(d - timedelta(days=1))
        t, tp = w["temp_ext"], (wp["temp_ext"] if wp else None)
        erows.append({
            "jour": d.isoformat(), "consommation": round(kwh[d], 2),
            "temp_ext_moy": round(t, 2),
            "temp_ext_veille": round(tp, 2) if tp is not None else None,
            "temp_ext_jour_veille": round((t + tp) / 2, 2) if tp is not None else None,
            "rayonnement_moy": round(w["rayonnement"], 1) if w["rayonnement"] is not None else None,
            "vent_kmh_moy": round(w["vent_kmh"], 1) if w["vent_kmh"] is not None else None,
            "heures_chauffe_total": heat.get(d),
        })
    print(f"Énergie : {len(kwh)} jours de consommation "
          f"({skipped} intervalle(s) ignoré(s)), {len(erows)} avec météo complète.")
    if not erows:
        print("  Aucun jour commun avec la météo disponible.")
        return None
    with open(args.energie_out, "w", newline="", encoding="utf-8") as f:
        wr = csv.DictWriter(f, fieldnames=list(erows[0]))
        wr.writeheader()
        wr.writerows(erows)

    vals = [r["consommation"] for r in erows]
    print(f"  Consommation : de {min(vals):.0f} à {max(vals):.0f} {args.unite}/jour, "
          f"moyenne {sum(vals) / len(vals):.1f} {args.unite}/jour")

    usable = [r for r in erows if r["temp_ext_veille"] is not None]
    variants = [("temp_ext_moy", "température du jour"),
                ("temp_ext_veille", "température de la veille"),
                ("temp_ext_jour_veille", "moyenne jour + veille")]
    best = None
    for key, label in variants:
        pts = [(r[key], r["consommation"]) for r in usable]
        reg = regression([x for x, _ in pts], [y for _, y in pts])
        if reg and reg[2] is not None:
            print(f"  {label:26s}: corrélation {reg[2]:+.2f}, "
                  f"pente {reg[0]:+.2f} {args.unite} par °C")
            if best is None or abs(reg[2]) > abs(best[2][2]):
                best = (key, label, reg, pts)
    if best is None:
        print("  Trop peu de jours ou température trop stable pour une relation.")
        return None
    key, label, reg, pts = best
    slope, icpt, r = reg
    text = (f"{len(pts)} jours · meilleure relation : {label} · pente {slope:+.2f} "
            f"{args.unite}/°C · R² {r * r:.2f}")
    if slope < 0:
        text += f" · chauffe nulle vers {-icpt / slope:.1f} °C"
        print(f"  Température d'équilibre (consommation nulle) : {-icpt / slope:.1f} °C")
    rad = [(r_["rayonnement_moy"], r_["consommation"] - (slope * r_[key] + icpt))
           for r_ in usable if r_["rayonnement_moy"] is not None]
    pr = pearson([a for a, _ in rad], [b for _, b in rad]) if rad else None
    if pr is not None:
        print(f"  Rayonnement solaire : corrélation {pr:+.2f} avec l'écart restant "
              "(négatif = le soleil réduit la consommation)")
    top = max(vals)
    ymax = max(8, int(math.ceil(top / 8.0)) * 8)
    xl = {"temp_ext_moy": "température extérieure moyenne du jour (°C)",
          "temp_ext_veille": "température extérieure moyenne de la veille (°C)",
          "temp_ext_jour_veille": "température moyenne jour + veille (°C)"}[key]
    return {"title": f"Compteur {args.compteur} : consommation par jour", "pts": pts,
            "reg": reg, "ymax": ymax, "unite": args.unite, "text": text,
            "ylabel": f"{args.unite} / jour", "xlabel": xl}


def main():
    p = argparse.ArgumentParser(description="Corrélation chauffage / météo (GVE)")
    p.add_argument("--db", default="danfoss_history.db")
    p.add_argument("--out", default="chauffage_meteo.csv")
    p.add_argument("--weather-file", help="CSV MeteoSuisse local (évite le téléchargement)")
    p.add_argument("--daily-out", default="chauffage_jour.csv")
    p.add_argument("--html", default="chauffage_meteo.html")
    p.add_argument("--min-readings", type=int, default=100)
    here = os.path.dirname(os.path.abspath(__file__))
    p.add_argument("--energie", default=os.path.join(here, "energie"),
                   help="dossier (ou fichier) .ods du compteur d'énergie")
    p.add_argument("--compteur", default="JMP",
                   help="étiquette du compteur à lire dans le fichier (défaut JMP)")
    p.add_argument("--unite", default="kWh", help="unité de l'index du compteur")
    p.add_argument("--energie-out", default="energie_jour.csv")
    p.add_argument("--archive", default=os.path.join(here, "archive"),
                   help="dossier d'archivage des pages HTML (défaut : 'archive' à côté du script)")
    p.add_argument("--evenement", action="append", default=[],
                   help='repère sur les courbes : "AAAA-MM-JJ HH:MM=libellé" (répétable)')
    p.add_argument("--evenements-fichier", default=os.path.join(here, "evenements.txt"),
                   help="fichier de repères (une ligne : AAAA-MM-JJ HH:MM | libellé)")
    p.add_argument("--courbe-jours", type=int, default=7,
                   help="jours affichés dans les courbes consigne/température")
    p.add_argument("--facade-chambres", type=float, default=132.0,
                   help="orientation des chambres, degrés depuis le nord (défaut 132, sud-est)")
    p.add_argument("--facade-salon", type=float, default=300.0,
                   help="orientation salon/cuisine, degrés depuis le nord (défaut 300, nord-ouest)")
    p.add_argument("--balcon-profondeur", type=float, default=2.11,
                   help="profondeur (m) du balcon qui surplombe la façade du salon (0 = ignorer)")
    p.add_argument("--balcon-hauteur", type=float, default=3.0,
                   help="hauteur (m) du sol au dessous du balcon supérieur")
    p.add_argument("--vitrage-hauteur", type=float, default=2.2,
                   help="hauteur (m) de la partie vitrée du salon (hypothèse)")
    p.add_argument("--horizon-chambres", action="append", default=None,
                   help="obstacles côté chambres (moyenne des 3 chambres) : AZ1-AZ2:HAUTEUR "
                        "en degrés, répétable. Défaut : 90-140:5 (immeuble d'en face, toit à "
                        "environ 5°) et 140-230:60 (cèdre, masque tout au-delà de l'azimut 140°)")
    p.add_argument("--soleil-jours", type=int, default=14,
                   help="jours analysés pour l'ensoleillement des façades (défaut 14)")
    p.add_argument("--soleil-out", default="soleil_jour.csv")
    p.add_argument("--outdir", default=os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "exports"),
        help="dossier des fichiers générés (défaut : dossier 'exports' à côté du script)")
    args = p.parse_args()

    # Les fichiers générés vont dans le dossier d'export (chemin absolu respecté)
    os.makedirs(args.outdir, exist_ok=True)
    args.out = os.path.join(args.outdir, args.out)
    args.daily_out = os.path.join(args.outdir, args.daily_out)
    args.html = os.path.join(args.outdir, args.html)
    args.energie_out = os.path.join(args.outdir, args.energie_out)
    args.soleil_out = os.path.join(args.outdir, args.soleil_out)

    heating = load_heating(args.db)
    if not heating:
        sys.exit("Aucun relevé de chauffage exploitable dans la base.")

    if args.weather_file:
        with open(args.weather_file, encoding="cp1252", errors="replace") as f:
            weather = parse_weather_csv(f.read())
    else:
        weather = download_weather()
    times = [t for t, _ in weather]
    print(f"Météo : {len(weather)} mesures, de {times[0]:%Y-%m-%d %H:%M} "
          f"à {times[-1]:%Y-%m-%d %H:%M} UTC")

    joined = []   # (name, ts, temp, consigne, chauffe, météo dict)
    for dev, info in heating.items():
        for ts, temp, setp, on in info["rows"]:
            w = nearest(times, weather, ts)
            if w and w.get("temp_ext") is not None:
                joined.append((info["name"], ts, temp, setp, on, w))

    if not joined:
        print("Aucun recoupement entre vos relevés de chauffage et la météo "
              "disponible (période différente ?).")

    with open(args.out, "w", newline="", encoding="utf-8") as f:
        w_ = csv.writer(f)
        w_.writerow(["ts_utc", "piece", "temp_piece", "consigne", "chauffe",
                     "temp_ext", "rayonnement", "vent_kmh"])
        for name, ts, temp, setp, on, w in sorted(joined, key=lambda r: (r[1], r[0])):
            w_.writerow([ts.isoformat(timespec="seconds"), name, temp, setp, on,
                         w.get("temp_ext"), w.get("rayonnement"), w.get("vent_kmh")])
    print(f"\n{len(joined)} lignes écrites dans {args.out}")

    # ---- résumé par pièce
    by_room = defaultdict(list)
    for name, ts, temp, setp, on, w in joined:
        by_room[name].append((on, w["temp_ext"]))
    for name in sorted(by_room):
        pts = by_room[name]
        corr = pearson([t for _, t in pts], [float(o) for o, _ in pts])
        print(f"\n== {name} ==  ({len(pts)} relevés, "
              f"chauffe {100 * sum(o for o, _ in pts) / len(pts):.0f} % du temps)")
        for lo, hi, label in BINS:
            sel = [o for o, t in pts if lo <= t < hi]
            if sel:
                print(f"  ext {label:10s} : chauffe {100 * sum(sel) / len(sel):3.0f} % "
                      f"({len(sel)} relevés)")
        print("  corrélation temp. ext. / chauffe : "
              + (f"{corr:+.2f}" if corr is not None else "n/d"))
    # ---- analyse par jour
    rows, excluded, tzname = daily_summary(joined, args.min_readings)
    print("\n" + "=" * 60)
    print(f"Analyse par jour ({len(rows)} jours-pièces retenus, "
          f"{excluded} écartés car incomplets ; jours en {tzname})")
    if rows:
        with open(args.daily_out, "w", newline="", encoding="utf-8") as f:
            wr = csv.DictWriter(f, fieldnames=list(rows[0]))
            wr.writeheader()
            wr.writerows(rows)
    else:
        print("  Pas encore de jour complet : réessayez dans quelques jours, ou "
              "baissez --min-readings.")

    # ---- énergie (si des fichiers du compteur sont présents)
    energy = None
    if os.path.exists(args.energie):
        energy = analyse_energie(args, weather, rows)

    # ---- courbes consigne / température mesurée / extérieur
    curves = []
    tz_c, _ = local_tz()
    solar = analyse_soleil(args, weather, rows, tz_c)
    events = load_events(args, tz_c)
    for et, elabel in events:
        print(f"Repère : {et.astimezone(tz_c):%Y-%m-%d %H:%M} — {elabel}")
    last = max(r[0] for info in heating.values() for r in info["rows"])
    c0 = last - timedelta(days=args.courbe_jours)
    ext_pts = [(t, w["temp_ext"]) for t, w in weather
               if c0 <= t <= last + timedelta(hours=1) and w.get("temp_ext") is not None]
    # une icône par 3 h (<= 8 jours), 6 h (<= 16 jours) ou par jour (au-delà)
    sky_h = 3 if args.courbe_jours <= 8 else 6 if args.courbe_jours <= 16 else 24
    sky = sky_slots(weather, c0, last + timedelta(hours=1), tz_c, sky_h)
    print("\n" + "=" * 60)
    print(f"Respect de la consigne (derniers {args.courbe_jours} jours)")
    for dev, info in sorted(heating.items(), key=lambda kv: kv[1]["name"]):
        idx = [i for i, r in enumerate(info["rows"]) if r[0] >= c0]
        exs = [info["extra"][i] for i in idx]
        # consigne = celle attachée au mode relevé à la capture (programme horaire ignoré)
        rws = [(info["rows"][i][0], info["rows"][i][1], e["mset"], info["rows"][i][3])
               for i, e in zip(idx, exs)]
        q = room_quality(rws) if len(rws) >= 12 else None
        if not q:
            print(f"  {info['name']:20s} pas de consigne de mode exploitable "
                  f"({len(rws)} relevés)")
            continue
        cnt = defaultdict(int)
        for e in exs:
            cnt[e["mode"] or "inconnu"] += 1
        modes_txt = ", ".join(f"{MODE_LABEL.get(m, m)} {100 * n / len(exs):.0f} %"
                              for m, n in sorted(cnt.items(), key=lambda kv: -kv[1]))
        txt = (f"{q['n']} relevés · écart moyen {q['mean']:+.1f} °C · "
               f"{q['ok']:.0f} % du temps à ±0,5 °C de la consigne du mode · "
               f"{q['cold']:.0f} % trop froid · {q['hot']:.0f} % trop chaud · "
               f"mode : {modes_txt}")
        print(f"  {info['name']:20s} {txt}")
        curves.append({"svg": svg_timeseries(info["name"], rws, ext_pts, c0, last,
                                             tz_c, extra=exs, events=events, sky=sky), "text": txt})

    if rows or energy or curves or solar:
        print("\n" + "-" * 60)
        for room, txt in write_html(args.html, rows, tzname, args.min_readings,
                                    energy, curves, solar):
            print(f"  {room:20s} {txt}")
        print(f"\nÉcrit : {args.html} (ouvrir dans un navigateur)")
        print(f"Archivé : {archive_html(args.html, args.archive)}")
    print("\nUne corrélation négative signifie : plus il fait froid dehors, "
          "plus la pièce chauffe.\nAttention : avec peu de jours de données, "
          "ces chiffres sont indicatifs.")


if __name__ == "__main__":
    main()
