"""Conto lavoro: flag SALDATURA / STELLE per codice (migrazione 0009) e separazione nel LIVE."""
import os
import unittest

from flask import Flask

from models import db
from blueprints.conto_lavoro.routes import cl_bp
from blueprints.conto_lavoro.models import (ClArticoloCliente, ClAudit, ClCliente, ClOrdine, ClOrdineRiga,
                                            ClSchemaVersion)

RADICE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TestLavorazione(unittest.TestCase):
    def _app(self, versione):
        app = Flask(__name__, template_folder=os.path.join(RADICE, 'templates'))
        app.config.update(TESTING=True, SECRET_KEY='x', CL_ENABLED=True, CL_PIN_ANGELO='9999',
                          SQLALCHEMY_DATABASE_URI='sqlite:///:memory:',
                          SQLALCHEMY_BINDS={'conto_lavoro': 'sqlite:///:memory:'},
                          SQLALCHEMY_TRACK_MODIFICATIONS=False)
        db.init_app(app)
        app.register_blueprint(cl_bp)
        ctx = app.app_context(); ctx.push()
        self.addCleanup(ctx.pop)
        self.addCleanup(db.session.remove)
        db.create_all(bind_key=None); db.create_all(bind_key='conto_lavoro')
        db.session.add(ClSchemaVersion(versione=versione, descrizione='test'))
        cli = ClCliente(ragione_sociale='Enoagricola Rossi Srl'); db.session.add(cli); db.session.flush()
        o = ClOrdine(cliente_id=cli.id, numero_ordine='368/IS', stato='CONFERMATO'); db.session.add(o); db.session.flush()
        self.art = {}
        for i, cod in enumerate(['CARCASSA-1', 'STELLA-DX']):
            a = ClArticoloCliente(cliente_id=cli.id, codice=cod, descrizione=cod, udm='PZ')
            db.session.add(a); db.session.flush()
            db.session.add(ClOrdineRiga(ordine_id=o.id, n_riga=i + 1, articolo_id=a.id, descrizione=cod, quantita=10))
            self.art[cod] = a.id
        db.session.commit()
        return app.test_client()

    def _live(self, c):
        righe = {}
        for g in c.get('/conto-lavoro/api/live').get_json():
            for o in g['ordini']:
                for r in o['righe']:
                    righe[r['codice']] = r['lavorazione']
        return righe

    def test_default_saldatura_e_flag_stelle(self):
        c = self._app(9)
        self.assertEqual(self._live(c), {'CARCASSA-1': 'SALDATURA', 'STELLA-DX': 'SALDATURA'})
        r = c.put(f"/conto-lavoro/api/articoli/{self.art['STELLA-DX']}/lavorazione", json={'tipo': 'stelle'})
        self.assertEqual((r.status_code, r.get_json()['tipo']), (200, 'STELLE'))
        self.assertEqual(self._live(c), {'CARCASSA-1': 'SALDATURA', 'STELLA-DX': 'STELLE'})
        mag = {a['codice']: a['lavorazione'] for g in c.get('/conto-lavoro/api/magazzino').get_json() for a in g['articoli']}
        self.assertEqual(mag, {'CARCASSA-1': 'SALDATURA', 'STELLA-DX': 'STELLE'})
        # si puo' tornare indietro, e l'audit registra il cambio
        c.put(f"/conto-lavoro/api/articoli/{self.art['STELLA-DX']}/lavorazione", json={'tipo': 'SALDATURA'})
        self.assertEqual(self._live(c)['STELLA-DX'], 'SALDATURA')
        self.assertEqual(ClAudit.query.filter_by(azione='LAVORAZIONE_ARTICOLO').count(), 2)

    def test_tipo_non_valido_e_articolo_inesistente(self):
        c = self._app(9)
        r = c.put(f"/conto-lavoro/api/articoli/{self.art['STELLA-DX']}/lavorazione", json={'tipo': 'VERNICIATURA'})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(c.put('/conto-lavoro/api/articoli/9999/lavorazione', json={'tipo': 'STELLE'}).status_code, 404)

    def test_senza_migrazione_0009_tutto_saldatura_e_flag_bloccato(self):
        c = self._app(8)
        self.assertEqual(set(self._live(c).values()), {'SALDATURA'})
        r = c.put(f"/conto-lavoro/api/articoli/{self.art['STELLA-DX']}/lavorazione", json={'tipo': 'STELLE'})
        self.assertEqual(r.status_code, 503)
        self.assertIn('0009', r.get_json()['error'])


if __name__ == '__main__':
    unittest.main()
