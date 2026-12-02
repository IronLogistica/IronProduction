-- CONTO LAVORO — migrazione 0010 (DOWN): rimuove la segnalazione ordine PLURIMENSILE
SET LOCAL search_path TO conto_lavoro;
DROP TABLE IF EXISTS cl_ordine_plurimensile;
DELETE FROM cl_schema_version WHERE versione = 10;
