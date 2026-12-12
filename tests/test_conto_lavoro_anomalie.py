"""Conto Lavoro 0005 (Mauri, 28/11/2026): ordine SOSPESO, righe DA REVISIONARE,
anomalie MasterWork risolte con nota. Serve un Postgres locale (CL_TEST_PG_URL)."""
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
class TestAnomalieContoLavoro(unittest.TestCase):
    def setUp(self):
        eng = create_engine(PG_URL)
        with eng.begin() as c:
            c.exec_driver_sql('DROP SCHEMA IF EXISTS conto_lavoro CASCADE')
        eng.dispose()
        migra.applica_su_con_lock(PG_URL, migra.MIGRAZIONI[-1], out=lambda *_: None)
        self.app = Flask(__name__, template_folder=os.path.join(RADICE, 'templates'))
        self.app.config.update(TESTING=True, CL_ENABLED=True, SECRET_KEY='test', MASTERWORK_URL='https://mw.example',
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
            o = clm.ClOrdine(cliente_id=c.id, numero_ordine='293/IS', stato='CONFERMATO')
            db.session.add(o); db.session.flush()
            r = clm.ClOrdineRiga(ordine_id=o.id, n_riga=1, articolo_id=a.id, descrizione='TELAIO', quantita=3)
            db.session.add(r); db.session.commit()
            self.oid, self.rid = o.id, r.id
        self.c = self.app.test_client()
        pp._FOTO_MW_CACHE.clear()
        pp._ANOMALIE_MW_CACHE.update(t=0, dati=None)

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            for e in db.engines.values():
                e.dispose()
        eng = create_engine(PG_URL)
        with eng.begin() as c:
            c.exec_driver_sql('DROP SCHEMA IF EXISTS conto_lavoro CASCADE')
        eng.dispose()

    def test_sospendi_e_riattiva(self):
        r = self.c.put(f'/conto-lavoro/api/ordini/{self.oid}/sospendi', json={'sospeso': True, 'motivo': 'cliente fermo'})
        self.assertTrue(r.json['ok'])
        self.assertEqual(r.json['ordine']['stato'], 'SOSPESO')
        live = self.c.get('/conto-lavoro/api/live').json
        self.assertTrue(live[0]['ordini'][0]['sospeso'])          # resta nel LIVE, marcato sospeso
        r = self.c.put(f'/conto-lavoro/api/ordini/{self.oid}/sospendi', json={'sospeso': False})
        self.assertEqual(r.json['ordine']['stato'], 'CONFERMATO')

    def test_riga_da_revisionare(self):
        r = self.c.put(f'/conto-lavoro/api/ordini/{self.oid}/righe/{self.rid}/revisione',
                       json={'da_revisionare': True, 'nota': 'nuovi tempi'})
        self.assertEqual(r.json['ordine']['righe'][0]['revisione']['nota'], 'nuovi tempi')
        live = self.c.get('/conto-lavoro/api/live').json
        self.assertEqual(live[0]['ordini'][0]['righe'][0]['revisione']['nota'], 'nuovi tempi')
        r = self.c.put(f'/conto-lavoro/api/ordini/{self.oid}/righe/{self.rid}/revisione', json={'da_revisionare': False})
        self.assertIsNone(r.json['ordine']['righe'][0]['revisione'])

    def test_anomalie_da_masterwork_e_risoluzione(self):
        def finto_get(url, params=None, timeout=None):
            m = mock.Mock(ok=True)
            if 'foto_articolo' in url:
                m.json.return_value = {'foto_url': '', 'articoli': [{'codice_interno': 'FZ240'}]}
            else:
                m.json.return_value = [
                    {'id': 7, 'operaio': 'ROSSI MARIO', 'codice_interno': 'FZ240', 'motivo': 'manca un foro',
                     'creato_il': '2026-11-28T09:00:00', 'azione': 'SEGNALAZIONE'},
                    {'id': 8, 'operaio': 'BIANCHI', 'codice_interno': 'S1-SX', 'motivo': 'altro', 'creato_il': None}]
            return m
        with mock.patch.object(pp.requests, 'get', side_effect=finto_get):
            r = self.c.post('/api/masterwork/anomalie', json={'codici': ['AS_001693']})
        self.assertEqual([a['id'] for a in r.json['anomalie']], [7])        # solo quelle dei codici CL
        self.assertEqual(r.json['anomalie'][0]['codici'], ['AS_001693'])
        self.assertEqual(self.c.post('/conto-lavoro/api/anomalie-risolte', json={'mw_id': 7}).status_code, 400)
        r = self.c.post('/conto-lavoro/api/anomalie-risolte',
                        json={'mw_id': 7, 'nota': 'rifatto il foro', 'operaio': 'ROSSI MARIO', 'motivo': 'manca un foro',
                              'codice_interno': 'FZ240', 'segnalata_il': '2026-11-28T09:00:00'})
        self.assertTrue(r.json['ok'])
        risolte = self.c.get('/conto-lavoro/api/anomalie-risolte').json
        self.assertEqual((risolte[0]['mw_id'], risolte[0]['nota_risoluzione']), (7, 'rifatto il foro'))
        self.assertEqual(self.c.post('/conto-lavoro/api/anomalie-risolte',
                                     json={'mw_id': 7, 'nota': 'x'}).status_code, 409)

    def test_anomalie_tempi_operaio_da_masterwork(self):
        """Il tasto «Segnala anomalia tempi» del cellulare entra nel LIVE; le segnalazioni libere no."""
        pp._ANOMALIE_TEMPI_MW_CACHE.update(t=0, dati=None)

        def finto_get(url, params=None, timeout=None):
            m = mock.Mock(ok=True)
            if 'foto_articolo' in url:
                m.json.return_value = {'foto_url': '', 'articoli': [{'codice_interno': 'FZ240'}]}
            else:
                m.json.return_value = [
                    {'id': 3, 'operaio': 'ROSSI MARIO', 'codice_interno': 'FZ240', 'fase': 'SALDATURA',
                     'tempo_previsto_min': 2, 'tempo_reale_min': 3, 'scostamento_pct': 50, 'motivo': 'Pezzo piu difficile',
                     'nota': '', 'creato_il': '2026-11-28T09:00:00', 'letta': False},
                    {'id': 4, 'operaio': 'X', 'codice_interno': 'ALTRO', 'tempo_reale_min': 1, 'letta': False},
                    {'id': 5, 'operaio': 'Y', 'codice_interno': 'FZ240', 'tempo_reale_min': 1, 'letta': True}]
            return m
        with mock.patch.object(pp.requests, 'get', side_effect=finto_get):
            r = self.c.post('/api/masterwork/anomalie-tempi', json={'codici': ['AS_001693']})
        self.assertEqual([a['id'] for a in r.json['anomalie']], [3])        # solo codici CL e non lette
        self.assertEqual(r.json['anomalie'][0]['codici'], ['AS_001693'])
        # la risoluzione usa un id con offset: non collide con le segnalazioni libere (mw_id unico)
        r = self.c.post('/conto-lavoro/api/anomalie-risolte', json={'mw_id': 1000000 + 3, 'nota': 'tempi rivisti'})
        self.assertTrue(r.json['ok'])
        pp._ANOMALIE_TEMPI_MW_CACHE.update(t=0, dati=None)

    def test_prodotta_da_masterwork_ultima_fase(self):
        """Prodotta del LIVE = pezzi dell'ultima fase in MasterWork, contati dalla data dell'ordine."""
        pp._PRODOTTO_MW_CACHE.clear()
        live = self.c.get('/conto-lavoro/api/live').json
        riga = live[0]['ordini'][0]['righe'][0]
        self.assertIn('prodotta_manuale', riga)
        self.assertFalse(riga['prodotta_manuale'])
        self.assertTrue(live[0]['ordini'][0]['data'])            # data dell'ordine per "contare da"
        inviati = {}

        def finto_get(url, params=None, timeout=None):
            m = mock.Mock(ok=True)
            trovato = (params or {}).get('codice') == 'AS_001693'
            m.json.return_value = {'foto_url': '', 'articoli': [{'codice_interno': 'FZ240'}] if trovato else []}
            return m

        def finto_post(url, json=None, timeout=None):
            inviati.update(json['codici'])
            m = mock.Mock(ok=True)
            m.json.return_value = {'FZ240': {'ultima_fase': 'B', 'descrizione_fase': 'SALDATURA', 'pezzi': 42}}
            return m
        with mock.patch.object(pp.requests, 'get', side_effect=finto_get), \
                mock.patch.object(pp.requests, 'post', side_effect=finto_post):
            r = self.c.post('/api/masterwork/prodotto-ultima-fase',
                            json={'codici': {'AS_001693': '2026-10-01', 'SENZA_INTERNO': None}})
        self.assertTrue(r.json['ok'])
        self.assertEqual(inviati, {'FZ240': '2026-10-01'})
        self.assertEqual(r.json['prodotto']['AS_001693']['pezzi'], 42)
        self.assertEqual(r.json['prodotto']['AS_001693']['dettaglio'][0]['fase'], 'SALDATURA')
        self.assertEqual(len(r.json['prodotto']), 1)
        # MasterWork giu': ok=False e nessun dato, il LIVE resta sulla Prodotta degli OP
        pp._PRODOTTO_MW_CACHE.clear()
        with mock.patch.object(pp.requests, 'get', side_effect=finto_get), \
                mock.patch.object(pp.requests, 'post', side_effect=pp.requests.exceptions.ConnectionError()):
            r = self.c.post('/api/masterwork/prodotto-ultima-fase', json={'codici': {'AS_001693': None}})
        self.assertFalse(r.json['ok'])
        self.assertEqual(r.json['prodotto'], {})

    def test_anomalia_segnalata_da_angelo(self):
        with self.app.app_context():
            aid = clm.ClArticoloCliente.query.first().id
        self.assertEqual(self.c.post('/conto-lavoro/api/anomalie-angelo',
                                     json={'articolo_id': aid, 'tipo': 'TEMPO', 'descrizione': ' '}).status_code, 400)
        self.assertEqual(self.c.post('/conto-lavoro/api/anomalie-angelo',            # tipo obbligatorio
                                     json={'articolo_id': aid, 'descrizione': 'x'}).status_code, 400)
        r = self.c.post('/conto-lavoro/api/anomalie-angelo',
                        json={'articolo_id': aid, 'tipo': 'PREZZO', 'descrizione': 'rinegoziare'})
        self.assertEqual(r.json['anomalia']['tipo'], 'PREZZO')
        self.c.post(f"/conto-lavoro/api/anomalie-angelo/{r.json['anomalia']['id']}/risolvi", json={'nota': 'ok'})
        r = self.c.post('/conto-lavoro/api/anomalie-angelo',
                        json={'articolo_id': aid, 'ordine_id': self.oid, 'tipo': 'TEMPO', 'descrizione': 'tempi da rivedere'})
        self.assertTrue(r.json['ok'])
        an = r.json['anomalia']
        self.assertEqual((an['codice'], an['numero_ordine'], an['segnalata_da'], an['cliente']),
                         ('AS_001693', '293/IS', 'Angelo', 'FAZA Srl'))
        self.assertEqual(len(self.c.get('/conto-lavoro/api/anomalie-angelo').json), 1)
        self.assertEqual(self.c.post(f"/conto-lavoro/api/anomalie-angelo/{an['id']}/risolvi", json={}).status_code, 400)
        r = self.c.post(f"/conto-lavoro/api/anomalie-angelo/{an['id']}/risolvi", json={'nota': 'tempi aggiornati'})
        self.assertTrue(r.json['anomalia']['risolta'])
        self.assertEqual(self.c.get('/conto-lavoro/api/anomalie-angelo').json, [])
        self.assertEqual(self.c.get('/conto-lavoro/api/anomalie-angelo?stato=risolte').json[0]['nota_risoluzione'],
                         'tempi aggiornati')

    def test_pagine_si_aprono(self):
        self.app.context_processor(lambda: {'now': '', 'kanban_gruppi': [], 'macchine_monitor': [], 'sidebar_gruppi': []})
        for url in ('/conto-lavoro/anomalie', '/conto-lavoro/anagrafiche', '/conto-lavoro/ordini', '/conto-lavoro/live?capo=1',
                    '/conto-lavoro/', '/conto-lavoro/trattative-prezzi'):
            self.assertEqual(self.c.get(url).status_code, 200, url)
        # Trattative prezzi: solo la sezione PREZZO (Mauri, 12/12/2026)
        self.assertIn(b"const MODO = 'PREZZO'", self.c.get('/conto-lavoro/trattative-prezzi').data)
        self.assertIn(b"const MODO = 'TEMPO'", self.c.get('/conto-lavoro/anomalie').data)
        self.assertIn(b'pallino-PREZZO', self.c.get('/conto-lavoro/').data)
        self.assertEqual(self.c.get('/conto-lavoro/magazzino').status_code, 302)    # uniti
        self.assertEqual(self.c.get('/conto-lavoro/riepilogo').status_code, 302)

    def test_solo_angelo_inserisce_codici_a_mano(self):
        with self.app.app_context():
            cid = clm.ClCliente.query.first().id
        corpo = {'cliente_id': cid, 'codice': 'URGENTE-1', 'descrizione': 'pezzo urgente', 'udm': 'PZ'}
        self.assertEqual(self.c.post('/conto-lavoro/api/articoli', json=corpo).status_code, 403)
        r = self.c.post(f'/conto-lavoro/api/ordini/{self.oid}/righe', json={'codice': 'NUOVO-X', 'quantita': 2,
                                                                             'descrizione': 'x'})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.c.post('/conto-lavoro/api/angelo/accesso', json={'pin': '1'}).status_code, 503)  # PIN non impostato
        self.app.config['CL_PIN_ANGELO'] = '2468'
        self.assertEqual(self.c.post('/conto-lavoro/api/angelo/accesso', json={'pin': '1'}).status_code, 403)
        self.assertTrue(self.c.post('/conto-lavoro/api/angelo/accesso', json={'pin': '2468'}).json['ok'])
        self.assertTrue(self.c.get('/conto-lavoro/api/angelo').json['attivo'])
        self.assertTrue(self.c.post('/conto-lavoro/api/articoli', json=corpo).json['ok'])
        self.c.post('/conto-lavoro/api/angelo/esci')
        self.assertEqual(self.c.post('/conto-lavoro/api/articoli', json={**corpo, 'codice': 'URGENTE-2'}).status_code, 403)

    def test_postazione_live_bloccata(self):
        c = self.app.test_client()
        r = c.get('/conto-lavoro/live')                       # il dispositivo diventa postazione LIVE
        self.assertIn('ip_postazione_live=1', r.headers.get('Set-Cookie', ''))
        html = {'Accept': 'text/html'}
        for url in ('/conto-lavoro/', '/conto-lavoro/ordini', '/conto-lavoro/anagrafiche', '/launchpad',
                    '/conto-lavoro/live?capo=1&x=../ordini'):
            r = c.get(url, headers=html)
            if url.startswith('/conto-lavoro/live'):
                self.assertEqual(r.status_code, 200)
            else:
                self.assertEqual((r.status_code, r.headers.get('Location')), (302, '/conto-lavoro/live'), url)
        self.assertEqual(c.get('/conto-lavoro/api/live').status_code, 200)
        self.assertEqual(c.get('/conto-lavoro/api/ordini').status_code, 403)
        self.assertEqual(c.post('/conto-lavoro/api/anomalie-angelo', json={}).status_code, 403)
        self.app.config['CL_PIN_ANGELO'] = '2468'
        self.assertEqual(c.post('/conto-lavoro/live/sblocca', data={'pin': '1'}).status_code, 200)   # PIN errato
        r = c.post('/conto-lavoro/live/sblocca', data={'pin': '2468'})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(c.get('/conto-lavoro/ordini', headers=html).status_code, 200)   # sbloccato
        # Angelo: col PIN il suo browser va dovunque anche se era stato segnato come postazione
        ang = self.app.test_client()
        ang.get('/conto-lavoro/live')
        self.assertEqual(ang.get('/conto-lavoro/ordini', headers=html).status_code, 302)
        self.assertTrue(ang.post('/conto-lavoro/api/angelo/accesso', json={'pin': '2468'}).json['ok'])
        self.assertEqual(ang.get('/conto-lavoro/ordini', headers=html).status_code, 200)
        r = ang.get('/conto-lavoro/live')                         # riaprendo il LIVE non si blocca piu'
        self.assertIn('ip_postazione_live=;', r.headers.get('Set-Cookie', ''))
        self.assertEqual(ang.get('/conto-lavoro/anagrafiche', headers=html).status_code, 200)
        capo = self.app.test_client()
        r = capo.get('/conto-lavoro/live?capo=1')                # il capo non viene bloccato
        self.assertNotIn('ip_postazione_live', r.headers.get('Set-Cookie', ''))


    # Mauri, 05/12/2026: un'anomalia inserita per errore la elimina Angelo con il PIN.
    def test_elimina_anomalia_angelo_con_pin(self):
        with self.app.app_context():
            aid = clm.ClArticoloCliente.query.first().id
        an = self.c.post('/conto-lavoro/api/anomalie-angelo',
                         json={'articolo_id': aid, 'tipo': 'TEMPO', 'descrizione': 'ciao'}).json['anomalia']
        url = f"/conto-lavoro/api/anomalie-angelo/{an['id']}/elimina"
        self.assertEqual(self.c.post(url, json={}).status_code, 403)
        self.assertEqual(self.c.post(url, json={'pin': '9999'}).status_code, 403)
        self.assertEqual(len(self.c.get('/conto-lavoro/api/anomalie-angelo').json), 1)
        with mock.patch.dict(os.environ, {'CL_PIN_ANGELO': ''}):
            self.assertTrue(self.c.post(url, json={'pin': '1234'}).json['ok'])     # predefinito
        self.assertEqual(self.c.get('/conto-lavoro/api/anomalie-angelo?stato=tutte').json, [])
        with self.app.app_context():
            self.assertEqual(clm.ClAudit.query.filter_by(azione='ANOMALIA_ELIMINATA').count(), 1)

    def test_pin_di_railway_vince(self):
        with self.app.app_context():
            aid = clm.ClArticoloCliente.query.first().id
        an = self.c.post('/conto-lavoro/api/anomalie-angelo',
                         json={'articolo_id': aid, 'tipo': 'PREZZO', 'descrizione': 'x'}).json['anomalia']
        url = f"/conto-lavoro/api/anomalie-angelo/{an['id']}/elimina"
        with mock.patch.dict(os.environ, {'CL_PIN_ANGELO': '4321'}):
            self.assertEqual(self.c.post(url, json={'pin': '1234'}).status_code, 403)
            self.assertTrue(self.c.post(url, json={'pin': '4321'}).json['ok'])

    def test_elimina_anomalia_tempi_operaio(self):
        url = '/conto-lavoro/api/anomalie-risolte/elimina'
        corpo = {'mw_id': 1000007, 'operaio': 'ANGELO MIERLA', 'motivo': 'Nuove fasi', 'codice_interno': 'FC128'}
        with mock.patch.dict(os.environ, {'CL_PIN_ANGELO': ''}):
            self.assertEqual(self.c.post(url, json={**corpo, 'pin': '0000'}).status_code, 403)
            self.assertTrue(self.c.post(url, json={**corpo, 'pin': '1234'}).json['ok'])
            self.assertEqual(self.c.post(url, json={**corpo, 'pin': '1234'}).status_code, 409)
        riga = self.c.get('/conto-lavoro/api/anomalie-risolte').json[0]
        self.assertEqual((riga['mw_id'], riga['eliminata']), (1000007, True))


    # Mauri, 05/12/2026: popup LIVE — movimenti (carichi di produzione con operatore, scarichi DDT) e disegni.
    def test_movimenti_articolo(self):
        from datetime import datetime as dt, date
        from models import OrdineProduzione, EventoConsuntivoPP
        with self.app.app_context():
            aid = clm.ClArticoloCliente.query.first().id
            db.session.add(OrdineProduzione(codice='OP-1', codice_articolo='AS_001693', qta_pianificata=3))
            db.session.add(EventoConsuntivoPP(event_id='e1', op_code='OP-1', fase='SALDATURA', operatore='BOYKO VASYL',
                                              timestamp_evento=dt(2026, 12, 3, 10, 0), pezzi_buoni=2))
            db.session.add(EventoConsuntivoPP(event_id='e2', op_code='OP-1', fase='SALDATURA',
                                              timestamp_evento=dt(2026, 12, 3, 11, 0), pezzi_buoni=0))
            doc = clm.ClTwDocumento(tipo='DDT', numero='512', anno=2026, data_documento=date(2026, 12, 4),
                                    cliente_id=clm.ClCliente.query.first().id)
            doc.righe.append(clm.ClTwRiga(codice='AS_001693', numero_ordine_rif='293/IS', quantita=1))
            doc.righe.append(clm.ClTwRiga(codice='ALTRO', quantita=9))
            db.session.add(doc)
            db.session.commit()
        d = self.c.get(f'/conto-lavoro/api/articoli/{aid}/movimenti').json
        self.assertEqual([(c['operatore'], c['pezzi_buoni']) for c in d['carichi']], [('BOYKO VASYL', 2)])
        self.assertEqual([(x['ddt'], x['ordine'], x['quantita']) for x in d['scarichi']], [('512', '293/IS', 1.0)])
        self.assertEqual((d['tot_carichi'], d['tot_scarichi']), (2, 1.0))

    def test_disegni_articolo(self):
        import io as _io
        with self.app.app_context():
            aid = clm.ClArticoloCliente.query.first().id
        url = f'/conto-lavoro/api/articoli/{aid}/disegni'
        file = lambda: {'file': (_io.BytesIO(b'%PDF-1.4 disegno'), 'tavola 1.pdf', 'application/pdf')}
        self.assertEqual(self.c.post(url, data=file(), content_type='multipart/form-data').status_code, 403)
        self.app.config['CL_PIN_ANGELO'] = '2468'
        self.c.post('/conto-lavoro/api/angelo/accesso', json={'pin': '2468'})
        r = self.c.post(url, data=file(), content_type='multipart/form-data').json
        self.assertEqual(len(r['caricati']), 1)
        self.assertFalse(self.c.post(url, data=file(), content_type='multipart/form-data').json['ok'])   # gia' caricato
        lista = self.c.get(url).json
        self.assertEqual([x['nome_file'] for x in lista], ['tavola 1.pdf'])
        f = self.c.get(f"/conto-lavoro/api/disegni/{lista[0]['id']}")
        self.assertEqual((f.data, f.mimetype), (b'%PDF-1.4 disegno', 'application/pdf'))
        self.assertIn('inline', f.headers['Content-Disposition'])
        self.assertEqual(self.c.get('/conto-lavoro/api/magazzino').json[0]['articoli'][0]['n_disegni'], 1)
        self.assertTrue(self.c.delete(f"/conto-lavoro/api/disegni/{lista[0]['id']}").json['ok'])
        self.assertEqual(self.c.get(url).json, [])


if __name__ == '__main__':
    unittest.main()
