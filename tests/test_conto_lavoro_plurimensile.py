"""Triple Watch SAP sul Conto lavoro (Mauri, 02/12/2026): si fattura solo se ordine e DDT coincidono,
salvo ordine PLURIMENSILE segnalato (fattura a fine mese del consegnato del mese). La fattura deve
coincidere con i DDT che richiama. Serve un Postgres locale (CL_TEST_PG_URL)."""
import os
import unittest
from datetime import date
from urllib.parse import urlsplit

from flask import Flask
from sqlalchemy import create_engine

from models import db
from blueprints.conto_lavoro import migra
from blueprints.conto_lavoro import models as clm
from blueprints.conto_lavoro.routes import cl_bp

PG_URL = os.environ.get('CL_TEST_PG_URL', '')
PG_LOCALE = urlsplit(PG_URL).hostname in ('localhost', '127.0.0.1') if PG_URL else False
RADICE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@unittest.skipUnless(PG_LOCALE, 'serve CL_TEST_PG_URL verso un Postgres LOCALE usa e getta')
class TestPlurimensile(unittest.TestCase):
    def setUp(self):
        eng = create_engine(PG_URL)
        with eng.begin() as c:
            c.exec_driver_sql('DROP SCHEMA IF EXISTS conto_lavoro CASCADE')
        eng.dispose()
        migra.applica_su_con_lock(PG_URL, migra.MIGRAZIONI[-1], out=lambda *_: None)
        self.app = Flask(__name__, template_folder=os.path.join(RADICE, 'templates'))
        self.app.config.update(TESTING=True, CL_ENABLED=True, SECRET_KEY='t', CL_PIN_ANGELO='1357',
                               SQLALCHEMY_DATABASE_URI='sqlite:///:memory:', SQLALCHEMY_TRACK_MODIFICATIONS=False,
                               SQLALCHEMY_BINDS={'conto_lavoro': {'url': PG_URL, 'execution_options':
                                                 {'schema_translate_map': {None: 'conto_lavoro'}}}})
        db.init_app(self.app)
        self.app.register_blueprint(cl_bp)
        with self.app.app_context():
            db.create_all(bind_key=None)
            c = clm.ClCliente(ragione_sociale='FAZA Srl', piva='01766260547')
            db.session.add(c); db.session.flush()
            a = clm.ClArticoloCliente(cliente_id=c.id, codice='AS_001693', descrizione='TELAIO', udm='PZ')
            db.session.add(a); db.session.flush()
            o = clm.ClOrdine(cliente_id=c.id, numero_ordine='300/IS', stato='CONFERMATO', data_documento=date(2026, 11, 20))
            db.session.add(o); db.session.flush()
            db.session.add(clm.ClOrdineRiga(ordine_id=o.id, n_riga=1, articolo_id=a.id, descrizione='TELAIO', quantita=10))
            db.session.commit()
            self.cid, self.oid = c.id, o.id
        self.c = self.app.test_client()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            for e in db.engines.values():
                e.dispose()
        eng = create_engine(PG_URL)
        with eng.begin() as c:
            c.exec_driver_sql('DROP SCHEMA IF EXISTS conto_lavoro CASCADE')
        eng.dispose()

    def _doc(self, tipo, numero, giorno, righe, rif):
        """righe: [(codice, quantita)]; rif: ('ORDINE'|'DDT', numero)."""
        with self.app.app_context():
            d = clm.ClTwDocumento(tipo=tipo, numero=numero, anno=giorno.year, data_documento=giorno,
                                  cliente_id=self.cid, cliente_nome='FAZA Srl')
            d.riferimenti.append(clm.ClTwRiferimento(tipo_rif=rif[0], numero_rif=rif[1]))
            for cod, q in righe:
                d.righe.append(clm.ClTwRiga(numero_ordine_rif='300' if tipo == 'DDT' else '', codice=cod,
                                            descrizione='TELAIO', quantita=q))
            db.session.add(d)
            db.session.commit()

    def _fatt(self):
        o = next(x for x in self.c.get('/conto-lavoro/api/triple-watch/quadro').json['ordini']
                 if x['numero_ordine'] == '300/IS')
        return o['fatturazione'], o

    def test_parziale_senza_segnalazione_non_si_fattura(self):
        self.assertEqual(self._fatt()[0]['codice'], 'NESSUNA_CONSEGNA')
        self._doc('DDT', '701', date(2026, 11, 28), [('AS_001693', 2)], ('ORDINE', '300'))
        f, _ = self._fatt()
        self.assertEqual((f['semaforo'], f['codice']), ('ROSSO', 'NON_FATTURARE'))
        self.assertIn('AS_001693: ordinati 10, consegnati 2', f['motivi'])

    def test_plurimensile_due_fatture_di_fine_mese(self):
        r = self.c.put(f'/conto-lavoro/api/ordini/{self.oid}/plurimensile', json={'plurimensile': True, 'nota': ''})
        self.assertEqual(r.status_code, 400)                                  # nota obbligatoria
        r = self.c.put(f'/conto-lavoro/api/ordini/{self.oid}/plurimensile',
                       json={'plurimensile': True, 'nota': '2 pz il 30/11, il resto a dicembre'})
        self.assertTrue(r.json['ok'])
        self.assertEqual(r.json['ordine']['plurimensile']['nota'], '2 pz il 30/11, il resto a dicembre')
        self.assertTrue(next(o for o in self.c.get('/conto-lavoro/api/ordini').json if o['id'] == self.oid)['plurimensile'])
        # novembre: 2 pz -> fatturabile parziale, solo i DDT di novembre
        self._doc('DDT', '701', date(2026, 11, 30), [('AS_001693', 2)], ('ORDINE', '300'))
        f, o = self._fatt()
        self.assertEqual((f['semaforo'], f['codice']), ('GIALLO', 'FATTURABILE_PARZIALE'))
        self.assertEqual([m['nome'] for m in f['mesi']], ['novembre 2026'])
        self.assertEqual(f['mesi'][0]['righe'], ['AS_001693: 2 pz'])
        self.assertIn('mese 1', f['titolo'])
        self.assertTrue(o['plurimensile'])
        # fattura di fine novembre giusta: in attesa del resto
        self._doc('FATTURA', '50', date(2026, 11, 30), [('AS_001693', 2)], ('DDT', '701'))
        f, o = self._fatt()
        self.assertEqual(f['codice'], 'IN_ATTESA')
        self.assertEqual(o['fatture'][0]['controllo']['esito'], 'OK')
        # dicembre: il resto -> a saldo
        self._doc('DDT', '760', date(2026, 12, 15), [('AS_001693', 8)], ('ORDINE', '300'))
        f, _ = self._fatt()
        self.assertEqual((f['semaforo'], f['codice']), ('VERDE', 'FATTURABILE_SALDO'))
        self.assertEqual([m['nome'] for m in f['mesi']], ['dicembre 2026'])
        # fattura di dicembre sbagliata (9 invece di 8) -> difforme
        self._doc('FATTURA', '61', date(2026, 12, 31), [('AS_001693', 9)], ('DDT', '760'))
        f, o = self._fatt()
        self.assertEqual((f['semaforo'], f['codice']), ('ROSSO', 'FATTURA_DIFFORME'))
        self.assertEqual(o['esito'], 'DIFFORME')
        self.assertEqual(f['fatture_difformi'][0]['numero'], '61')
        self.assertIn('AS_001693: fatturati 9, consegnati con i DDT richiamati 8', f['fatture_difformi'][0]['differenze'])
        # togliere la segnalazione resta tracciato
        self.assertTrue(self.c.put(f'/conto-lavoro/api/ordini/{self.oid}/plurimensile', json={'plurimensile': False}).json['ok'])
        with self.app.app_context():
            azioni = [a.azione for a in clm.ClAudit.query.filter_by(entita='cl_ordine', entita_id=str(self.oid)).all()]
        self.assertIn('ORDINE_PLURIMENSILE_ATTIVATO', azioni)
        self.assertIn('ORDINE_PLURIMENSILE_DISATTIVATO', azioni)

    def test_fatturato_in_parte_senza_segnalazione(self):
        self._doc('DDT', '701', date(2026, 11, 28), [('AS_001693', 2)], ('ORDINE', '300'))
        self._doc('FATTURA', '50', date(2026, 11, 30), [('AS_001693', 2)], ('DDT', '701'))
        f, _ = self._fatt()
        self.assertEqual((f['semaforo'], f['codice']), ('ROSSO', 'FATTURATO_PARZIALE'))

    def test_completo_e_eccedenza(self):
        self._doc('DDT', '701', date(2026, 11, 28), [('AS_001693', 10)], ('ORDINE', '300'))
        f, _ = self._fatt()
        self.assertEqual((f['semaforo'], f['codice']), ('VERDE', 'FATTURABILE'))
        self._doc('DDT', '702', date(2026, 11, 29), [('AS_001693', 1)], ('ORDINE', '300'))
        f, _ = self._fatt()
        self.assertEqual((f['semaforo'], f['codice']), ('ROSSO', 'NON_FATTURARE'))
        self.assertIn('consegnato più', f['titolo'])

    def test_ordine_a_mano_plurimensile_e_pagine(self):
        with self.c.session_transaction() as s:
            s['cl_angelo'] = True
        r = self.c.post('/conto-lavoro/api/ordini/manuale', json={
            'cliente_id': self.cid, 'numero_ordine': '301/IS', 'righe': [{'codice': 'AS_001693', 'quantita': 4}],
            'plurimensile': True, 'nota_plurimensile': 'meta a dicembre, meta a gennaio'})
        if r.json.get('angelo') is False:                                     # PIN richiesto: entra come Angelo
            self.c.post('/conto-lavoro/api/angelo/accesso', json={'pin': '1357'})
            r = self.c.post('/conto-lavoro/api/ordini/manuale', json={
                'cliente_id': self.cid, 'numero_ordine': '301/IS', 'righe': [{'codice': 'AS_001693', 'quantita': 4}],
                'plurimensile': True, 'nota_plurimensile': 'meta a dicembre, meta a gennaio'})
        self.assertTrue(r.json['ok'], r.json)
        self.assertEqual(r.json['ordine']['plurimensile']['nota'], 'meta a dicembre, meta a gennaio')
        for pagina in ('/conto-lavoro/ordini', '/conto-lavoro/triple-watch', '/conto-lavoro/fatture'):
            self.assertEqual(self.c.get(pagina).status_code, 200, pagina)


if __name__ == '__main__':
    unittest.main()
