#!/usr/bin/env python3
"""Converte i GTFS statici degli operatori del Lazio in un unico database
SQLite compatto usato dall'app FermaSogno.

Sorgenti predefinite:

  roma     Roma Servizi per la Mobilità (Atac e altri gestori del rete urbana)
  cotral   Cotral S.p.A. (rete regionale del Lazio)

Il database prodotto contiene quattro tabelle:

  agencies    (agency_id, name, has_realtime)
  routes      (agency_id, route_id, short_name, long_name, route_type)
  route_stops (agency_id, route_id, direction_id, stop_sequence, stop_id,
               stop_name, lat, lon, avg_time_from_prev_sec)
  stop_departures
              (agency_id, route_id, direction_id, stop_id, service_class,
               departures)  -- orari di partenza programmati per fermata

`agency_id` è un namespace "<sorgente>:<agency_id GTFS>" (es. "roma:OP1",
"cotral:Cotral") e, insieme a `route_id`, forma la chiave primaria delle linee.
Serve perché i due feed riusano gli stessi `route_id` per linee diverse: la
linea 69 di Atac e la 69 di Cotral sono tratte completamente differenti.

`has_realtime` indica se la sorgente pubblica anche GTFS-Realtime. Dove manca
(Cotral) l'app stima i tempi dal solo orario teorico.

I `stop_name` di Cotral antepongono un nome di comune spesso abbreviato
("RIGNANO | Stazione"). Tramite `--comuni-map` (default `tools/cotral_comuni.json`)
il comune viene sostituito col nome completo ufficiale ("Rignano Flaminio |
Stazione"), solo per la visualizzazione: gli identificativi restano invariati.

`stop_departures` conserva gli orari di partenza programmati (in secondi dalla
mezzanotte, anche oltre le 24:00 per le corse di dopo mezzanotte) di ogni
fermata di una linea, raggruppati per classe di servizio (`feriale`, `sabato`,
`festivo`) ricavata da `calendar.txt`. Serve a mostrare "l'orario teorico di
partenza" agli operatori senza feed in tempo reale. Viene generata solo per le
sorgenti che non pubblicano GTFS-Realtime: per la rete di Roma (dove il Real-Time
c'è, e il cui `stop_times` è molto grande) non serve.

Per ogni coppia unica (agency_id, route_id, direction_id) viene scelto come
corsa rappresentativa il trip con il maggior numero di fermate (a parità,
quello che parte prima). Da quella corsa si estrae la sequenza ordinata delle
fermate e, per ognuna, il tempo medio di percorrenza dalla fermata
precedente (`avg_time_from_prev_sec`), calcolato come differenza tra
`arrival_time` corrente e `departure_time` precedente. Se il dato manca,
è incoerente o pari a zero si applica il fallback di 120 secondi.

Uso:
    python3 tools/build_lazio_db.py                       # scarica i feed ufficiali
    python3 tools/build_lazio_db.py --source roma=rome_static_gtfs.zip
    python3 tools/build_lazio_db.py --source roma=... --source cotral=https://.../GTFS_COTRAL.zip
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import sqlite3
import sys
import urllib.request
import zipfile
from typing import Dict, Iterable, List, Optional, Tuple

# Feed GTFS statici ufficiali: chiave della sorgente -> URL.
DEFAULT_SOURCES: Tuple[Tuple[str, str], ...] = (
    ("roma", "https://romamobilita.it/sites/default/files/rome_static_gtfs.zip"),
    ("cotral", "http://travel.mob.cotralspa.it:7777/GTFS/GTFS_COTRAL.zip"),
)

# Sorgenti che pubblicano anche GTFS-Realtime. Le altre vengono mostrate
# dall'app come "Programmato" (solo orario teorico).
REALTIME_SOURCES = frozenset({"roma"})

DEFAULT_OUTPUT = os.path.join("assets", "data", "lazio_gtfs.db")
DEFAULT_CACHE_DIR = os.path.join("tools", ".cache")

# Mappa dei nomi di comune abbreviati usati da Cotral nei `stop_name`
# (es. "RIGNANO" -> "Rignano Flaminio") verso il nome completo ufficiale.
# Solo per la visualizzazione: non cambia gli identificativi delle fermate.
DEFAULT_COMUNI_MAP = os.path.join("tools", "cotral_comuni.json")

# Sorgente a cui applicare la mappa dei comuni (Cotral).
COMUNI_MAP_SOURCE = "cotral"

FALLBACK_TRAVEL_SEC = 120

# Classe di servizio di default quando il feed non espone `calendar.txt`
# (es. Roma, che usa solo `calendar_dates.txt`): tutto ricade nel feriale.
DEFAULT_SERVICE_CLASS = "feriale"

SCHEMA = """
CREATE TABLE agencies (
    agency_id    TEXT PRIMARY KEY,
    name         TEXT NOT NULL,
    has_realtime INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE routes (
    agency_id  TEXT    NOT NULL,
    route_id   TEXT    NOT NULL,
    short_name TEXT,
    long_name  TEXT,
    route_type INTEGER,
    PRIMARY KEY (agency_id, route_id)
);

CREATE TABLE route_stops (
    agency_id               TEXT    NOT NULL,
    route_id                TEXT    NOT NULL,
    direction_id            INTEGER NOT NULL,
    stop_sequence           INTEGER NOT NULL,
    stop_id                 TEXT    NOT NULL,
    stop_name               TEXT,
    lat                     REAL,
    lon                     REAL,
    avg_time_from_prev_sec  INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX idx_route_stops_lookup
    ON route_stops (agency_id, route_id, direction_id, stop_sequence);

CREATE TABLE stop_departures (
    agency_id     TEXT    NOT NULL,
    route_id      TEXT    NOT NULL,
    direction_id  INTEGER NOT NULL,
    stop_id       TEXT    NOT NULL,
    service_class TEXT    NOT NULL,
    departures    TEXT    NOT NULL,
    PRIMARY KEY (agency_id, route_id, direction_id, stop_id, service_class)
);
"""


def log(message: str) -> None:
    print(f"[build_lazio_db] {message}", flush=True)


def namespace(source_key: str, gtfs_agency_id: str) -> str:
    """Chiave dell'operatore nel database: "<sorgente>:<agency_id GTFS>"."""
    return f"{source_key}:{gtfs_agency_id.strip() or 'unknown'}"


def parse_sources(values: Optional[List[str]]) -> List[Tuple[str, str]]:
    """Legge le sorgenti da `--source CHIAVE=URL` (ripetibile)."""
    if not values:
        return list(DEFAULT_SOURCES)

    sources: List[Tuple[str, str]] = []
    for value in values:
        key, separator, location = value.partition("=")
        if not separator or not key.strip() or not location.strip():
            raise SystemExit(
                f"Sorgente non valida: '{value}'. Usa CHIAVE=URL oppure "
                "CHIAVE=PERCORSO_LOCALE."
            )
        sources.append((key.strip(), location.strip()))
    return sources


def resolve_gtfs_path(source: str, cache_dir: str) -> str:
    """Restituisce il percorso locale del .zip, scaricandolo se necessario."""
    if os.path.isfile(source):
        log(f"Uso il file GTFS locale: {source}")
        return source

    if not source.lower().startswith(("http://", "https://")):
        raise SystemExit(
            f"File GTFS non trovato: {source}\n"
            "Passa un percorso locale valido a --source oppure un URL."
        )

    os.makedirs(cache_dir, exist_ok=True)
    target = os.path.join(cache_dir, os.path.basename(source.split("?")[0]))
    if not target or target.endswith(os.sep):
        target = os.path.join(cache_dir, "gtfs.zip")

    log(f"Scarico il GTFS da {source}")
    tmp = f"{target}.part"
    with urllib.request.urlopen(source) as response, open(tmp, "wb") as out:
        total = int(response.headers.get("Content-Length") or 0)
        downloaded = 0
        while True:
            chunk = response.read(1 << 20)
            if not chunk:
                break
            out.write(chunk)
            downloaded += len(chunk)
            if total:
                pct = downloaded * 100 / total
                print(f"\r  {downloaded / 1e6:6.1f} MB / {total / 1e6:.1f} MB "
                      f"({pct:5.1f}%)", end="", flush=True)
    print()
    os.replace(tmp, target)
    log(f"Scaricato in {target}")
    return target


def open_member(zip_path: str, name: str) -> io.TextIOWrapper:
    """Apre un file .txt interno allo zip come stream testuale UTF-8."""
    archive = zipfile.ZipFile(zip_path)
    member = _find_member(archive, name)
    if member is None:
        archive.close()
        raise SystemExit(f"File {name} non presente nell'archivio GTFS.")
    raw = archive.open(member)
    return io.TextIOWrapper(raw, encoding="utf-8-sig", newline="")


def _find_member(archive: zipfile.ZipFile, name: str) -> Optional[str]:
    for candidate in archive.namelist():
        base = os.path.basename(candidate)
        if base.lower() == name.lower():
            return candidate
    return None


def has_member(zip_path: str, name: str) -> bool:
    """True se il file [name] è presente nell'archivio GTFS."""
    with zipfile.ZipFile(zip_path) as archive:
        return _find_member(archive, name) is not None


def read_rows(zip_path: str, name: str) -> Iterable[Dict[str, str]]:
    stream = open_member(zip_path, name)
    try:
        reader = csv.DictReader(stream)
        for row in reader:
            yield row
    finally:
        stream.close()
        stream.buffer.close()  # type: ignore[attr-defined]


def parse_time(value: str) -> Optional[int]:
    """Converte 'HH:MM:SS' (anche oltre le 24h) in secondi dalla mezzanotte."""
    if not value:
        return None
    parts = value.strip().split(":")
    if len(parts) != 3:
        return None
    try:
        hours, minutes, seconds = (int(p) for p in parts)
    except ValueError:
        return None
    return hours * 3600 + minutes * 60 + seconds


def load_agencies(zip_path: str) -> Dict[str, str]:
    """Restituisce la mappa agency_id GTFS -> nome leggibile."""
    agencies: Dict[str, str] = {}
    for row in read_rows(zip_path, "agency.txt"):
        agency_id = (row.get("agency_id") or "").strip()
        if not agency_id:
            continue
        agencies[agency_id] = (row.get("agency_name") or "").strip() or agency_id
    return agencies


def load_stops(zip_path: str) -> Dict[str, Tuple[str, float, float]]:
    stops: Dict[str, Tuple[str, float, float]] = {}
    for row in read_rows(zip_path, "stops.txt"):
        stop_id = (row.get("stop_id") or "").strip()
        if not stop_id:
            continue
        try:
            lat = float(row.get("stop_lat") or "nan")
            lon = float(row.get("stop_lon") or "nan")
        except ValueError:
            continue
        stops[stop_id] = ((row.get("stop_name") or "").strip(), lat, lon)
    return stops


def load_comune_names(path: str) -> Dict[str, str]:
    """Carica la mappa token-comune Cotral -> nome completo ufficiale.

    Il file è un dizionario JSON (es. "RIGNANO": "Rignano Flaminio"). Se il
    file non esiste i nomi restano quelli originali del feed.
    """
    if not os.path.isfile(path):
        log(f"Mappa comuni non trovata ({path}): uso i nomi originali.")
        return {}
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def expand_stop_name(stop_name: str, comune_names: Dict[str, str]) -> str:
    """Sostituisce il comune abbreviato in testa a `stop_name` col nome intero.

    I `stop_name` di Cotral hanno forma "COMUNE | Località # codice": solo la
    parte prima di " |" viene espansa. Se il comune non è mappato, il nome è
    restituito invariato.
    """
    if not comune_names or " |" not in stop_name:
        return stop_name
    token, separator, rest = stop_name.partition(" |")
    full = comune_names.get(token.strip())
    return f"{full}{separator}{rest}" if full else stop_name


def load_trips(zip_path: str) -> List[Tuple[str, int, str, str]]:
    """Restituisce (trip_id, direction_id, route_id, service_id) per ogni trip."""
    trips: List[Tuple[str, int, str, str]] = []
    for row in read_rows(zip_path, "trips.txt"):
        trip_id = (row.get("trip_id") or "").strip()
        route_id = (row.get("route_id") or "").strip()
        if not trip_id or not route_id:
            continue
        try:
            direction = int(row.get("direction_id") or 0)
        except ValueError:
            direction = 0
        service_id = (row.get("service_id") or "").strip()
        trips.append((trip_id, direction, route_id, service_id))
    return trips


def load_service_classes(zip_path: str) -> Dict[str, str]:
    """Classifica ogni `service_id` in `feriale`, `sabato` o `festivo`.

    Usa `calendar.txt` (giorni della settimana attivi): se il servizio copre
    almeno un giorno dal lunedì al venerdì è feriale, se copre il sabato è
    sabato, se copre solo la domenica è festivo. I feed privi di `calendar.txt`
    restituiscono una mappa vuota: le corse ricadranno nella classe di default.
    """
    if not has_member(zip_path, "calendar.txt"):
        return {}

    weekdays = ("monday", "tuesday", "wednesday", "thursday", "friday")
    classes: Dict[str, str] = {}
    for row in read_rows(zip_path, "calendar.txt"):
        service_id = (row.get("service_id") or "").strip()
        if not service_id:
            continue
        active = [(row.get(day) or "").strip() == "1" for day in weekdays]
        if any(active):
            classes[service_id] = "feriale"
        elif (row.get("saturday") or "").strip() == "1":
            classes[service_id] = "sabato"
        elif (row.get("sunday") or "").strip() == "1":
            classes[service_id] = "festivo"
    return classes


def load_routes(zip_path: str) -> List[Tuple[str, str, str, str, int]]:
    """Restituisce (route_id, agency_id GTFS, short_name, long_name, route_type)."""
    routes: List[Tuple[str, str, str, str, int]] = []
    for row in read_rows(zip_path, "routes.txt"):
        route_id = (row.get("route_id") or "").strip()
        if not route_id:
            continue
        try:
            route_type = int(row.get("route_type") or 3)
        except ValueError:
            route_type = 3
        routes.append(
            (
                route_id,
                (row.get("agency_id") or "").strip(),
                (row.get("route_short_name") or "").strip(),
                (row.get("route_long_name") or "").strip(),
                route_type,
            )
        )
    return routes


def count_stops_per_trip(zip_path: str, wanted: set) -> Dict[str, int]:
    """Primo passaggio su stop_times.txt: conta le fermate delle corse utili."""
    counts: Dict[str, int] = {}
    for row in read_rows(zip_path, "stop_times.txt"):
        trip_id = (row.get("trip_id") or "").strip()
        if trip_id in wanted:
            counts[trip_id] = counts.get(trip_id, 0) + 1
    return counts


def collect_stop_times(zip_path: str, wanted: set) -> Dict[str, List[Dict[str, str]]]:
    """Secondo passaggio su stop_times.txt: raccoglie solo le corse scelte."""
    collected: Dict[str, List[Dict[str, str]]] = {}
    for row in read_rows(zip_path, "stop_times.txt"):
        trip_id = (row.get("trip_id") or "").strip()
        if trip_id in wanted:
            collected.setdefault(trip_id, []).append(row)
    return collected


def collect_departures(
    zip_path: str,
    trips: List[Tuple[str, int, str, str]],
    service_classes: Dict[str, str],
    agency_of_route: Dict[str, str],
) -> Dict[Tuple[str, str, int, str, str], set]:
    """Raccoglie gli orari di partenza programmati di tutte le corse.

    Restituisce un dizionario con chiave
    (agency_id, route_id, direction_id, service_class, stop_id) e valore
    l'insieme dei secondi dalla mezzanotte in cui un mezzo parte da quella
    fermata. I duplicati (stesse partenze su servizi diversi della stessa
    classe) vengono unificati.
    """
    trip_info: Dict[str, Tuple[str, str, int, str]] = {}
    for trip_id, direction, route_id, service_id in trips:
        agency_id = agency_of_route.get(route_id)
        if agency_id is None:
            continue
        trip_info[trip_id] = (
            agency_id,
            route_id,
            direction,
            service_classes.get(service_id, DEFAULT_SERVICE_CLASS),
        )

    departures: Dict[Tuple[str, str, int, str, str], set] = {}
    for row in read_rows(zip_path, "stop_times.txt"):
        info = trip_info.get((row.get("trip_id") or "").strip())
        if info is None:
            continue
        stop_id = (row.get("stop_id") or "").strip()
        if not stop_id:
            continue
        seconds = parse_time(row.get("departure_time", ""))
        if seconds is None:
            seconds = parse_time(row.get("arrival_time", ""))
        if seconds is None:
            continue
        agency_id, route_id, direction, service_class = info
        key = (agency_id, route_id, direction, service_class, stop_id)
        bucket = departures.get(key)
        if bucket is None:
            bucket = set()
            departures[key] = bucket
        bucket.add(seconds)
    return departures


def choose_representative_trips(
    trips: List[Tuple[str, int, str, str]],
    stop_counts: Dict[str, int],
) -> Dict[Tuple[str, int], str]:
    """Sceglie la corsa con più fermate per ogni (route_id, direction_id)."""
    best: Dict[Tuple[str, int], Tuple[int, str]] = {}
    for trip_id, direction, route_id, _service_id in trips:
        count = stop_counts.get(trip_id, 0)
        if count <= 0:
            continue
        key = (route_id, direction)
        current = best.get(key)
        if current is None or count > current[0]:
            best[key] = (count, trip_id)
    return {key: trip_id for key, (_, trip_id) in best.items()}


def build_route_stops(
    trip_id: str,
    raw_times: List[Dict[str, str]],
    stops: Dict[str, Tuple[str, float, float]],
) -> List[Tuple[int, str, str, float, float, int]]:
    """Costruisce le righe route_stops per una corsa rappresentativa."""
    ordered = sorted(
        raw_times,
        key=lambda r: int((r.get("stop_sequence") or "0").strip() or 0),
    )

    rows: List[Tuple[int, str, str, float, float, int]] = []
    prev_departure: Optional[int] = None

    for index, row in enumerate(ordered, start=1):
        stop_id = (row.get("stop_id") or "").strip()
        stop = stops.get(stop_id)
        if stop is None:
            continue
        name, lat, lon = stop

        arrival = parse_time(row.get("arrival_time", ""))
        departure = parse_time(row.get("departure_time", ""))

        if prev_departure is None:
            travel = 0  # prima fermata: nessuna fermata precedente
        else:
            reference = arrival if arrival is not None else departure
            travel = (
                reference - prev_departure
                if reference is not None
                else 0
            )
            if travel <= 0:
                travel = FALLBACK_TRAVEL_SEC

        rows.append((index, stop_id, name, lat, lon, travel))

        # La prossima fermata parte da quando lasciamo questa.
        next_departure = departure if departure is not None else arrival
        prev_departure = (
            next_departure if next_departure is not None else prev_departure
        )

    return rows


def build_source(
    connection: sqlite3.Connection,
    source_key: str,
    zip_path: str,
    comune_names: Optional[Dict[str, str]] = None,
) -> Tuple[int, int]:
    """Aggiunge al database le linee e le fermate di una sorgente."""
    has_realtime = 1 if source_key in REALTIME_SOURCES else 0
    agency_names: Dict[str, str] = {
        namespace(source_key, agency_id): name
        for agency_id, name in load_agencies(zip_path).items()
    }

    stops = load_stops(zip_path)
    if comune_names and source_key == COMUNI_MAP_SOURCE:
        stops = {
            stop_id: (expand_stop_name(name, comune_names), lat, lon)
            for stop_id, (name, lat, lon) in stops.items()
        }
    trips = load_trips(zip_path)

    # routes.txt: una riga per linea, con l'operatore di riferimento.
    agency_of_route: Dict[str, str] = {}
    seen_routes: set = set()
    route_rows: List[Tuple[str, str, str, str, int]] = []
    for route_id, gtfs_agency, short_name, long_name, route_type in load_routes(
        zip_path
    ):
        agency_id = namespace(source_key, gtfs_agency)
        if (agency_id, route_id) in seen_routes:
            continue
        seen_routes.add((agency_id, route_id))
        agency_of_route[route_id] = agency_id
        agency_names.setdefault(agency_id, gtfs_agency or "Altro")
        route_rows.append(
            (agency_id, route_id, short_name, long_name, route_type)
        )

    wanted_trips = {
        trip_id
        for trip_id, _, route_id, _ in trips
        if route_id in agency_of_route
    }

    log(f"[{source_key}] fermate: {len(stops)}, corse: {len(trips)}, "
        f"linee: {len(route_rows)}")

    log(f"[{source_key}] passo 1/2: conteggio fermate per corsa…")
    stop_counts = count_stops_per_trip(zip_path, wanted_trips)

    representative = choose_representative_trips(trips, stop_counts)
    log(f"[{source_key}] tratte rappresentative: {len(representative)}")

    wanted_representatives = set(representative.values())
    log(f"[{source_key}] passo 2/2: raccolta stop_times delle corse scelte…")
    stop_times = collect_stop_times(zip_path, wanted_representatives)

    stop_rows: List[Tuple] = []
    for (route_id, direction), trip_id in representative.items():
        agency_id = agency_of_route.get(route_id)
        if agency_id is None:
            continue
        for sequence, stop_id, name, lat, lon, travel in build_route_stops(
            trip_id, stop_times.get(trip_id, []), stops
        ):
            stop_rows.append(
                (
                    agency_id,
                    route_id,
                    direction,
                    sequence,
                    stop_id,
                    name,
                    lat,
                    lon,
                    travel,
                )
            )

    connection.executemany(
        "INSERT INTO agencies (agency_id, name, has_realtime) VALUES (?, ?, ?)",
        [(agency_id, name, has_realtime) for agency_id, name in agency_names.items()],
    )
    connection.executemany(
        "INSERT INTO routes (agency_id, route_id, short_name, long_name, "
        "route_type) VALUES (?, ?, ?, ?, ?)",
        route_rows,
    )
    connection.executemany(
        "INSERT INTO route_stops (agency_id, route_id, direction_id, "
        "stop_sequence, stop_id, stop_name, lat, lon, avg_time_from_prev_sec) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        stop_rows,
    )

    # Orari programmati di partenza: solo per gli operatori senza feed in tempo
    # reale, ai quali servono per mostrare l'orario teorico alla fermata.
    departure_count = 0
    if source_key not in REALTIME_SOURCES:
        log(f"[{source_key}] estrazione orari programmati di partenza…")
        service_classes = load_service_classes(zip_path)
        departures = collect_departures(
            zip_path, trips, service_classes, agency_of_route
        )
        departure_rows: List[Tuple[str, str, int, str, str, str]] = [
            (
                agency_id,
                route_id,
                direction,
                stop_id,
                service_class,
                ",".join(str(seconds) for seconds in sorted(times)),
            )
            for (agency_id, route_id, direction, service_class, stop_id), times
            in departures.items()
        ]
        connection.executemany(
            "INSERT OR REPLACE INTO stop_departures (agency_id, route_id, "
            "direction_id, stop_id, service_class, departures) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            departure_rows,
        )
        departure_count = len(departure_rows)

    connection.commit()

    log(f"[{source_key}] aggiunte {len(route_rows)} linee, "
        f"{len(stop_rows)} righe fermata, {departure_count} gruppi di partenze "
        f"(tempo reale: {'sì' if has_realtime else 'no'})")
    return len(route_rows), len(stop_rows)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source",
        action="append",
        metavar="CHIAVE=URL",
        help="Sorgente GTFS (ripetibile). Default: i feed ufficiali roma e cotral.",
    )
    parser.add_argument(
        "--out",
        default=DEFAULT_OUTPUT,
        help=f"Percorso del database SQLite di output (default: {DEFAULT_OUTPUT}).",
    )
    parser.add_argument(
        "--cache-dir",
        default=DEFAULT_CACHE_DIR,
        help="Cartella dove salvare i .zip scaricati.",
    )
    parser.add_argument(
        "--comuni-map",
        default=DEFAULT_COMUNI_MAP,
        help="Mappa JSON dei nomi di comune abbreviati -> nome completo "
        f"(default: {DEFAULT_COMUNI_MAP}).",
    )
    args = parser.parse_args(argv)

    sources = parse_sources(args.source)
    keys = [key for key, _ in sources]
    if len(keys) != len(set(keys)):
        raise SystemExit(f"Chiavi di sorgente duplicate: {keys}")

    comune_names = load_comune_names(args.comuni_map)
    if comune_names:
        log(f"Caricati {len(comune_names)} nomi di comune da {args.comuni_map}")

    output_path = args.out
    output_dir = os.path.dirname(output_path)
    if output_dir:
        os.makedirs(output_dir, exist_ok=True)
    if os.path.exists(output_path):
        os.remove(output_path)

    connection = sqlite3.connect(output_path)
    try:
        connection.executescript(SCHEMA)

        total_routes = 0
        total_stops = 0
        for source_key, location in sources:
            zip_path = resolve_gtfs_path(location, args.cache_dir)
            routes, stop_rows = build_source(
                connection, source_key, zip_path, comune_names
            )
            total_routes += routes
            total_stops += stop_rows

        connection.execute("VACUUM")
    finally:
        connection.close()

    log(f"Database creato: {output_path}")
    log(f"  righe in routes      : {total_routes}")
    log(f"  righe in route_stops : {total_stops}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
