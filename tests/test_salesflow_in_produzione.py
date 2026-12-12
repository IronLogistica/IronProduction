"""MASTER SALESFLOW: il popup chiede a IronProduction se il codice è in produzione (12/12/2026)."""
import os, unittest
from flask import Flask
from models import db, OrdineProduzione
from blueprints.kpi.routes import kpi_bp

RADICE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TestSalesflowInProduzione(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__, template_folder=os.path.join(RADICE, 'templates'))
        self.app.config.update(TESTING=True, SECRET_KEY='t', SQLALCHEMY_DATABASE_URI='sqlite:///:memory:',
                               SQLALCHEMY_TRACK_MODIFICATIONS=False)
        db.init_app(self.app)
        self.app.register_blueprint(kpi_bp)
        self.c = self.app.test_client()
        with self.app.app_context():
            db.create_all(bind_key=None)
            db.session.add(OrdineProduzione(codice='OP-SF-1', codice_articolo='TR-SF-200', qta_pianificata=50, qta_buona=20, stato='Rilasciato'))
            db.session.add(OrdineProduzione(codice='OP-SF-2', codice_articolo='TR-SF-200', qta_pianificata=10, qta_buona=10, stato='Tecnicamente completato'))
            db.session.commit()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all(bind_key=None)

    def test_codice_in_produzione(self):
        r = self.c.get('/api/salesflow/in-produzione?codice=tr-sf-200').get_json()
        self.assertTrue(r['in_produzione'])
        self.assertEqual([o['op_codice'] for o in r['ordini']], ['OP-SF-1'])
        self.assertEqual(r['ordini'][0]['qta_da_fare'], 30)
        self.assertFalse(self.c.get('/api/salesflow/in-produzione?codice=NIENTE').get_json()['in_produzione'])

    def test_cruscotto_solo_codice(self):
        self.assertIn(b'KPI_SOLO_CODICE', self.c.get('/kpi/embed?codice=TR-SF-200').data)


if __name__ == '__main__':
    unittest.main()
