#!/usr/bin/env python3
"""Genera il `manifest.json` che descrive il database distribuito all'app.

Calcola dimensione e hash SHA256 del file `lazio_gtfs.db` e scrive un manifest
con versione, URL di download (asset di una GitHub Release) e metadati. L'app
scarica il manifest, confronta la versione con quella locale e, se diversa,
scarica il DB dall'URL indicato verificandone l'hash prima di usarlo.

Uso tipico (eseguito nel repository dei dati):

    python3 tools/publish_db.py \
        --repo utente/FermaSogno-data \
        --version 4 \
        --db lazio_gtfs.db

Il tag della Release è `v<versione>` e il nome dell'asset coincide con il
basename del database (es. `lazio_gtfs.db`).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import datetime, timezone


def sha256_of(path: str, chunk_size: int = 1 << 20) -> str:
    """Restituisce l'hash SHA256 esadecimale del file indicato."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(chunk_size), b""):
            digest.update(block)
    return digest.hexdigest()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="lazio_gtfs.db",
                        help="Database da descrivere (default: lazio_gtfs.db).")
    parser.add_argument("--manifest", default="manifest.json",
                        help="File manifest di output (default: manifest.json).")
    parser.add_argument("--version", type=int, required=True,
                        help="Versione del database (intero, es. 4).")
    parser.add_argument("--min-app-version", type=int, default=1,
                        help="Versione minima dell'app che può usare questo DB.")
    parser.add_argument("--repo", required=True,
                        help="Repository GitHub dei dati, es. utente/FermaSogno-data.")
    parser.add_argument("--tag", default=None,
                        help="Tag della Release (default: v<versione>).")
    parser.add_argument("--asset-name", default=None,
                        help="Nome dell'asset (default: basename del database).")
    args = parser.parse_args(argv)

    if not os.path.isfile(args.db):
        raise SystemExit(f"Database non trovato: {args.db}")

    tag = args.tag or f"v{args.version}"
    asset_name = args.asset_name or os.path.basename(args.db)
    url = (
        f"https://github.com/{args.repo.strip('/')}"
        f"/releases/download/{tag}/{asset_name}"
    )

    manifest = {
        "version": args.version,
        "min_app_version": args.min_app_version,
        "asset_name": asset_name,
        "size": os.path.getsize(args.db),
        "sha256": sha256_of(args.db),
        "url": url,
        "built_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }

    with open(args.manifest, "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, indent=2, ensure_ascii=False)
        handle.write("\n")

    print(f"[publish_db] manifest scritto in {args.manifest}")
    for key, value in manifest.items():
        print(f"  {key}: {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
