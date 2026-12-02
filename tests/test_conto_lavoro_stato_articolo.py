"""Stato del codice deciso da Angelo (Mauri, 02/12/2026): NUOVO: FASI DA VEDERE, FASI DA RIVEDERE, SOSPESO
(Marcello non deve produrlo). Si salva nel Conto lavoro, si vede nel LIVE e si porta su MasterWork.
Serve un Postgres locale (CL_TEST_PG_URL)."""
import os
import unittest
from unittest import mock
from urllib.parse import urlsplit

from flask import Flask
from sqlalchemy import create_engine

from models import db
from blueprints.conto_lavoro import migra
from blueprints.conto_lavoro import models as clm
from blueprints.conto_lavoro.routes import cl_bp
from blueprints.produzione_pp import routes as pp

PG_URL = os.environ.get('CL_TEST_PG_URL', '')
PG_LOCALE = urlsplit(PG_URL).hostname in ('localhost', '127.0.0.1') if PG_URL else False
RADICE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@unittest.skipUnless(PG_LOCALE, 'serve CL_TEST_PG_URL verso un Postgres LOCALE usa e getta')
class TestStatoArticolo(unittest.TestCase):
    def setUp(self):
        eng = create_engine(PG_URL)
        with eng.begin() as c:
            c.exec_driver_sql('DROP SCHEMA IF EXISTS conto_lavoro CASCADE')
        eng.dispose()
        migra.applica_su_con_lock(PG_URL, migra.MIGRAZIONI[-1], out=lambda *_: None)
        self.app = Flask(__name__, template_folder=os.path.join(RADICE, 'templates'))
        self.app.config.update(TESTING=True, CL_ENABLED=True, SECRET_KEY='t', CL_PIN_ANGELO='1357',
                               MASTERWORK_URL='https://mw.example', PP_API_TOKEN='segreto',
                               SQLALCHEMY_DATABASE_URI='sqlite:///:memory:', SQLALCHEMY_TRACK_MODIFICATIONS=False,
                               SQLALCHEMY_BINDS={'conto_lavoro': {'url': PG_URL, 'execution_options':
                                                 {'schema_translate_map': {None: 'conto_lavoro'}}}})
        db.init_app(self.app)
        self.app.register_blueprint(cl_bp)
        self.app.register_blueprint(pp.pp_bp)
        with self.app.app_context():
            db.create_all(bind_key=None)
            c = clm.ClCliente(ragione_sociale='FAZA Srl')
            db.session.add(c); db.session.flush()
            a = clm.ClArticoloCliente(cliente_id=c.id, codice='AS_001693', descrizione='TELAIO', udm='PZ')
            db.session.add(a); db.session.flush()
            o = clm.ClOrdine(cliente_id=c.id, numero_ordine='300/IS', stato='CONFERMATO')
            db.session.add(o); db.session.flush()
            db.session.add(clm.ClOrdineRiga(ordine_id=o.id, n_riga=1, articolo_id=a.id, descrizione='TELAIO', quantita=5))
            db.session.commit()
            self.aid = a.id
        self.c = self.app.test_client()
        pp._FOTO_MW_CACHE.clear()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            for e in db.engines.values():
                e.dispose()
        eng = create_engine(PG_URL)
        with eng.begin() as c:
            c.exec_driver_sql('DROP SCHEMA IF EXISTS conto_lavoro CASCADE')
        eng.dispose()

    def _angelo(self):
        self.assertTrue(self.c.post('/conto-lavoro/api/angelo/accesso', json={'pin': '1357'}).json['ok'])

    def _stato_live(self):
        return self.c.get('/conto-lavoro/api/live').json[0]['ordini'][0]['righe'][0]['stato_articolo']

    def test_solo_angelo_e_stati(self):
        r = self.c.put(f'/conto-lavoro/api/articoli/{self.aid}/stato', json={'stato': 'NUOVO'})
        self.assertEqual(r.status_code, 403)
        self._angelo()
        self.assertTrue(self.c.put(f'/conto-lavoro/api/articoli/{self.aid}/stato', json={'stato': 'NUOVO'}).json['ok'])
        self.assertEqual(self._stato_live()['testo'], 'NUOVO: FASI DA VEDERE')
        self.assertTrue(self.c.put(f'/conto-lavoro/api/articoli/{self.aid}/stato', json={'stato': 'REVISIONE'}).json['ok'])
        self.assertEqual(self._stato_live()['testo'], 'FASI DA RIVEDERE')
        r = self.c.put(f'/conto-lavoro/api/articoli/{self.aid}/stato', json={'stato': 'SOSPESO'})
        self.assertEqual(r.status_code, 400)                               # serve il motivo
        r = self.c.put(f'/conto-lavoro/api/articoli/{self.aid}/stato', json={'stato': 'SOSPESO', 'nota': 'prezzi da rivedere'})
        self.assertTrue(r.json['ok'])
        s = self._stato_live()
        self.assertEqual((s['stato'], s['testo'], s['nota']), ('SOSPESO', 'SOSPESO — NON PRODURRE', 'prezzi da rivedere'))
        mag = self.c.get('/conto-lavoro/api/magazzino').json[0]['articoli'][0]['stato_articolo']
        self.assertEqual(mag['stato'], 'SOSPESO')
        self.assertTrue(self.c.put(f'/conto-lavoro/api/articoli/{self.aid}/stato', json={'stato': ''}).json['ok'])
        self.assertIsNone(self._stato_live())
        with self.app.app_context():
            self.assertEqual(clm.ClAudit.query.filter_by(azione='STATO_ARTICOLO').count(), 4)
        for pagina in ('/conto-lavoro/live', '/conto-lavoro/anagrafiche'):
            self.assertEqual(self.c.get(pagina).status_code, 200, pagina)

    def test_ponte_masterwork(self):
        inviati = {}

        def finto_get(url, params=None, timeout=None):
            m = mock.Mock(ok=True)
            m.json.return_value = {'foto_url': '', 'articoli': [{'codice_interno': 'FZ240'}]}
            return m

        def finto_post(url, json=None, headers=None, timeout=None):
            inviati.update(url=url, json=json, headers=headers)
            m = mock.Mock(ok=True)
            m.json.return_value = {'ok': True, 'aggiornati': ['FZ240'], 'non_trovati': []}
            return m
        with mock.patch.object(pp.requests, 'get', side_effect=finto_get), \
                mock.patch.object(pp.requests, 'post', side_effect=finto_post):
            r = self.c.post('/api/masterwork/stato-articolo', json={'codice': 'AS_001693', 'stato': 'SOSPESO'})
        self.assertTrue(r.json['ok'])
        self.assertEqual(r.json['interni'], ['FZ240'])
        self.assertTrue(inviati['url'].endswith('/api/ironproduction/stato_articolo'))
        self.assertEqual(inviati['json'], {'codici': ['FZ240'], 'stato': 'SOSPESO'})
        self.assertEqual(inviati['headers'], {'Authorization': 'Bearer segreto'})
        # codice ancora senza codice interno in MasterWork: messaggio chiaro, niente chiamata
        pp._FOTO_MW_CACHE.clear()
        vuoto = mock.Mock(ok=True); vuoto.json.return_value = {'foto_url': '', 'articoli': []}
        with mock.patch.object(pp.requests, 'get', return_value=vuoto):
            r = self.c.post('/api/masterwork/stato-articolo', json={'codice': 'NUOVO_X', 'stato': 'NUOVO'})
        self.assertFalse(r.json['ok'])
        self.assertTrue(r.json['non_in_masterwork'])


if __name__ == '__main__':
    unittest.main()
