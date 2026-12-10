"""Reintegro scarti coerente con la Dichiarazione Produzione (Mauri, 10/12/2026): TPD32L3440 alla
Segatrice compariva tra i reintegri ma "Dichiara →" non trovava l'ordine sul centro."""
import os, sys, unittest
from unittest import mock
from flask import Flask, jsonify
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from blueprints.produzione_pp import routes as pp


class TestReintegroSoloDichiarabili(unittest.TestCase):
    def test_filtra_e_limita(self):
        app = Flask(__name__)
        righe = [{'centro_id': 3, 'op_code': 'OP-1', 'componente': 'TPD32L3440', 'da_rifare': 1, 'saldo_ordine': 1},
                 {'centro_id': 3, 'op_code': 'OP-2', 'componente': None, 'da_rifare': 6, 'saldo_ordine': 6},
                 {'centro_id': 4, 'op_code': 'OP-3', 'componente': 'X', 'da_rifare': 2, 'saldo_ordine': 2}]
        dichiarabili = {3: [{'codice': 'OP-2', 'componenti': [{'componente': None, 'saldo': 4}]}], 4: []}
        with app.app_context(), mock.patch.object(pp, 'api_dichiarazione_op_aperti',
                                                  side_effect=lambda cid: jsonify(dichiarabili[cid])):
            esito = pp._solo_reintegri_dichiarabili(righe)
        self.assertEqual([(r['op_code'], r['da_rifare'], r['saldo_ordine']) for r in esito], [('OP-2', 4, 4)])


if __name__ == '__main__':
    unittest.main()
