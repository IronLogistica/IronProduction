-- ════════════════════════════════════════════════════════════════════════════
--  CONTO LAVORO — migrazione 0010 (UP) — richiesta di Mauri, 02/12/2026
--  Ordine PLURIMENSILE: un ordine segnalato cosi' si puo' fatturare a fine mese
--  per quanto consegnato in quel mese, anche se la consegna e' parziale (es.
--  2 pz il 30/11 e il resto a dicembre: due fatture di fine mese). Senza la
--  segnalazione il Triple Watch dice NON FATTURARE finche' ordine e DDT non
--  coincidono. Tabella a parte (non una colonna su cl_ordine) cosi' le query
--  esistenti sugli ordini non cambiano: un ordine senza riga qui NON e' plurimensile.
--  Eseguire con CL_MIGRA_AUTO=0010 oppure:
--     python -m blueprints.conto_lavoro.migra su --esegui --conferma 0010
-- ════════════════════════════════════════════════════════════════════════════

SET LOCAL search_path TO conto_lavoro;

CREATE TABLE cl_ordine_plurimensile (
    ordine_id     INTEGER      PRIMARY KEY REFERENCES cl_ordine(id) ON DELETE CASCADE,
    attivo        BOOLEAN      NOT NULL DEFAULT TRUE,
    nota          TEXT         NOT NULL DEFAULT '',
    segnalato_da  VARCHAR(80)  NOT NULL DEFAULT '',
    aggiornato_il TIMESTAMPTZ  NOT NULL DEFAULT now()
);

INSERT INTO cl_schema_version (versione, descrizione)
VALUES (10, '0010: ordine PLURIMENSILE (fatturazione a fine mese per il consegnato del mese) per il Triple Watch');
