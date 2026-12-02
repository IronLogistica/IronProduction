-- CONTO LAVORO — migrazione 0009 (DOWN): rimuove il tipo di lavorazione per articolo
SET LOCAL search_path TO conto_lavoro;
DROP TABLE IF EXISTS cl_articolo_lavorazione;
DELETE FROM cl_schema_version WHERE versione = 9;
