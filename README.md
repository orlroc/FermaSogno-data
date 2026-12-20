# FermaSogno-data

Repository pubblico dei dati dell'app FermaSogno (GTFS del Lazio: ATAC/Roma e COTRAL).

Contiene gli script di build e il manifest; il database vero e proprio è distribuito
come **asset di una GitHub Release**, non versionato nel tree git.

## Struttura

- tools/build_lazio_db.py    unisce i feed GTFS statici in un unico SQLite
- tools/gen_cotral_comuni.py genera la mappa dei nomi di comune COTRAL
- tools/publish_db.py        calcola SHA256 e scrive manifest.json
- tools/cotral_comuni.json   mappa nomi comuni (generata)
- manifest.json              versione, dimensione, hash e URL del database

## Aggiornamento automatico

La workflow [`.github/workflows/update-db.yml`](.github/workflows/update-db.yml)
gira **ogni lunedì alle 03:00 UTC** ed è avviabile a mano dal tab *Actions*
(*workflow_dispatch*). Fa tutto in sequenza:

1. scarica i feed GTFS ufficiali e ricostruisce `lazio_gtfs.db`;
2. confronta lo SHA256 con quello pubblicato: se è **identico**, si ferma
   (nessuna Release, nessun nuovo manifest);
3. se è cambiato, incrementa la versione, rigenera `manifest.json`, crea la
   Release `v<N>` con l'asset e committa il manifest su `main`.

La regola "pubblica solo se cambiato" fa sì che la cadenza reale segua il
cambio dei feed, non il calendario del job.

## Aggiornare il database a mano (esempio: versione 5)

    python3 tools/build_lazio_db.py --out lazio_gtfs.db
    python3 tools/publish_db.py --repo orlroc/FermaSogno-data --version 5 --db lazio_gtfs.db
    gh release create v5 lazio_gtfs.db --title "GTFS Lazio v5" --notes "..."
    git add manifest.json && git commit -m "manifest v5" && git push

## Come l'app usa questi dati

1. Scarica manifest.json.
2. Confronta "version" con quella locale.
3. Se diversa, scarica il DB da "url" e verifica "sha256".
4. Sostituisce il database locale.
