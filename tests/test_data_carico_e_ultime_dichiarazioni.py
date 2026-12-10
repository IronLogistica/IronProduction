"""Mauri, 10/12/2026: (1) data di carico scelta in Dichiarazione Produzione (una saldatura di 3 giorni fa
caricata oggi deve avere la sua data, su dichiarazione e movimenti di magazzino); (2) ultime dichiarazioni
di tutti i centri tranne Saldatura per il Totem Alessandro."""
import unittest
from datetime import datetime, timedelta

from flask import Flask, g

from models import (db, CentroCostoWood, CicloLavoroWood, DistintaBaseWood, GiacenzaWood, MovimentoGiacenzaWood,
                    WipFaseWood, OrdineProduzione, EventoConsuntivoPP)
from blueprints.produzione_pp import routes as pp
from blueprints.magazzino.routes import _registra_movimento_giacenza


class TestDataCarico(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = Flask(__name__, template_folder='../templates')
        cls.app.config.update(TESTING=True, SQLALCHEMY_DATABASE_URI='sqlite:///:memory:',
                              SQLALCHEMY_TRACK_MODIFICATIONS=False)
        db.init_app(cls.app)
        cls.app.register_blueprint(pp.pp_bp)
        with cls.app.app_context():
            db.create_all(bind_key=None)

    def test_data_di_carico(self):
        oggi = datetime.utcnow().date()
        ts, err = pp._data_di_carico('')
        self.assertIsNone(err)
        ts, err = pp._data_di_carico((oggi - timedelta(days=3)).isoformat())
        self.assertEqual((ts.date(), err), (oggi - timedelta(days=3), None))
        self.assertIn('futuro', pp._data_di_carico((oggi + timedelta(days=1)).isoformat())[1])
        self.assertIn('60', pp._data_di_carico((oggi - timedelta(days=90)).isoformat())[1])
        self.assertIn('non valida', pp._data_di_carico('ieri')[1])

    def test_movimento_prende_la_data_della_richiesta(self):
        tre_giorni_fa = datetime.utcnow() - timedelta(days=3)
        with self.app.test_request_context():
            g.data_movimenti = tre_giorni_fa
            _registra_movimento_giacenza('XX1', 5, 'carico_produzione')
            g.data_movimenti = None
            _registra_movimento_giacenza('XX1', -1, 'scarico_produzione')
            db.session.commit()
            m = MovimentoGiacenzaWood.query.filter_by(codice='XX1').order_by(MovimentoGiacenzaWood.id).all()
            self.assertEqual(m[0].creato_il, tre_giorni_fa)
            self.assertEqual(m[1].creato_il.date(), datetime.utcnow().date())

    def test_ultime_dichiarazioni_senza_saldatura(self):
        with self.app.app_context():
            db.session.add(OrdineProduzione(codice='OP-9', codice_articolo='ZT', qta_pianificata=10, stato='Rilasciato', priorita=1))
            for i, fase in enumerate(['Segatrice', 'Saldatura Frontale', 'Curvatubi']):
                db.session.add(EventoConsuntivoPP(event_id=f'u{i}', op_code='OP-9', fase=fase, pezzi_buoni=i + 1,
                                                  timestamp_evento=datetime.utcnow(), approvato_direzione=True,
                                                  componente=None if i else 'Z01', operatore='ALE'))
            db.session.commit()
        r = self.app.test_client().get('/api/dichiarazione-produzione/ultime').json
        self.assertEqual(sorted(x['centro'] for x in r), ['Curvatubi', 'Segatrice'])
        self.assertEqual({x['centro']: x['codice'] for x in r}, {'Curvatubi': 'ZT', 'Segatrice': 'Z01'})


if __name__ == '__main__':
    unittest.main()
