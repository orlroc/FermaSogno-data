#!/usr/bin/env python3
"""Genera `tools/cotral_comuni.json`: mappa token-comune Cotral -> nome completo.

I `stop_name` di Cotral antepongono un nome di comune spesso abbreviato
("RIGNANO | Stazione", "BASSANO T. | ..."). Questo script espande
l'abbreviazione al nome ufficiale completo ("Rignano Flaminio", "Bassano in
Teverina") scegliendo, tra i candidati omonimi, quello geograficamente più
vicino al centroide delle fermate di quel token (disambiguazione degli omonimi).

Il file prodotto viene poi applicato da `tools/build_lazio_db.py` in fase di
costruzione del database, solo per la visualizzazione: gli identificativi delle
fermate restano invariati.

Fonti richieste:
  - il GTFS Cotral in `tools/.cache/GTFS_COTRAL.zip` (lo scarica
    `tools/build_lazio_db.py`);
  - l'elenco dei toponimi italiani di GeoNames
    (https://download.geonames.org/export/dump/IT.txt): per default letto da
    `/tmp/IT.txt`, sovrascrivibile con la variabile d'ambiente `GEONAMES_IT`.

Uso:
    python3 tools/gen_cotral_comuni.py
"""

import collections
import csv
import io
import json
import math
import os
import re
import sys
import zipfile

ZIP = os.path.join("tools", ".cache", "GTFS_COTRAL.zip")
GEO = os.environ.get("GEONAMES_IT", "/tmp/IT.txt")
OUT = os.path.join("tools", "cotral_comuni.json")

# Oltre questa distanza dal centroide delle fermate il match è considerato
# inaffidabile (probabile frazione e non comune): si tiene il nome originale.
MAX_DIST = 40000


def norm(s: str) -> str:
    s = re.sub(r"\(.*?\)", " ", s)               # rimuove le note tra parentesi
    s = s.lower().replace("'", " ").replace(".", " ").replace(",", " ")
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def hav(a, b, c, d):
    r = 6371000
    p1, p2 = math.radians(a), math.radians(c)
    dp = math.radians(c - a)
    dl = math.radians(d - b)
    x = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1, math.sqrt(x)))


def word_match(tok: str, cand: str) -> bool:
    """Una parola del token combacia con una parola del candidato."""
    if len(tok) == 1:
        return cand.startswith(tok)          # iniziale abbreviata (es. "S." -> San)
    return tok == cand


def matches(tokens, cand_words) -> bool:
    """Le parole del token compaiono in ordine (sottosequenza) nel candidato."""
    if not tokens or not cand_words:
        return False
    if not word_match(tokens[0], cand_words[0]):
        return False
    ptr = 1
    for tok in tokens[1:]:
        while ptr < len(cand_words) and not word_match(tok, cand_words[ptr]):
            ptr += 1
        if ptr >= len(cand_words):
            return False
        ptr += 1
    return True


def main() -> int:
    if not os.path.isfile(ZIP):
        raise SystemExit(f"GTFS Cotral non trovato: {ZIP}")
    if not os.path.isfile(GEO):
        raise SystemExit(
            f"Toponimi GeoNames non trovati: {GEO}\n"
            "Scarica https://download.geonames.org/export/dump/IT.txt "
            "o imposta la variabile d'ambiente GEONAMES_IT."
        )

    archive = zipfile.ZipFile(ZIP)

    def rows(name):
        with archive.open(name) as raw:
            yield from csv.DictReader(io.TextIOWrapper(raw, "utf-8-sig"))

    stop_lat, stop_lon = {}, {}
    token_stops = collections.defaultdict(list)
    for row in rows("stops.txt"):
        stop_id = row["stop_id"]
        stop_name = row["stop_name"] or ""
        try:
            stop_lat[stop_id] = float(row["stop_lat"])
            stop_lon[stop_id] = float(row["stop_lon"])
        except ValueError:
            pass
        if " |" in stop_name:
            token = stop_name.split(" |")[0].strip()
            if token:
                token_stops[token].append(stop_id)

    def centroid(ids):
        pts = [(stop_lat[i], stop_lon[i]) for i in ids if i in stop_lat]
        if not pts:
            return None
        return (sum(p[0] for p in pts) / len(pts),
                sum(p[1] for p in pts) / len(pts))

    # Candidati: sedi di comune (P/PPLA*, PPLC) e confini amministrativi (A/ADM3).
    places = []
    with open(GEO, encoding="utf-8") as handle:
        for line in handle:
            c = line.rstrip("\n").split("\t")
            if len(c) < 11:
                continue
            cls, code = c[6], c[7]
            ok = (cls == "P" and (code.startswith("PPLA") or code == "PPLC")) or \
                 (cls == "A" and code == "ADM3")
            if not ok:
                continue
            try:
                lat, lon = float(c[4]), float(c[5])
            except ValueError:
                continue
            for name in {c[1], c[2]}:
                if name:
                    places.append((norm(name), c[1], lat, lon, cls))

    resolved = {}
    unresolved = []
    for token, ids in sorted(token_stops.items()):
        tokens = norm(token).split()
        cen = centroid(ids)
        cands = [p for p in places if matches(tokens, p[0].split())]
        if not cands or not cen:
            unresolved.append(token)
            continue
        cands.sort(key=lambda p: hav(cen[0], cen[1], p[2], p[3]))
        best_d = hav(cen[0], cen[1], cands[0][2], cands[0][3])
        if best_d > MAX_DIST:
            unresolved.append(token)     # match troppo lontano: probabile frazione
            continue
        # Preferisce il nome ufficiale del comune (classe A/ADM3) se quasi
        # equidistante alla sede popolata più vicina.
        adm = [p for p in cands
               if p[4] == "A" and hav(cen[0], cen[1], p[2], p[3]) <= best_d + 3000]
        best = min(adm, key=lambda p: hav(cen[0], cen[1], p[2], p[3])) \
            if adm else cands[0]
        resolved[token] = best[1]

    with open(OUT, "w", encoding="utf-8") as handle:
        json.dump(resolved, handle, ensure_ascii=False, indent=1, sort_keys=True)

    print(f"token: {len(token_stops)}  risolti: {len(resolved)}  "
          f"non risolti: {len(unresolved)}", file=sys.stderr)
    print("NON RISOLTI (frazioni/località, lasciate invariate):",
          sorted(unresolved), file=sys.stderr)
    print(f"Scritto {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
