-- ════════════════════════════════════════════════════════════════════════════
--  CONTO LAVORO — migrazione 0009 (UP) — richiesta di Mauri, 02/12/2026
--  Tipo di lavorazione per codice articolo cliente: SALDATURA oppure STELLE.
--  Il LIVE separa le due lavorazioni in due sezioni. Tabella a parte (non una
--  colonna su cl_articolo_cliente) cosi' le query esistenti sugli articoli non
--  cambiano: un articolo senza riga qui conta come SALDATURA.
--  Eseguire con CL_MIGRA_AUTO=0009 oppure:
--     python -m blueprints.conto_lavoro.migra su --esegui --conferma 0009
-- ════════════════════════════════════════════════════════════════════════════

SET LOCAL search_path TO conto_lavoro;

CREATE TABLE cl_articolo_lavorazione (
    articolo_id  INTEGER     PRIMARY KEY REFERENCES cl_articolo_cliente(id) ON DELETE CASCADE,
    tipo         VARCHAR(10) NOT NULL CHECK (tipo IN ('SALDATURA','STELLE')),
    aggiornato_il TIMESTAMPTZ NOT NULL DEFAULT now()
);

INSERT INTO cl_schema_version (versione, descrizione)
VALUES (9, '0009: tipo di lavorazione per articolo cliente (SALDATURA / STELLE) per il monitor LIVE');
