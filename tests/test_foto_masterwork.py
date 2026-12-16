"""Il LIVE del Conto Lavoro mostra la foto dell'articolo presa da MasterWork (anagrafica_articoli.foto_url)."""
import unittest
from unittest import mock

from flask import Flask

from models import db, MappaCodiceMasterWork
from blueprints.produzione_pp import routes as pp


class TestFotoMasterWork(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.app.config.update(TESTING=True, SQLALCHEMY_DATABASE_URI='sqlite:///:memory:',
                               SQLALCHEMY_TRACK_MODIFICATIONS=False, MASTERWORK_URL='https://mw.example')
        db.init_app(self.app)
        self.app.register_blueprint(pp.pp_bp)
        with self.app.app_context():
            db.create_all(bind_key=None)
            db.session.add(MappaCodiceMasterWork(codice_ironproduction='STELLA-SX', codice_masterwork='S1-SX'))
            db.session.commit()
        pp._FOTO_MW_CACHE.clear()

    def _risposta(self, url, params=None, timeout=None):
        r = mock.Mock(ok=True)
        cod = (params or {}).get('codice') or url.rsplit('/', 1)[-1]
        r.json.return_value = {'foto_url': 'https://xyz.supabase.co/foto/s1sx.jpg' if cod == 'S1-SX' else ''}
        if cod in ('AS_001693', 'S1-SX') and 'foto_articolo' in url:
            r.json.return_value['articoli'] = [{'codice_interno': 'FZ240' if cod == 'AS_001693' else 'S1-SX',
                                                'codice_esterno': cod}]
        return r

    def test_codice_tradotto_con_la_mappa(self):
        with mock.patch.object(pp.requests, 'get', side_effect=self._risposta):
            r = self.app.test_client().get('/api/masterwork/foto/STELLA-SX')
        self.assertEqual(r.status_code, 302)
        self.assertEqual(r.headers['Location'], 'https://xyz.supabase.co/foto/s1sx.jpg')

    def test_senza_foto_404(self):
        with mock.patch.object(pp.requests, 'get', side_effect=self._risposta):
            self.assertEqual(self.app.test_client().get('/api/masterwork/foto/NIENTE').status_code, 404)

    def test_codici_interni_da_masterwork(self):
        with mock.patch.object(pp.requests, 'get', side_effect=self._risposta):
            r = self.app.test_client().post('/api/masterwork/codici-interni',
                                            json={'codici': ['AS_001693', 'STELLA-SX', 'NIENTE']})
        self.assertEqual(r.json, {'AS_001693': 'FZ240', 'STELLA-SX': 'S1-SX', 'NIENTE': ''})

    def test_tempi_standard_per_fase(self):
        def finto(url, params=None, timeout=None):
            if url.endswith('/api/analytics/articoli'):
                m = mock.Mock(ok=True)
                m.json.return_value = [
                    {'codice_interno': 'FZ240', 'fase': '20 SALDATURA', 'descrizione_fase': 'Saldatura', 'tempo_stimato': 12.5},
                    {'codice_interno': 'FZ240', 'fase': '10 TAGLIO', 'descrizione_fase': 'Taglio', 'tempo_stimato': 3},
                    {'codice_interno': 'ALTRO', 'fase': '10', 'tempo_stimato': 9}]
                return m
            if url.endswith('/api/analytics/lavori'):            # produzioni reali (Mauri, 09/12/2026)
                m = mock.Mock(ok=True)
                m.json.return_value = [
                    {'codice_interno': 'FZ240', 'fase': '20 SALDATURA', 'durata_minuti': 100, 'pezzi_fatti': 6},
                    {'codice_interno': 'fz240', 'fase': '20 saldatura', 'durata_minuti': 50, 'pezzi_fatti': 4},
                    {'codice_interno': 'FZ240', 'fase': '20 SALDATURA', 'durata_minuti': 30, 'pezzi_fatti': 0}]
                return m
            return self._risposta(url, params, timeout)
        pp._TEMPI_MW_CACHE.update(t=0, dati=None)
        pp._TEMPI_REALI_MW_CACHE.update(t=0, dati=None)
        with mock.patch.object(pp.requests, 'get', side_effect=finto):
            r = self.app.test_client().get('/api/masterwork/tempi-standard/AS_001693')
        self.assertEqual([f['fase'] for f in r.json['fasi']], ['10 TAGLIO', '20 SALDATURA'])
        self.assertEqual(r.json['totale_minuti'], 15.5)
        self.assertEqual([(f['minuti_reali'], f['n_lavori']) for f in r.json['fasi']], [(None, 0), (15.0, 2)])
        self.assertEqual((r.json['totale_reale'], r.json['totale_standard_con_reale'], r.json['reale_parziale']), (15.0, 12.5, True))
        # piu' codici in una volta, per il totale ore/gg uomo del cliente nel LIVE (Mauri, 05/12/2026)
        with mock.patch.object(pp.requests, 'get', side_effect=finto):
            r = self.app.test_client().post('/api/masterwork/tempi-standard', json={'codici': ['AS_001693', 'NIENTE']})
        self.assertEqual(r.json, {'ok': True, 'minuti': {'AS_001693': 15.5, 'NIENTE': None}})


    def test_dichiarazioni_ultima_fase(self):
        """Carichi del popup Movimenti del LIVE: le dichiarazioni dell'ultima fase da MasterWork (05/12/2026)."""
        def finto_post(url, json=None, timeout=None):
            m = mock.Mock(ok=True)
            m.json.return_value = {'FZ240': {'ultima_fase': 'C', 'descrizione_fase': 'SALDATURA', 'dichiarazioni': [
                {'id': 1, 'data': '2026-12-01', 'operaio': 'BOYKO VASYL', 'pezzi': 4},
                {'id': 2, 'data': '2026-12-03', 'operaio': 'IGOR', 'pezzi': 6}]}}
            self.assertEqual(json, {'codici': ['FZ240']})
            return m
        with mock.patch.object(pp.requests, 'get', side_effect=self._risposta), \
             mock.patch.object(pp.requests, 'post', side_effect=finto_post):
            r = self.app.test_client().post('/api/masterwork/dichiarazioni-ultima-fase', json={'codice': 'AS_001693'})
        self.assertTrue(r.json['ok'])
        self.assertEqual([(d['data'], d['operaio'], d['pezzi'], d['fase']) for d in r.json['dichiarazioni']],
                         [('2026-12-03', 'IGOR', 6, 'SALDATURA'), ('2026-12-01', 'BOYKO VASYL', 4, 'SALDATURA')])


    def test_in_produzione(self):
        """Codici IN CORSO in MasterWork per il LIVE Conto Lavoro (07/12/2026), da /live_squadre/dati."""
        pp._IN_PRODUZIONE_MW_CACHE.update(t=0, dati=None)
        def finto_get(url, timeout=None, **k):
            self.assertTrue(url.endswith('/live_squadre/dati'))
            m = mock.Mock(ok=True)
            m.json.return_value = {'gruppi': [
                {'nome': 'FEMAC SRL', 'cards': [{'nome': 'BOYKO VASYL', 'lavori': [
                    {'codice': 'fc128', 'fase': 'B', 'descrizione': 'SALDATURA', 'dalle': '08:10', 'minuti': 75}]}]},
                {'nome': 'DA ASSEGNARE LAVORO', 'cards': [{'nome': 'IGOR', 'lavori': []}]}]}
            return m
        with mock.patch.object(pp.requests, 'get', side_effect=finto_get):
            r = self.app.test_client().get('/api/masterwork/in-produzione')
        self.assertEqual(r.json, {'ok': True, 'lavori': [{'codice': 'FC128', 'operaio': 'BOYKO VASYL', 'fase': 'B',
                                                          'descrizione': 'SALDATURA', 'dalle': '08:10', 'minuti': 75}]})


    def test_fasi_prodotto(self):
        """LIVE Carpenteria: fasi MasterWork del codice con i pezzi fatti da una data (Angelo, 10/12/2026)."""
        def finto(url, params=None, timeout=None):
            m = mock.Mock(ok=True)
            if url.endswith('/api/analytics/articoli'):
                m.json.return_value = [{'codice_interno': 'FZ240', 'fase': 'B', 'descrizione_fase': 'RETRO 2', 'tempo_stimato': 5},
                                       {'codice_interno': 'FZ240', 'fase': 'A', 'descrizione_fase': 'RETRO', 'tempo_stimato': 4}]
                return m
            if url.endswith('/api/analytics/lavori'):
                m.json.return_value = [{'codice_interno': 'FZ240', 'fase': 'A', 'giorno': '2026-12-01', 'pezzi_fatti': 7, 'durata_minuti': 30},
                                       {'codice_interno': 'FZ240', 'fase': 'A', 'giorno': '2026-11-01', 'pezzi_fatti': 50, 'durata_minuti': 30},
                                       {'codice_interno': 'FZ240', 'fase': 'B', 'giorno': '2026-12-02', 'pezzi_fatti': 3, 'durata_minuti': 30}]
                return m
            return self._risposta(url, params, timeout)
        pp._TEMPI_MW_CACHE.update(t=0, dati=None)
        pp._TEMPI_REALI_MW_CACHE.update(t=0, dati=None)
        with mock.patch.object(pp.requests, 'get', side_effect=finto):
            r = self.app.test_client().post('/api/masterwork/fasi-prodotto', json={'codici': {'AS_001693': '2026-11-15'}})
        self.assertEqual([(f['fase'], f['descrizione'], f['pezzi']) for f in r.json['fasi']['AS_001693']],
                         [('A', 'RETRO', 7), ('B', 'RETRO 2', 3)])


if __name__ == '__main__':
    unittest.main()


class FaseDisattivataTest(unittest.TestCase):
    """Fase disattivata da Angelo in MasterWork (attivo=0): fuori dai tempi e dal fabbisogno ore (16/12/2026)."""

    def test_fase_disattivata_non_conta(self):
        self.assertFalse(pp._fase_attiva({'attivo': 0}))
        self.assertFalse(pp._fase_attiva({'attivo': '0'}))
        self.assertTrue(pp._fase_attiva({'attivo': 1}))
        self.assertTrue(pp._fase_attiva({}))                     # MasterWork vecchio senza il campo: attiva
        dati = [{'codice_interno': '456', 'fase': 'A', 'tempo_stimato': 15, 'attivo': 0},
                {'codice_interno': '456', 'fase': 'F', 'tempo_stimato': 10, 'attivo': 1}]
        self.assertEqual([a['fase'] for a in pp._solo_fasi_attive(dati)], ['F'])
