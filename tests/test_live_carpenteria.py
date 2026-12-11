"""LIVE Carpenteria (Mauri e Angelo, 10/12/2026): OP aperti per priorità con l'ultima fase del ciclo,
popup con ciclo, distinta e giacenza."""
import os, unittest
from flask import Flask
from models import (db, CentroCostoWood, CicloLavoroWood, DistintaBaseWood, GiacenzaWood, OrdineProduzione)
from blueprints.produzione_pp import routes as pp

RADICE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TestLiveCarpenteria(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__, template_folder=os.path.join(RADICE, 'templates'))
        self.app.config.update(TESTING=True, SECRET_KEY='t', SQLALCHEMY_DATABASE_URI='sqlite:///:memory:',
                               SQLALCHEMY_TRACK_MODIFICATIONS=False)
        db.init_app(self.app)
        self.app.register_blueprint(pp.pp_bp)
        with self.app.app_context():
            db.create_all(bind_key=None)
            seg, sal, pie = CentroCostoWood(nome='Segatrice'), CentroCostoWood(nome='Saldatura'), CentroCostoWood(nome='Piegatura')
            db.session.add_all([seg, sal, pie]); db.session.flush()
            db.session.add_all([
                CicloLavoroWood(codice='T200', sequenza=1, centro_costo_id=seg.id),
                CicloLavoroWood(codice='T200', sequenza=2, centro_costo_id=sal.id),
                CicloLavoroWood(codice='ARC60', sequenza=1, centro_costo_id=pie.id),
                DistintaBaseWood(codice_padre='T200', codice_figlio='TUBO', quantita=2.0),
                GiacenzaWood(codice='TUBO', quantita=5),
                OrdineProduzione(codice='OP-2', codice_articolo='ARC60', qta_pianificata=10, qta_buona=10, stato='Rilasciato', priorita=2),
                OrdineProduzione(codice='OP-1', codice_articolo='T200', qta_pianificata=10, qta_buona=4, stato='Rilasciato', priorita=1),
                OrdineProduzione(codice='OP-3', codice_articolo='T200', qta_pianificata=1, stato='Chiuso', priorita=1)])
            db.session.commit()
        self.c = self.app.test_client()

    def test_lista_e_dettaglio(self):
        r = self.c.get('/api/carpenteria/live').json
        self.assertEqual([(x['op'], x['ultima_fase'], x['saldo'], x['chiuso']) for x in r],
                         [('OP-1', 'Saldatura', 6, False), ('OP-2', 'Piegatura', 0, True)])   # OP-2 tutto prodotto: chiuso
        d = self.c.get('/api/carpenteria/op/OP-1').json
        self.assertEqual([f['centro'] for f in d['ciclo']], ['Segatrice', 'Saldatura'])
        self.assertEqual([(c['codice'], c['per_saldo'], c['giacenza']) for c in d['distinta']], [('TUBO', 12.0, 5)])
        p = self.c.get('/carpenteria/live?capo=1')
        self.assertEqual(p.status_code, 200)
        self.assertIn(b'LIVE Carpenteria', p.data)
        self.assertNotIn('ip_postazione_live', p.headers.get('Set-Cookie', ''))
        self.assertIn('ip_postazione_live', self.c.get('/carpenteria/live').headers.get('Set-Cookie', ''))


if __name__ == '__main__':
    unittest.main()
