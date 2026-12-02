-- CONTO LAVORO — migrazione 0011 (DOWN): rimuove lo stato del codice articolo cliente
SET LOCAL search_path TO conto_lavoro;
DROP TABLE IF EXISTS cl_articolo_stato;
DELETE FROM cl_schema_version WHERE versione = 11;
