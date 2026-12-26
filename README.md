# Danfoss-utilities
# Chauffage : historique Danfoss, météo, énergie et ensoleillement

Deux scripts Python (sans dépendance lourde) pour comprendre le chauffage d'un appartement
équipé de thermostats **Danfoss Icon2** (passerelle **Danfoss Ally**), avec chauffage au sol alimenté par
un chauffage à distance :

1. `danfoss_heating.py` **collecte** régulièrement l'état des thermostats et constitue un historique
   (l'API cloud ne fournit pas d'historique).
2. `meteo_correlation.py` **analyse** cet historique avec la météo (MétéoSuisse, station
   Genève-Cointrin), le compteur d'énergie et l'ensoleillement des façades, puis produit des
   CSV et un rapport HTML.

```
 Danfoss Ally (cloud)             MétéoSuisse (données ouvertes)        Fichiers .ods du compteur
        │                                    │                                   │
        ▼  toutes les 10 min                 ▼  à chaque rapport                 ▼  dépôt mensuel
 danfoss_heating.py ──► danfoss_history.db ──► meteo_correlation.py ◄── energie/   evenements.txt
                                               │
                                               ▼
              exports/ (CSV + page HTML)      archive/ (copie datée de chaque page HTML)
```

## Installation (exemple Synology / Linux)

```bash
cd /var/services/homes/admin/scripts/danfoss      # adaptez le chemin
python3 -m venv venv
./venv/bin/pip install requests                   # seule dépendance externe
```

Python 3.8 ou plus récent convient. Si le module `zoneinfo` (base des fuseaux horaires) manque, comme
sur certains NAS, le script `meteo_correlation.py` utilise ses propres règles de l'heure d'été suisse.

Arborescence attendue (créée automatiquement quand c'est possible) :

```
danfoss/
├── danfoss_heating.py
├── meteo_correlation.py
├── danfoss_history.db        base SQLite, alimentée par la collecte
├── evenements.txt            repères affichés sur les courbes (facultatif)
├── energie/                  fichiers .ods du compteur d'énergie (facultatif)
├── exports/                  CSV et page HTML générés
└── archive/                  copie datée de chaque page HTML
```

## 1. `danfoss_heating.py` : la collecte

### Principe

À chaque exécution, le script s'authentifie auprès de l'API Danfoss (OAuth2, flux *client credentials*),
liste les appareils, lit l'état de chaque thermostat et **ajoute** tous les codes d'état à la table
`readings` de la base SQLite. Lancé toutes les 10 minutes, il construit l'historique.

- La passerelle (appareil dont le nom contient « Gateway ») est ignorée : elle ne renvoie pas de mesures.
- En cas de panne passagère de l'API (HTTP 429/5xx, réseau), il réessaie 5 fois (pauses de 3, 6, 12, 24 s),
  puis abandonne **ce cycle** avec un message d'une ligne, sans toucher à la base.
- Les températures arrivent en dixièmes de degré et sont converties en °C. L'humidité
  (`humidity_value`) n'est pas convertie : 440 signifie 44,0 %.

### Identifiants

Créez une application sur <https://developer.danfoss.com> pour obtenir une clé et un secret, puis
fournissez-les au choix :

- par variables d'environnement `DANFOSS_API_KEY` et `DANFOSS_API_SECRET` ;
- ou dans un fichier `~/.danfoss_env` (deux lignes `DANFOSS_API_KEY=...` et
  `DANFOSS_API_SECRET=...`, puis `chmod 600 ~/.danfoss_env`).

Ne publiez jamais ces valeurs, et régénérez-les si elles ont été exposées.

### Paramètres

| Paramètre | Rôle | Défaut |
|---|---|---|
| `--db FICHIER` | fichier SQLite à alimenter ou à exporter | `danfoss_history.db` |
| `-v`, `--verbose` | affiche le résumé de chaque thermostat pendant la collecte | désactivé |
| `--export FICHIER` | exporte l'historique en CSV puis quitte ; un nom en `.gz` produit un CSV compressé | |
| `--depuis AAAA-MM-JJ` | avec `--export` : seulement les relevés depuis cette date | tout |
| `--utile` | avec `--export` : seulement les mesures utiles à l'analyse (température, consigne, chauffe, modes, humidité), avec un nom en `.gz`, de l’ordre de 50 fois plus léger | tout |

### Exemples

```bash
./venv/bin/python danfoss_heating.py -v --db danfoss_history.db      # collecte avec affichage
./venv/bin/python danfoss_heating.py --db danfoss_history.db --export exports/historique.csv
./venv/bin/python danfoss_heating.py --db danfoss_history.db --export exports/utile.csv.gz --utile
```

### Structure de la base (`danfoss_history.db`)

Une seule table, au format « une ligne par mesure » : chaque cycle de collecte ajoute une ligne par
appareil et par code d'état (environ 25 codes par thermostat). Les 4 thermostats et le contrôleur
produisent donc environ 100 lignes par cycle, soit une base de l'ordre de 2 Mo par jour.

```sql
CREATE TABLE readings (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_utc     TEXT NOT NULL,      -- date et heure du cycle, UTC, ISO 8601 (2026-12-26T08:40:01+00:00)
    device_id  TEXT NOT NULL,      -- identifiant Danfoss de l'appareil
    name       TEXT,               -- nom donné dans l'application (Salon/Cuisine, Chambre Noor, …)
    code       TEXT NOT NULL,      -- nom de la donnée (voir ci-dessous)
    value_num  REAL,               -- valeur numérique ; les booléens valent 1.0 ou 0.0
    value_text TEXT                -- valeur sous forme de texte (« active », « at_home », « 21.0 », …)
);
CREATE INDEX idx_dev_code_ts ON readings(device_id, code, ts_utc);
```

- Toutes les lignes d'un même cycle partagent le même `ts_utc`.
- Les températures sont stockées en **°C** (convertie depuis les dixièmes de degré reçus de l'API).
  L'humidité (`humidity_value`) est stockée telle quelle : 440 signifie 44,0 %.
- Pour les valeurs textuelles, `value_num` est vide ; pour les nombres, `value_text` contient la même
  valeur écrite en texte.
- Pour lire une valeur, comparez le texte exactement : `output_status` vaut `active` ou `Inactive`, et
  « Inactive » contient « active ».

**Codes principaux d'un thermostat**

| Code | Signification | Unité ou valeurs |
|---|---|---|
| `temp_current` | température mesurée dans la pièce | °C |
| `temp_set` | consigne affichée par le thermostat ; elle ne suit pas le mode (reste à la valeur « présent ») | °C |
| `mode` | mode en cours | `at_home` (présent), `leaving_home` (absent), `pause`, `holiday` (vacances), `manual` |
| `at_home_setting`, `leaving_home_setting`, `pause_setting`, `holiday_setting` | consigne attachée à chaque mode | °C |
| `manual_mode_fast` | consigne du mode manuel | °C |
| `output_status` | demande de chauffe en cours (la vanne est commandée) | `active` ou `Inactive` |
| `work_state` | état de fonctionnement | par exemple `heat_active`, `Heat` |
| `SetpointChangeSource` | origine du dernier réglage de consigne | par exemple `schedule`, `Externally` |
| `humidity_value` | humidité relative (selon le modèle de thermostat) | dixièmes de %, non converti |
| `battery_percentage` | niveau de pile | % |
| `lower_temp`, `upper_temp` | limites de consigne réglées | °C |
| `child_lock`, `floor_sensor`, `switch`, `switch_state`, `fault`, `MeasuredValue`, `temp_mode`, `system_status_water` | état divers ; non utilisés par les scripts | |

Le contrôleur (`Danfoss Icon2 Controller`) ne renvoie que `fault` et `switch`. La passerelle n'est pas lue.

**Requêtes utiles** (avec `sqlite3 danfoss_history.db` ou n'importe quel client SQLite) :

```sql
-- dernières températures de chaque pièce
SELECT name, MAX(ts_utc) AS dernier, value_num AS temp_c
FROM readings WHERE code = 'temp_current' GROUP BY name;

-- nombre de cycles par jour, pour repérer les trous de collecte
SELECT substr(ts_utc, 1, 10) AS jour, COUNT(DISTINCT ts_utc) AS cycles
FROM readings WHERE code = 'temp_current' GROUP BY jour ORDER BY jour;

-- heures de chauffe par pièce et par jour (relevés toutes les 10 minutes)
SELECT name, substr(ts_utc, 1, 10) AS jour,
       ROUND(SUM(value_text = 'active') / 6.0, 1) AS heures_chauffe
FROM readings WHERE code = 'output_status' GROUP BY name, jour;
```

Les jours de ces requêtes sont en UTC. Les scripts d'analyse, eux, découpent en heure locale.

**Taille et sauvegarde.** La base croît d'environ 2 Mo par jour. L'export `--utile` (voir plus haut)
en garde l'essentiel pour l'analyse, sous une forme beaucoup plus légère. Pour sauvegarder sans risquer une copie
incohérente pendant une collecte, utilisez la commande de sauvegarde de SQLite :
`sqlite3 danfoss_history.db ".backup sauvegarde.db"`.

## 2. `meteo_correlation.py` : l'analyse

### Principe

Le script lit la base, télécharge les mesures 10 minutes de la station MétéoSuisse **GVE**
(température, rayonnement global, vent), associe à chaque relevé la mesure la plus proche (10 minutes
au plus), puis produit :

- un résumé par pièce dans le terminal ;
- des **CSV** (jointure détaillée, résumé par jour, énergie, ensoleillement) ;
- une **page HTML** avec les graphiques et un tableau, archivée à chaque exécution.

Toutes les journées sont découpées en **heure locale** (Europe/Zurich).

### Ce que contient la page HTML

1. **Heures de chauffe par jour selon la température extérieure**, une carte par pièce (nuage de points,
   droite de régression, corrélation). Un point = un jour complet.
2. **Énergie** (si des fichiers de compteur sont présents) : kWh par jour selon la température extérieure,
   avec le meilleur décalage (jour même, veille, moyenne) et la température d'équilibre estimée.
3. **Consigne et température mesurée** par pièce sur les derniers jours :
   - la consigne affichée est celle **attachée au mode en cours** (présent, absent, pause, vacances,
     manuel) à l'instant du relevé ; le programme horaire est ignoré ;
   - fond rose : chauffage actif ; bande de couleur : mode ; courbe verte : température extérieure ;
   - lignes verticales : repères de `evenements.txt` ;
   - rangée **ciel** : une icône par tranche de 3 h (jusqu'à 8 jours affichés), 6 h (jusqu'à 16 jours) ou
     un jour (au-delà), déduite du rayonnement mesuré, ce qui n'est pas une observation de la nébulosité.
4. **Ensoleillement des façades** : profil horaire moyen, courbes des derniers jours et tableau par jour
   pour la façade est (chambres) et la façade ouest (salon/cuisine).

### Paramètres

**Entrées et sorties**

| Paramètre | Rôle | Défaut |
|---|---|---|
| `--db` | base SQLite de la collecte | `danfoss_history.db` |
| `--weather-file` | CSV MétéoSuisse déjà téléchargé (évite le téléchargement) | téléchargement |
| `--outdir` | dossier des fichiers générés | `exports` à côté du script |
| `--out` | jointure chauffage + météo | `chauffage_meteo.csv` |
| `--daily-out` | résumé par pièce et par jour | `chauffage_jour.csv` |
| `--html` | page HTML | `chauffage_meteo.html` |
| `--energie-out` | énergie par jour | `energie_jour.csv` |
| `--soleil-out` | ensoleillement par jour | `soleil_jour.csv` |
| `--archive` | dossier des copies datées de la page HTML | `archive` à côté du script |
| `--min-readings` | nombre minimal de relevés pour retenir un jour (environ 17 h de données) | `100` |

**Compteur d'énergie**

| Paramètre | Rôle | Défaut |
|---|---|---|
| `--energie` | dossier (ou fichier) des `.ods` du compteur | `energie` à côté du script |
| `--compteur` | étiquette du compteur à lire dans le fichier | `JMP` |
| `--unite` | unité de l'index | `kWh` |

Le fichier `.ods` contient, pour chaque compteur, des relevés d'index horodatés (par exemple
`21-Oct-26 12:00:00 AM CEST`). Le script calcule la consommation entre deux relevés consécutifs et
l'attribue au jour local du milieu de l'intervalle. Les autres compteurs du fichier sont ignorés.

**Courbes et repères**

| Paramètre | Rôle | Défaut |
|---|---|---|
| `--courbe-jours` | jours affichés dans les courbes consigne/température | `7` |
| `--evenements-fichier` | fichier de repères | `evenements.txt` à côté du script |
| `--evenement "AAAA-MM-JJ HH:MM=libellé"` | repère supplémentaire (répétable) | |

Format de `evenements.txt` (heure locale, `#` pour un commentaire) :

```
# Repères affichés sur les courbes : AAAA-MM-JJ HH:MM | libellé
2026-12-13 08:50 | Circuit 5 (baie vitrée) partiellement fermé
```

Un repère n'apparaît que s'il est dans la période affichée par `--courbe-jours`.

**Ensoleillement des façades**

| Paramètre | Rôle | Défaut |
|---|---|---|
| `--soleil-jours` | jours analysés | `14` |
| `--facade-chambres` | orientation des chambres, en degrés depuis le nord | `132` (sud-est) |
| `--facade-salon` | orientation du salon/cuisine, en degrés depuis le nord | `300` (nord-ouest) |
| `--balcon-profondeur` | profondeur (m) du balcon qui surplombe le salon (`0` pour l'ignorer) | `2.11` |
| `--balcon-hauteur` | hauteur (m) du sol sous le balcon supérieur | `3.0` |
| `--vitrage-hauteur` | hauteur (m) de la partie vitrée du salon (hypothèse) | `2.2` |
| `--horizon-chambres AZ1-AZ2:HAUTEUR` | obstacle côté chambres, en degrés (répétable) | `90-140:5` et `140-230:60` |

Le calcul combine la **position du soleil** (formules astronomiques, coordonnées 46°12'39" N,
6°6'24" E) et le **rayonnement global mesuré à Cointrin**. La part directe et diffuse est estimée avec la
corrélation d'Erbs. L'éclairement obtenu est celui d'une paroi verticale. Le balcon supérieur est modélisé
comme un surplomb (ombre sur la partie vitrée du salon). Les obstacles côté chambres (immeuble d'en face,
cèdre) sont des tranches d'azimut qui masquent le soleil direct sous une hauteur donnée.

Pour la page : « soleil direct » signifie plus de 120 W/m² de rayonnement direct sur la façade, et
« possible » signifie que le soleil est face à la façade et au-dessus de l'horizon.

La page affiche aussi, pour chaque pièce, la corrélation entre les heures de chauffe (une fois retiré
l'effet du froid) et le soleil de sa façade. Elle est négative quand le soleil réduit le chauffage.

### Exemples

```bash
# rapport habituel
./venv/bin/python meteo_correlation.py --db danfoss_history.db

# rapport des 30 derniers jours, sous un autre nom
./venv/bin/python meteo_correlation.py --db danfoss_history.db \
    --courbe-jours 30 --soleil-jours 30 --html chauffage_meteo_30j.html

# météo déjà téléchargée, sans accès réseau
./venv/bin/python meteo_correlation.py --db danfoss_history.db --weather-file gve.csv

# autre horizon côté chambres
./venv/bin/python meteo_correlation.py --db danfoss_history.db \
    --horizon-chambres "90-140:8" --horizon-chambres "140-230:60"
```

### Fichiers produits (dans `exports/`)

| Fichier | Contenu |
|---|---|
| `chauffage_meteo.csv` | un relevé par ligne : heure UTC, pièce, température, consigne, chauffe, température extérieure, rayonnement, vent |
| `chauffage_jour.csv` | une ligne par pièce et par jour : heures de chauffe, température moyenne, météo moyenne |
| `energie_jour.csv` | consommation par jour (jours complets) avec la météo |
| `soleil_jour.csv` | par jour : rayonnement global, éclairement des façades est et ouest (kWh/m²), heures de soleil direct et possibles |
| `chauffage_meteo.html` | la page décrite plus haut ; une copie est ajoutée à `archive/chauffage_meteo_AAAA-MM-JJ_HH-MM-SS.html` |

## Tâches planifiées (exemples)

Remplacez les clés par les vôtres, ou utilisez `~/.danfoss_env`. Chemins à adapter.

| Tâche | Fréquence | Commande |
|---|---|---|
| Collecte | toutes les 10 minutes | `cd /chemin/danfoss && DANFOSS_API_KEY=... DANFOSS_API_SECRET=... ./venv/bin/python danfoss_heating.py --db danfoss_history.db >> danfoss.log 2>&1` |
| Export CSV | hebdomadaire | `cd /chemin/danfoss && ./venv/bin/python danfoss_heating.py --db danfoss_history.db --export exports/historique.csv` |
| Rapport | hebdomadaire | `cd /chemin/danfoss && ./venv/bin/python meteo_correlation.py --db danfoss_history.db` |
| Rapport mensuel | le 1er à 00 h 05 | `cd /chemin/danfoss && ./venv/bin/python meteo_correlation.py --db danfoss_history.db --courbe-jours 31 --soleil-jours 31 --html chauffage_meteo_30j.html` |

## Limites et précautions

- **Pas d'historique côté Danfoss** : tout ce qui précède la première collecte est perdu, et une panne du NAS
  laisse un trou dans les données.
- **La consigne `temp_set` ne suit pas le mode** : elle reste à la valeur du mode « présent ». C'est pourquoi
  l'analyse utilise la consigne propre à chaque mode.
- **Corrélation n'est pas causalité** : avec quelques jours de données, les pentes et les corrélations sont
  indicatives. Un plancher chauffant a une grande inertie, et des événements (cuisine, invités) créent des pointes.
- **Ensoleillement** : c'est un indice, pas un apport de chaleur exact. Les bâtiments voisins, les murs
  latéraux du balcon et la taille précise des fenêtres ne sont pas connus. Le ciel des icônes est estimé
  d'après le rayonnement.
- **Données personnelles** : la base, les CSV et les pages HTML décrivent la présence et les habitudes de
  l'appartement. Ne les publiez pas.

## Sources de données

- Thermostats : API Danfoss Ally, <https://developer.danfoss.com>.
- Météo : **MétéoSuisse**, données ouvertes (station Genève-Cointrin, GVE), à citer comme source
  (« Source : MétéoSuisse ») si vous publiez des résultats.
- Compteur d'énergie : relevés fournis par l'administrateur de l'immeuble.

## Licence

À définir. Pour garantir le crédit de l'auteur dans les travaux dérivés, **Apache-2.0** (avec un fichier
`NOTICE`) ou **MIT** conviennent.
