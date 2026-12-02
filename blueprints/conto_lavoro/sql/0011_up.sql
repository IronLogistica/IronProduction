-- ════════════════════════════════════════════════════════════════════════════
--  CONTO LAVORO — migrazione 0011 (UP) — richiesta di Mauri, 02/12/2026
--  STATO del codice articolo cliente deciso da Angelo:
--    NUOVO     arrivato col DDT del cliente un prodotto nuovo: «NUOVO: FASI DA VEDERE»
--    REVISIONE «FASI DA RIVEDERE» (Marcello dice agli operai cosa fare)
--    SOSPESO   prezzi da rivedere col cliente: «MARCELLO, NON PRODURLO» (MasterWork blocca l'avvio)
--  Tabella a parte (le query esistenti sugli articoli non cambiano): senza riga = normale.
--  Eseguire con CL_MIGRA_AUTO=0011 oppure:
--     python -m blueprints.conto_lavoro.migra su --esegui --conferma 0011
-- ════════════════════════════════════════════════════════════════════════════

SET LOCAL search_path TO conto_lavoro;

CREATE TABLE cl_articolo_stato (
    articolo_id   INTEGER      PRIMARY KEY REFERENCES cl_articolo_cliente(id) ON DELETE CASCADE,
    stato         VARCHAR(10)  NOT NULL CHECK (stato IN ('NUOVO','REVISIONE','SOSPESO')),
    nota          TEXT         NOT NULL DEFAULT '',
    segnalato_da  VARCHAR(80)  NOT NULL DEFAULT '',
    aggiornato_il TIMESTAMPTZ  NOT NULL DEFAULT now()
);

INSERT INTO cl_schema_version (versione, descrizione)
VALUES (11, '0011: stato del codice articolo cliente (NUOVO / FASI DA RIVEDERE / SOSPESO) deciso da Angelo');
