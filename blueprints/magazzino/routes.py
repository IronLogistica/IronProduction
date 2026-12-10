from flask import Blueprint, render_template, jsonify, request, redirect, current_app
from datetime import datetime, date
import json
import os
import io
import pandas as pd
from sqlalchemy.exc import IntegrityError
from sqlalchemy import text
import contextvars
from contextlib import contextmanager
from masterlogistic_client import ottieni_scheda_kanban, MasterLogisticError, _kanban_stock_grezzo
from models import (_ordine_impegno, chiave_rilascio, db, SostituzioneMaterialeOP, AggiuntaMaterialeOP, ArticoloML, DistintaBaseML, DistintaBaseWood, Commessa, RigaCommessa,
                    CentroCostoWood, CicloLavoroWood, ArticoloApprovvigionamento,
                    TIPI_APPROVVIGIONAMENTO, GiacenzaWood, MovimentoGiacenzaWood, OrdineProduzione,
                    ImpostazioneCostoWood, CostoStandardWood, VarianzaProduzioneWood,
                    CostoPianificatoCentroWood, DRIVER_ATTIVITA_WOOD, VOCI_COSTO_PIANIFICATO_WOOD,
                    CostoStandardVersioneWood, LegameCostoStandardOrdineWood,
                    CostoStandardVersioneDettaglioWood, CostoStandardVersioneFaseWood,
                    MatriceWood, RulloWood, ContromatriceWood, LunghezzaBarraWood, SchedaLavorazioneWood,
                    DescrizioneCodiceWood,
                    ScortaMinimaWood, OrdineAcquistoWood, RigaOrdineAcquistoWood, LavorazioneTerzista,
                    EventoConsuntivoPP, RettificaGrezzoIW, CodicePadreManuale, AuditPP, log,
                    KanbanProdotto, kanban_per_codice, MappaCodiceMasterWork, ParametriLavorazioneWood, CategoriaAcquistoConfig,
                    GruppoInventarioWood, SottogruppoInventarioWood, CodiceInventarioWood,
                    ScartoFornitoreWood, VarianzaMaterialeWood, WipFaseWood)

magazzino_bp = Blueprint('magazzino', __name__)

STATI_CHIUSI_COMMESSA = {"COMPLETATA", "SPEDITA", "ANNULLATA"}


@magazzino_bp.route('/magazzino')
def index():
    return render_template('magazzino/index.html', active='magazzino')


# ── Scheda magazzino: più informazioni e rettifiche correggibili (richiesta Pierantonio, 03/11/2026) ──
TIPI_RETTIFICA_CORREGGIBILI = ('rettifica_inventario', 'carico_manuale', 'scarico_manuale')
MINUTI_RIUSO_RETTIFICA = 30   # un secondo conteggio entro mezz'ora corregge il primo invece di aggiungere righe


def _fornitori_dei_movimenti(movimenti):
    """{riferimento: fornitore} per i carichi da acquisto: il riferimento del movimento è il file del DDT."""
    from models import DDTCaricoWood
    nomi = {m.riferimento for m in movimenti if m.tipo == 'carico_acquisto' and m.riferimento}
    if not nomi:
        return {}
    return {d.filename: (d.fornitore or '').strip()
            for d in DDTCaricoWood.query.filter(DDTCaricoWood.filename.in_(nomi)).all()}


def _registra_rettifica(codice, nuova_quantita, tipo, note):
    """Porta la giacenza di un codice a 'nuova_quantita'. Se l'ULTIMO movimento di quel codice è una
    rettifica dello stesso tipo fatta da meno di MINUTI_RIUSO_RETTIFICA minuti (es. inventario rifatto
    perché si era scritto un numero sbagliato) la corregge invece di aggiungere una riga nuova.
    Ritorna 'nuova' | 'corretta' | 'annullata' | None (niente da fare)."""
    codice = (codice or '').strip().upper()
    g = GiacenzaWood.query.get(codice)
    attuale = (g.quantita if g else 0) or 0
    delta = nuova_quantita - attuale
    if delta == 0:
        return None
    ultimo = (MovimentoGiacenzaWood.query.filter_by(codice=codice)
              .order_by(MovimentoGiacenzaWood.creato_il.desc(), MovimentoGiacenzaWood.id.desc()).first())
    tipi_simili = TIPI_RETTIFICA_CORREGGIBILI[1:] if tipo in TIPI_RETTIFICA_CORREGGIBILI[1:] else (tipo,)
    if (ultimo and ultimo.tipo in tipi_simili and ultimo.creato_il
            and (datetime.utcnow() - ultimo.creato_il).total_seconds() < MINUTI_RIUSO_RETTIFICA * 60):
        prima_della_rettifica = attuale - ultimo.quantita
        ultimo.quantita = nuova_quantita - prima_della_rettifica
        g.quantita = nuova_quantita
        g.aggiornato_il = datetime.utcnow()
        if ultimo.quantita == 0:
            db.session.delete(ultimo)
            return 'annullata'
        if tipo != 'rettifica_inventario':
            ultimo.tipo = 'carico_manuale' if ultimo.quantita > 0 else 'scarico_manuale'
        ultimo.note = (f'{note} — da {prima_della_rettifica:g} a {nuova_quantita:g}'
                       f' (corretta alle {datetime.now().strftime("%H:%M")})')[:300]
        return 'corretta'
    if tipo != 'rettifica_inventario':
        tipo = 'carico_manuale' if delta > 0 else 'scarico_manuale'
    _registra_movimento_giacenza(codice, delta, tipo, note=f'{note} — da {attuale:g} a {nuova_quantita:g}'[:300])
    return 'nuova'


def _movimenti_json(codice, limite=50):
    """Ultimi movimenti (dal più recente) con fornitore e saldo dopo ciascun movimento."""
    codice = (codice or '').strip().upper()
    movimenti = (MovimentoGiacenzaWood.query.filter_by(codice=codice)
                 .order_by(MovimentoGiacenzaWood.creato_il.desc(), MovimentoGiacenzaWood.id.desc()).limit(limite).all())
    fornitori = _fornitori_dei_movimenti(movimenti)
    g = GiacenzaWood.query.get(codice)
    saldo = (g.quantita if g else 0) or 0
    righe = []
    for m in movimenti:
        righe.append({'id': m.id, 'tipo': m.tipo, 'quantita': m.quantita, 'riferimento': m.riferimento or '',
                      'note': m.note or '', 'fornitore': fornitori.get(m.riferimento, ''),
                      'saldo_dopo': round(saldo, 4), 'correggibile': m.tipo in TIPI_RETTIFICA_CORREGGIBILI,
                      'creato_il': m.creato_il.strftime('%d/%m/%Y %H:%M') if m.creato_il else ''})
        saldo -= m.quantita
    return righe


@magazzino_bp.route('/scheda-magazzino')
def pagina_scheda_magazzino():
    """
    Scheda di Magazzino per articolo — stessa struttura del ledger già in
    uso in Zucchetti (data, causale, documento, carichi, scarichi, saldo
    progressivo): ogni riga di MovimentoGiacenzaWood per il codice
    scelto, in ordine cronologico, con saldo che si accumula riga per
    riga a partire dal saldo di apertura del periodo — non un nuovo
    registro, una VISTA su dati già tutti presenti (i movimenti sono
    registrati da tempo, semplicemente non esisteva ancora un modo di
    vederli in fila per un singolo articolo).
    """
    codice = (request.args.get('codice') or '').strip()
    da_data = (request.args.get('da_data') or '').strip()
    a_data = (request.args.get('a_data') or '').strip()
    righe_out = []
    saldo_apertura = 0.0
    totale_carichi = 0.0
    totale_scarichi = 0.0

    if codice:
        query_base = MovimentoGiacenzaWood.query.filter_by(codice=codice)

        # Saldo di apertura: somma di TUTTI i movimenti PRIMA di "da_data"
        # (se specificata) — così il saldo progressivo parte dal punto
        # giusto, non da zero, esattamente come "Saldo al gg/mm/aaaa" di
        # Zucchetti.
        if da_data:
            try:
                da_data_dt = datetime.strptime(da_data, '%Y-%m-%d')
                saldo_apertura = (db.session.query(db.func.coalesce(db.func.sum(MovimentoGiacenzaWood.quantita), 0.0))
                                  .filter(MovimentoGiacenzaWood.codice == codice,
                                          MovimentoGiacenzaWood.creato_il < da_data_dt).scalar()) or 0.0
                query_base = query_base.filter(MovimentoGiacenzaWood.creato_il >= da_data_dt)
            except ValueError:
                pass
        if a_data:
            try:
                a_data_dt = datetime.strptime(a_data, '%Y-%m-%d')
                a_data_dt = a_data_dt.replace(hour=23, minute=59, second=59)
                query_base = query_base.filter(MovimentoGiacenzaWood.creato_il <= a_data_dt)
            except ValueError:
                pass

        movimenti = query_base.order_by(MovimentoGiacenzaWood.creato_il, MovimentoGiacenzaWood.id).all()
        fornitori = _fornitori_dei_movimenti(movimenti)
        saldo_prog = saldo_apertura
        for m in movimenti:
            carico = m.quantita if m.quantita > 0 else 0
            scarico = -m.quantita if m.quantita < 0 else 0
            saldo_prog += m.quantita
            totale_carichi += carico
            totale_scarichi += scarico
            righe_out.append({
                'id': m.id, 'data': m.creato_il.strftime('%d/%m/%Y') if m.creato_il else '',
                'ora': m.creato_il.strftime('%H:%M') if m.creato_il else '',
                'causale': m.tipo, 'riferimento': m.riferimento or '', 'note': m.note or '',
                'fornitore': fornitori.get(m.riferimento, ''),
                'correggibile': m.tipo in TIPI_RETTIFICA_CORREGGIBILI,
                'carico': carico, 'scarico': scarico, 'saldo_progressivo': round(saldo_prog, 4),
                'costo_unitario': m.costo_unitario, 'valore': m.valore,
            })

    articolo_descr = DescrizioneCodiceWood.query.get(codice) if codice else None
    return render_template('magazzino/scheda_magazzino.html', active='scheda_magazzino',
                            codice=codice, da_data=da_data, a_data=a_data,
                            descrizione=(articolo_descr.descrizione if articolo_descr else ''),
                            righe=righe_out, saldo_apertura=round(saldo_apertura, 4),
                            saldo_finale=round(saldo_apertura + totale_carichi - totale_scarichi, 4),
                            totale_carichi=round(totale_carichi, 4), totale_scarichi=round(totale_scarichi, 4))


@magazzino_bp.route('/varianza-materiale')
def pagina_varianza_materiale():
    """
    Registrazione della varianza di IMPIEGO materiale — quando chi ha
    tagliato/lavorato SA che il consumo reale è stato superiore allo
    standard calcolato dalla distinta (es. ha contato le barre
    fisicamente usate ed erano di più) può dichiararlo qui: il sistema
    NON tocca lo scarico già fatto (resta lo standard, è la base del
    costo di produzione) — registra SOLO l'eccedenza come varianza di
    costo del venduto per materiale (vedi VarianzaMaterialeWood).

    Se la quantità reale dichiarata è uguale o inferiore allo standard,
    nessuna varianza viene creata — questo strumento serve a
    intercettare SOLO i casi di consumo maggiore del previsto.
    """
    op_code = (request.args.get('op') or '').strip()
    codice_materiale = (request.args.get('materiale') or '').strip()
    qta_standard = None
    o = None
    if op_code and codice_materiale:
        o = OrdineProduzione.query.filter_by(codice=op_code).first()
        if o:
            qta_standard = (db.session.query(db.func.coalesce(db.func.sum(-MovimentoGiacenzaWood.quantita), 0.0))
                             .filter(MovimentoGiacenzaWood.riferimento == op_code,
                                     MovimentoGiacenzaWood.tipo == 'scarico_produzione',
                                     MovimentoGiacenzaWood.codice == codice_materiale).scalar()) or 0.0

    varianze_recenti = VarianzaMaterialeWood.query.order_by(VarianzaMaterialeWood.creato_il.desc()).limit(30).all()
    return render_template('magazzino/varianza_materiale.html', active='varianza_materiale',
                            op_code=op_code, codice_materiale=codice_materiale, o=o,
                            qta_standard=round(qta_standard, 4) if qta_standard is not None else None,
                            varianze_recenti=varianze_recenti)


@magazzino_bp.post('/api/varianza-materiale/registra')
def api_registra_varianza_materiale():
    d = request.get_json(force=True)
    op_code = (d.get('op_code') or '').strip()
    codice_materiale = (d.get('codice_materiale') or '').strip()
    dichiarato_da = (d.get('dichiarato_da') or '').strip()
    note = (d.get('note') or '').strip()
    if not op_code or not codice_materiale:
        return jsonify(ok=False, error='OP e codice materiale sono obbligatori'), 400
    try:
        qta_reale = float(d.get('qta_reale'))
    except (TypeError, ValueError):
        return jsonify(ok=False, error='Quantità reale non valida'), 400
    if qta_reale < 0:
        return jsonify(ok=False, error='La quantità non può essere negativa'), 400

    o = OrdineProduzione.query.filter_by(codice=op_code).first()
    if not o:
        return jsonify(ok=False, error='Ordine di produzione non trovato'), 404

    qta_standard = (db.session.query(db.func.coalesce(db.func.sum(-MovimentoGiacenzaWood.quantita), 0.0))
                    .filter(MovimentoGiacenzaWood.riferimento == op_code,
                            MovimentoGiacenzaWood.tipo == 'scarico_produzione',
                            MovimentoGiacenzaWood.codice == codice_materiale).scalar()) or 0.0

    differenza_eccedente = max(0.0, qta_reale - qta_standard)
    if differenza_eccedente <= 0:
        return jsonify(ok=True, registrata=False,
                        messaggio=f'Quantità reale ({qta_reale}) non supera lo standard già scaricato ({qta_standard}) — nessuna varianza da registrare.')

    try:
        costo_unit = _calcola_costo_standard(codice_materiale)['costo_totale']
    except Exception:
        costo_unit = None

    v = VarianzaMaterialeWood(
        op_code=op_code, codice_articolo=o.codice_articolo, codice_materiale=codice_materiale,
        qta_standard=round(qta_standard, 4), qta_reale=qta_reale, differenza_eccedente=round(differenza_eccedente, 4),
        costo_unitario=costo_unit, varianza_costo_venduto=(differenza_eccedente * costo_unit) if costo_unit is not None else None,
        dichiarato_da=dichiarato_da, note=note,
    )
    db.session.add(v)
    db.session.commit()
    log(f"Varianza materiale registrata: OP {op_code} — {codice_materiale} — eccedenza {differenza_eccedente}")
    return jsonify(ok=True, registrata=True, differenza_eccedente=round(differenza_eccedente, 4),
                   varianza_costo_venduto=v.varianza_costo_venduto)


@magazzino_bp.route('/centri-costo-wood')
def pagina_centri_costo():
    return render_template('centri_costo_wood.html', active='centri_costo')


@magazzino_bp.route('/giacenza-wood')
def pagina_giacenza():
    return render_template('giacenza_wood.html', active='giacenza_wood')


@magazzino_bp.route('/costo-standard-wood')
def pagina_costo_standard():
    return render_template('costo_standard_wood.html', active='costo_standard')


# ══════════════════════════════════════════════════════════════════════════════
#  Nessuna anagrafica locale: si legge in tempo reale la tabella 'articoli'
#  di MasterLogistic tramite il bind Postgres 'masterlogistic' (stesso
#  progetto Railway, DB separato — vedi config.py e models.ArticoloML).
#  Sola lettura: nessuna route qui crea/modifica/elimina articoli.
# ══════════════════════════════════════════════════════════════════════════════
@magazzino_bp.route('/api/materiali')
def api_lista():
    try:
        articoli = ArticoloML.query.order_by(ArticoloML.sku).all()
    except Exception as e:
        return jsonify({
            'errore': True,
            'messaggio': f'Connessione al database di MasterLogistic non disponibile ({e})',
        }), 503

    return jsonify([{
        'codice':         a.sku,
        'codice_esterno': a.codice_esterno,
        'descrizione':    a.descrizione,
        'stock':          a.stock or 0,
        'ordinati':       a.ordinati or 0,
        'incoming':       a.incoming or 0,
        'scorta_min':     a.scorta_minima or 0,
        'fornitore':      a.fornitore,
        'ordine_n':       a.ordine_n,
        'stato':          a.stato,
    } for a in articoli])


# ══════════════════════════════════════════════════════════════════════════════
#  CLASSIFICAZIONE APPROVVIGIONAMENTO — locale e separata dal Kanban
# ══════════════════════════════════════════════════════════════════════════════
@magazzino_bp.route('/api/articoli/<path:codice>/approvvigionamento', methods=['GET', 'PUT'])
def api_approvvigionamento_articolo(codice):
    codice = codice.strip()
    if not codice:
        return jsonify({'ok': False, 'error': 'Codice articolo obbligatorio'}), 400
    record = ArticoloApprovvigionamento.query.filter_by(codice=codice).first()
    if request.method == 'GET':
        return jsonify({
            'ok': True, 'codice': codice,
            'tipo_approvvigionamento': record.tipo_approvvigionamento if record else 'DA_CLASSIFICARE',
            'lead_time_fornitura_giorni': record.lead_time_fornitura_giorni if record else None,
            'costo_acquisto_standard': record.costo_acquisto_standard if record else 0,
            'unita_misura': record.unita_misura if record else '',
        })
    try:
        d = request.get_json(force=True)
        tipo = d.get('tipo_approvvigionamento', 'DA_CLASSIFICARE')
        if tipo not in TIPI_APPROVVIGIONAMENTO:
            return jsonify({'ok': False, 'error': 'Tipo di approvvigionamento non valido'}), 400
        if record is None:
            record = ArticoloApprovvigionamento(codice=codice)
            db.session.add(record)
        record.tipo_approvvigionamento = tipo
        valore = d.get('lead_time_fornitura_giorni')
        record.lead_time_fornitura_giorni = float(valore) if valore not in (None, '') else None
        if 'costo_acquisto_standard' in d:
            costo = d.get('costo_acquisto_standard')
            record.costo_acquisto_standard = float(costo) if costo not in (None, '') else 0
        if 'unita_misura' in d:
            record.unita_misura = (d.get('unita_misura') or '').strip().upper()[:20]
        record.aggiornato_il = datetime.utcnow()
        db.session.commit()
        return jsonify({'ok': True, 'codice': codice,
                        'tipo_approvvigionamento': record.tipo_approvvigionamento,
                        'lead_time_fornitura_giorni': record.lead_time_fornitura_giorni,
                        'costo_acquisto_standard': record.costo_acquisto_standard,
                        'unita_misura': record.unita_misura})
    except (TypeError, ValueError):
        db.session.rollback()
        return jsonify({'ok': False, 'error': 'Lead time non valido'}), 400
    except Exception as e:
        db.session.rollback()
        return jsonify({'ok': False, 'error': str(e)}), 500


# ══════════════════════════════════════════════════════════════════════════════
#  DISTINTA BASE (BOM) — anch'essa letta in sola lettura da MasterLogistic
#  (tabella distinta_base, bind 'masterlogistic' — vedi models.DistintaBaseML).
#  Esplosione ricorsiva multilivello con protezione anti-ciclo e profondità
#  massima; nessuna scrittura, MasterLogistic resta l'unica fonte di verità.
# ══════════════════════════════════════════════════════════════════════════════
def _esplodi_bom(codice, qta=1.0, _visitati=None, _profondita=0, _max_profondita=12):
    if _visitati is None:
        _visitati = set()
    if codice in _visitati or _profondita >= _max_profondita:
        return []
    _visitati = _visitati | {codice}

    righe = DistintaBaseML.query.filter_by(codice_padre=codice).order_by(DistintaBaseML.livello).all()
    componenti = []
    for r in righe:
        art = ArticoloML.query.filter_by(sku=r.codice_figlio).first()
        qta_totale = (r.quantita or 1.0) * qta
        componenti.append({
            'codice':            r.codice_figlio,
            'descrizione':       art.descrizione if art else '',
            'quantita_unitaria': r.quantita,
            'quantita_totale':   round(qta_totale, 3),
            'stock':             art.stock if art else None,
            'fornitore':         art.fornitore if art else None,
            'note':              r.note or '',
            'figli':             _esplodi_bom(r.codice_figlio, qta_totale, _visitati, _profondita + 1, _max_profondita),
        })
    return componenti


def _raccogli_approvvigionamenti(codici):
    """Restituisce le classificazioni locali per gli SKU richiesti, in una sola query."""
    records = ArticoloApprovvigionamento.query.filter(
        ArticoloApprovvigionamento.codice.in_(codici)
    ).all() if codici else []
    return {r.codice: {
        'tipo_approvvigionamento': r.tipo_approvvigionamento,
        'lead_time_fornitura_giorni': r.lead_time_fornitura_giorni,
    } for r in records}


def _applica_approvvigionamenti(componenti, approvv_map):
    for c in componenti:
        c['approvvigionamento'] = approvv_map.get(c['codice'], {
            'tipo_approvvigionamento': 'DA_CLASSIFICARE',
            'lead_time_fornitura_giorni': None,
        })
        _applica_approvvigionamenti(c.get('figli', []), approvv_map)


@magazzino_bp.route('/api/distinta_base/<codice>')
def api_distinta_base(codice):
    try:
        art = ArticoloML.query.filter_by(sku=codice).first()
        componenti = _esplodi_bom(codice)
        codici = {codice}
        _raccogli_codici_bom(componenti, codici)
        approvv_map = _raccogli_approvvigionamenti(codici)
        _applica_approvvigionamenti(componenti, approvv_map)
    except Exception as e:
        return jsonify({
            'errore': True,
            'messaggio': f'Connessione al database di MasterLogistic non disponibile ({e})',
        }), 503

    return jsonify({
        'codice':      codice,
        'descrizione': art.descrizione if art else '',
        'trovato':     art is not None,
        'ha_bom':      len(componenti) > 0,
        'approvvigionamento': approvv_map.get(codice, {
            'tipo_approvvigionamento': 'DA_CLASSIFICARE',
            'lead_time_fornitura_giorni': None,
        }),
        'componenti':  componenti,
    })


# ══════════════════════════════════════════════════════════════════════════════
#  DISTINTA BASE IRON WOOD — copia LOCALE (tabella distinta_base_wood, nel
#  database di IronProduction, vedi models.DistintaBaseWood). A differenza
#  della sezione sopra, qui si legge E si scrive: MasterLogistic non c'entra,
#  gli articoli/stock restano quelli condivisi (ArticoloML), ma le righe di
#  distinta sono gestite qui per non toccare mai la tabella di MasterLogistic.
# ══════════════════════════════════════════════════════════════════════════════
# ── Sostituzione materiale per commessa (13/10/2026) ────────────────────────
# Mentre si esplode la distinta di UN OP, _righe_bom_attive_wood sostituisce i
# materiali indicati per quell'OP (SostituzioneMaterialeOP). Fuori da questo
# contesto la distinta base resta quella vera, per tutti.
_SOSTITUZIONI_CTX = contextvars.ContextVar('sostituzioni_materiale_op', default=None)


def sostituzioni_per_op(op_id):
    """{(codice_padre, materiale_originale): SostituzioneMaterialeOP} attive per l'OP."""
    if not op_id:
        return {}
    try:
        righe = SostituzioneMaterialeOP.query.filter_by(op_id=op_id, revocata_il=None).all()
    except Exception:
        db.session.rollback()   # tabella non ancora creata (primo deploy): nessuna sostituzione
        return {}
    return {(r.codice_padre, r.materiale_originale): r for r in righe}


# ── Componente aggiunto per commessa (20/11/2026) ───────────────────────────
# Stesso meccanismo: dentro sostituzioni_attive(o) _righe_bom_attive_wood
# AGGIUNGE alle righe del padre i componenti in piu' indicati per quell'OP
# (AggiuntaMaterialeOP) — impegnati, scaricati alla dichiarazione del padre,
# nell'Ordine di Lavoro e nei costi. Fuori da questo contesto, niente.
_AGGIUNTE_CTX = contextvars.ContextVar('aggiunte_materiale_op', default=None)


def aggiunte_per_op(op_id):
    """{codice_padre: [AggiuntaMaterialeOP]} attive per l'OP."""
    if not op_id:
        return {}
    try:
        righe = AggiuntaMaterialeOP.query.filter_by(op_id=op_id, revocata_il=None).order_by(AggiuntaMaterialeOP.id).all()
    except Exception:
        db.session.rollback()   # tabella non ancora creata (primo deploy): nessuna aggiunta
        return {}
    out = {}
    for r in righe:
        out.setdefault(r.codice_padre, []).append(r)
    return out


@contextmanager
def sostituzioni_attive(o):
    """Applica le sostituzioni materiale E i componenti aggiunti dell'OP 'o' a
    tutte le letture di distinta fatte dentro il blocco 'with'. Annidabile;
    con o=None non fa nulla."""
    op_id = getattr(o, 'id', None)
    token = _SOSTITUZIONI_CTX.set(sostituzioni_per_op(op_id) or None)
    token_agg = _AGGIUNTE_CTX.set(aggiunte_per_op(op_id) or None)
    try:
        yield
    finally:
        _AGGIUNTE_CTX.reset(token_agg)
        _SOSTITUZIONI_CTX.reset(token)


class _RigaBomAggiunta:
    """Riga di distinta 'virtuale' per un componente aggiunto solo a questo OP
    (AggiuntaMaterialeOP): si comporta come una riga normale di
    distinta_base_wood, senza alternative, non contestuale. Non esiste nel
    database della distinta: id negativo per non confondersi con le righe vere."""
    gruppo_alternativa = None
    preferita = True
    pezzi_per_barra = None
    sviluppo = None
    contestuale = False
    data_flag_contestuale = None
    livello = 1
    materiale_originale = None
    sostituzione = None

    def __init__(self, agg):
        self.aggiunta = agg
        self.id = -agg.id
        self.codice_padre = agg.codice_padre
        self.codice_figlio = agg.codice_figlio
        self.quantita = agg.quantita
        self.note = f'Aggiunto solo per questa commessa: {agg.motivo}'
        self.creato_il = agg.creato_il


class _RigaBomSostituita:
    """Copia in sola lettura di una riga di distinta con il materiale sostituito
    (l'oggetto ORM originale non viene MAI modificato)."""
    def __init__(self, riga, sost):
        self._riga = riga
        self.codice_figlio = sost.materiale_sostitutivo
        self.materiale_originale = riga.codice_figlio
        self.sostituzione = sost

    def __getattr__(self, nome):
        return getattr(self._riga, nome)


def _righe_bom_attive_wood(codice_padre, query=None, mappa=None):
    """
    Righe di distinta_base_wood da usare per un dato codice_padre in TUTTE le
    esplosioni di default (albero BOM, fabbisogno/netting, costo standard):
    - righe senza gruppo_alternativa → sempre incluse (comportamento invariato);
    - righe con lo stesso gruppo_alternativa → mutuamente esclusive, si tiene
      SOLO quella con preferita=True (se per errore ce ne fosse più di una
      preferita nello stesso gruppo, si tiene la prima per id, per determinismo).
    Il parametro 'query' opzionale permette di riusare una query già filtrata
    (es. con order_by) invece di ripartire da DistintaBaseWood.query.
    Il parametro 'mappa' opzionale (vedi _carica_mappa_distinta_base_wood) evita
    del tutto la query: usa un dict {codice_padre: [righe]} già in memoria —
    indispensabile quando questa funzione viene chiamata molte volte di
    seguito (esplosione di più OP), altrimenti ogni nodo dell'albero costa
    una query separata e con distinte larghe/profonde diventa lentissimo.
    """
    if mappa is not None:
        righe = mappa.get(codice_padre, [])
    else:
        righe = (query if query is not None
                 else DistintaBaseWood.query.filter_by(codice_padre=codice_padre)).all()
    per_gruppo = {}
    risultato = []
    for r in righe:
        if not r.gruppo_alternativa:
            risultato.append(r)
            continue
        scelta_attuale = per_gruppo.get(r.gruppo_alternativa)
        if scelta_attuale is None or (r.preferita and not scelta_attuale.preferita) or \
           (r.preferita == scelta_attuale.preferita and r.id < scelta_attuale.id):
            per_gruppo[r.gruppo_alternativa] = r
    risultato.extend(per_gruppo.values())
    sost = _SOSTITUZIONI_CTX.get()
    if sost:
        risultato = [_RigaBomSostituita(r, sost[(r.codice_padre, r.codice_figlio)])
                     if (r.codice_padre, r.codice_figlio) in sost else r for r in risultato]
    aggiunte = _AGGIUNTE_CTX.get()
    if aggiunte and codice_padre in aggiunte:
        risultato = risultato + [_RigaBomAggiunta(a) for a in aggiunte[codice_padre]]
    return risultato


def _carica_mappa_distinta_base_wood():
    """
    Carica TUTTA la distinta_base_wood in un solo colpo, raggruppata per
    codice_padre: {codice_padre: [righe]}. Da passare a _righe_bom_attive_wood/
    _esplodi_componenti_op quando si devono esplodere le distinte di MOLTI
    OP nella stessa richiesta (Monitor Macchina, Lista Lavoro) — una singola
    query invece di una per ogni nodo di ogni albero, che con distinte reali
    (non solo 4-5 componenti come nei test) può voler dire centinaia di
    query sequenziali e tempi di risposta di decine di secondi.
    """
    mappa = {}
    for r in DistintaBaseWood.query.all():
        mappa.setdefault(r.codice_padre, []).append(r)
    return mappa


def _contestuale_attivo_per_op(rb, o):
    """
    Vero se il flag 'contestuale' di QUESTA riga di distinta si applica
    davvero a QUESTO ordine di produzione. Un OP già aperto PRIMA che il
    flag venisse attivato, e non ancora completamente evaso, resta sul
    comportamento storico (figlio con proprio Ordine di Lavoro/scarico
    separato) finché Angelo non lo autorizza esplicitamente — non si vuole
    cambiare le regole a metà di un ordine già parzialmente lavorato con la
    logica vecchia. Un OP creato DOPO il flag, o già completamente evaso,
    usa subito il nuovo comportamento senza bisogno di autorizzazione.
    """
    if not rb.contestuale:
        return False
    if rb.data_flag_contestuale is None:
        return True  # dato storico senza data registrata: considera sempre attivo
    if getattr(o, 'contestuale_autorizzato_da_angelo', False):
        return True
    pianificata = o.qta_pianificata or 0
    if pianificata > 0 and (o.qta_buona or 0) >= pianificata:
        return True  # OP già completamente evaso: nulla "in corso" da proteggere
    creato_dopo_flag = (o.creato_il is not None) and (o.creato_il >= rb.data_flag_contestuale)
    return creato_dopo_flag


def _esplodi_componenti_op(o, _max_profondita=15, mappa_distinta=None):
    """
    Ritorna un nodo per OGNI codice della distinta base di o.codice_articolo
    — l'articolo stesso (moltiplicatore 1) più TUTTI i suoi componenti a
    qualunque livello, ciascuno con il moltiplicatore di quantità cumulato
    dalla radice — usando solo l'alternativa attiva per gruppo (vedi
    _righe_bom_attive_wood).

    Un codice riusato in PIÙ PUNTI dell'albero (es. TR2006 componente sia
    di TR2006L sia di TR2005-Z, stesso pezzo di ferro richiesto in due
    punti distinti e indipendenti) compare una SOLA riga nel risultato, ma
    con la SOMMA dei moltiplicatori di tutte le volte in cui viene
    incontrato — BUG REALE CORRETTO QUI: prima veniva tenuto solo il primo
    punto in cui il codice compariva, ignorando silenziosamente ogni altro
    punto in cui lo stesso codice serve ancora, sottostimando il vero
    fabbisogno di materiale (e di conseguenza lo scarico magazzino, i
    "Necessari" nella Dichiarazione Produzione, il Reintegro Scarti, ecc. —
    tutti calcolano a partire da qui).

    La protezione anti-ciclo resta, ma guarda solo il PERCORSO CORRENTE
    della ricorsione (antenati veri, A che contiene B che contiene di nuovo
    A) — non "ogni codice mai visto in tutto l'albero", che è la
    distinzione sbagliata: un codice riusato in due rami SIBLING (non uno
    dentro l'altro) non è affatto un ciclo, è semplicemente materiale
    condiviso, e va contato per intero in entrambi i punti.

    I figli 'contestuali' attivi per questo OP (vedi _contestuale_attivo_per_op
    — isole one-piece-flow, es. FRONTE/RETRO saldati con il padre nello
    stesso istante) NON compaiono come proprio nodo: nascono e si consumano
    nello stesso momento del padre, nessun operatore li dichiara da soli,
    quindi non devono generare un proprio Ordine di Lavoro/riga di Lista
    Lavoro/voce sul Monitor Macchina. Si continua comunque a esplodere sotto
    di loro: i LORO componenti reali (materie prime, semilavorati con una
    fase a monte davvero dichiarata a parte) restano visibili normalmente.

    Condivisa da Monitor Macchina e Lista Tagli (vive qui, non in un blueprint
    specifico, per evitare import circolari fra monitor e produzione_pp).
    'mappa_distinta' opzionale (vedi _carica_mappa_distinta_base_wood): se
    fornita, esplode SENZA query aggiuntive — indispensabile quando la si
    chiama per molti OP di seguito nella stessa richiesta.
    """
    moltiplicatori = {o.codice_articolo: 1.0}
    ordine_comparsa = [o.codice_articolo]

    def walk(codice, moltiplicatore, profondita, antenati):
        if profondita > _max_profondita:
            return
        for r in _righe_bom_attive_wood(codice, mappa=mappa_distinta):
            if r.codice_figlio in antenati:
                continue  # VERO ciclo: questo codice è già un suo stesso antenato nel percorso attuale
            m = moltiplicatore * (r.quantita or 1.0)
            contestuale = _contestuale_attivo_per_op(r, o)
            if not contestuale:
                if r.codice_figlio not in moltiplicatori:
                    moltiplicatori[r.codice_figlio] = 0.0
                    ordine_comparsa.append(r.codice_figlio)
                moltiplicatori[r.codice_figlio] += m
            walk(r.codice_figlio, m, profondita + 1, antenati | {r.codice_figlio})

    with sostituzioni_attive(o):
        walk(o.codice_articolo, 1.0, 0, {o.codice_articolo})
    return [{'codice': c, 'moltiplicatore': moltiplicatori[c]} for c in ordine_comparsa]


def _esplodi_bom_wood(codice, qta=1.0, _visitati=None, _profondita=0, _max_profondita=12):
    """
    Costruisce l'albero grezzo dalla sola distinta_base_wood locale (nessuna
    query remota qui dentro — vedi _arricchisci_bom_wood per descrizioni/cicli,
    fatte in blocco DOPO aver costruito l'intero albero, non riga per riga).
    'livello_effettivo' = profondità reale nell'albero rispetto al codice
    padre esploso (1 = Sottogruppo 1° livello, 2 = Sottogruppo 2° livello...),
    calcolato qui — NON il campo 'livello' grezzo inserito a mano nell'import,
    che è solo un dato di riga e può non corrispondere alla vera profondità.
    """
    if _visitati is None:
        _visitati = set()
    if codice in _visitati or _profondita >= _max_profondita:
        return []
    _visitati = _visitati | {codice}

    righe = _righe_bom_attive_wood(
        codice, query=DistintaBaseWood.query.filter_by(codice_padre=codice).order_by(DistintaBaseWood.livello))
    componenti = []
    for r in righe:
        qta_totale = (r.quantita or 1.0) * qta
        componenti.append({
            'id':                r.id,
            'codice':            r.codice_figlio,
            'descrizione':       '',
            'quantita_unitaria': r.quantita,
            'quantita_totale':   round(qta_totale, 3),
            'stock':             None,
            'fornitore':         None,
            'note':              r.note or '',
            'livello_effettivo': _profondita + 1,
            'contestuale':       bool(r.contestuale),
            'cicli_lavoro':      [],
            'figli':             _esplodi_bom_wood(r.codice_figlio, qta_totale, _visitati, _profondita + 1, _max_profondita),
        })
    return componenti


def _raccogli_codici_bom(componenti, acc):
    for c in componenti:
        acc.add(c['codice'])
        _raccogli_codici_bom(c.get('figli', []), acc)


def _arricchisci_bom_wood(componenti, descr_map, fasi_map, approvv_map):
    for c in componenti:
        info = descr_map.get(c['codice'])
        if info:
            c['descrizione'] = info['descrizione']
            c['stock']       = info['stock']
            c['fornitore']   = info['fornitore']
        c['cicli_lavoro'] = fasi_map.get(c['codice'], [])
        c['approvvigionamento'] = approvv_map.get(c['codice'], {
            'tipo_approvvigionamento': 'DA_CLASSIFICARE',
            'lead_time_fornitura_giorni': None,
        })
        _arricchisci_bom_wood(c.get('figli', []), descr_map, fasi_map, approvv_map)


@magazzino_bp.route('/api/distinta_base_wood/<codice>')
def api_distinta_base_wood(codice):
    componenti = _esplodi_bom_wood(codice)

    tutti_codici = {codice}
    _raccogli_codici_bom(componenti, tutti_codici)

    descr_map = {}
    try:
        for a in ArticoloML.query.filter(ArticoloML.sku.in_(tutti_codici)).all():
            descr_map[a.sku] = {'descrizione': a.descrizione, 'stock': a.stock, 'fornitore': a.fornitore}
    except Exception:
        db.session.rollback()

    # Riserva locale (da caricamento massivo Zucchetti, colonna DESCOM) per i
    # codici che ArticoloML non conosce ancora — mai in sovrascrittura.
    codici_senza_descr = tutti_codici - set(descr_map.keys())
    if codici_senza_descr:
        for d in DescrizioneCodiceWood.query.filter(DescrizioneCodiceWood.codice.in_(codici_senza_descr)).all():
            if d.descrizione:
                descr_map[d.codice] = {'descrizione': d.descrizione, 'stock': None, 'fornitore': None}

    fasi_map = {}
    for f in (CicloLavoroWood.query.filter(CicloLavoroWood.codice.in_(tutti_codici))
              .order_by(CicloLavoroWood.codice, CicloLavoroWood.sequenza).all()):
        fasi_map.setdefault(f.codice, []).append({
            'sequenza':             f.sequenza,
            'centro_costo_nome':    f.centro_costo.nome if f.centro_costo else '',
            'centro_costo_esterno': f.centro_costo.esterno if f.centro_costo else False,
            'produttivita_oraria':  f.produttivita_oraria,
        })

    approvv_map = _raccogli_approvvigionamenti(tutti_codici)
    _arricchisci_bom_wood(componenti, descr_map, fasi_map, approvv_map)

    info_root = descr_map.get(codice)
    return jsonify({
        'codice':       codice,
        'descrizione':  info_root['descrizione'] if info_root else '',
        'trovato':      info_root is not None,
        'ha_bom':       len(componenti) > 0,
        'cicli_lavoro': fasi_map.get(codice, []),
        'approvvigionamento': approvv_map.get(codice, {
            'tipo_approvvigionamento': 'DA_CLASSIFICARE',
            'lead_time_fornitura_giorni': None,
        }),
        'componenti':   componenti,
    })


@magazzino_bp.route('/api/distinta_base_wood', methods=['GET'])
def api_lista_distinta_wood():
    """
    Restituisce le righe della distinta base Iron Wood per la tabella di
    gestione. Con un import massivo la tabella può avere migliaia di righe:
    per non bloccare il browser (fetch enorme + migliaia di <tr> nel DOM),
    di default ne restituisce al massimo LIMITE_DEFAULT, più recenti prima,
    e richiede una ricerca (?q=) per vedere righe specifiche.
    """
    LIMITE_DEFAULT = 200
    q = (request.args.get('q') or '').strip()
    query = DistintaBaseWood.query
    totale = query.count()
    if q:
        pattern = f'%{q}%'
        query = query.filter(
            db.or_(DistintaBaseWood.codice_padre.ilike(pattern),
                   DistintaBaseWood.codice_figlio.ilike(pattern))
        )
    righe = query.order_by(DistintaBaseWood.id.desc()).limit(LIMITE_DEFAULT).all()
    return jsonify({
        'righe': [{
            'id':            r.id,
            'codice_padre':  r.codice_padre,
            'codice_figlio': r.codice_figlio,
            'quantita':      r.quantita,
            'livello':       r.livello,
            'note':          r.note or '',
            'gruppo_alternativa': r.gruppo_alternativa or '',
            'preferita':          bool(r.preferita) if r.gruppo_alternativa else None,
            'contestuale':        bool(r.contestuale),
        } for r in righe],
        'totale':      totale,
        'mostrate':    len(righe),
        'filtrato':    bool(q),
        'limite':      LIMITE_DEFAULT,
    })


@magazzino_bp.route('/api/distinta_base_wood', methods=['POST'])
def api_add_distinta_wood():
    """Aggiunge (o aggiorna se già esiste la stessa coppia padre+figlio) una riga alla distinta base Iron Wood."""
    try:
        data = request.get_json(force=True)
        padre  = (data.get('codice_padre')  or '').strip().upper()
        figlio = (data.get('codice_figlio') or '').strip().upper()
        if not padre or not figlio:
            return jsonify({'errore': True, 'messaggio': 'Codice padre e codice figlio sono obbligatori.'}), 400
        if padre == figlio:
            return jsonify({'errore': True, 'messaggio': 'Un articolo non può essere componente di se stesso.'}), 400

        quantita = float(data.get('quantita') or 1.0)
        livello  = int(data.get('livello') or 1)
        note     = (data.get('note') or '').strip()
        # gruppo_alternativa: vuoto/assente = riga normale (nessuna alternativa).
        # Se valorizzato, la riga entra in un gruppo di componenti mutuamente
        # esclusivi per lo stesso codice_padre (es. barra 7m vs barra 6m) — solo
        # quella con preferita=True viene usata nell'esplosione BOM di default.
        gruppo_alternativa = (data.get('gruppo_alternativa') or '').strip().upper() or None
        preferita = bool(data.get('preferita', True)) if gruppo_alternativa else True
        contestuale = bool(data.get('contestuale', False))

        esistente = DistintaBaseWood.query.filter_by(codice_padre=padre, codice_figlio=figlio).first()
        if esistente:
            esistente.quantita = quantita
            esistente.livello  = livello
            esistente.note     = note
            esistente.gruppo_alternativa = gruppo_alternativa
            esistente.preferita = preferita
            esistente.contestuale = contestuale
        else:
            db.session.add(DistintaBaseWood(
                codice_padre=padre, codice_figlio=figlio,
                quantita=quantita, livello=livello, note=note,
                gruppo_alternativa=gruppo_alternativa, preferita=preferita,
                contestuale=contestuale,
                creato_il=datetime.utcnow()
            ))
        # Se questa riga diventa la preferita di un gruppo, tutte le altre righe
        # dello stesso codice_padre+gruppo_alternativa smettono di esserlo — un
        # solo componente attivo per gruppo, sempre.
        if gruppo_alternativa and preferita:
            (DistintaBaseWood.query
             .filter_by(codice_padre=padre, gruppo_alternativa=gruppo_alternativa)
             .filter(DistintaBaseWood.codice_figlio != figlio)
             .update({'preferita': False}))
        db.session.commit()
        return jsonify({'ok': True})
    except Exception as e:
        db.session.rollback()
        return jsonify({'errore': True, 'messaggio': str(e)}), 500


@magazzino_bp.route('/api/distinta_base_wood/<int:id_riga>/seleziona_alternativa', methods=['POST'])
def api_seleziona_alternativa_wood(id_riga):
    """
    Rende questa riga la componente ATTIVA (preferita) del suo gruppo di
    alternative, disattivando le altre righe dello stesso codice_padre +
    gruppo_alternativa — es. per passare da 'barra 7m' a 'barra 6m' su un
    articolo quando cambia la disponibilità del materiale in magazzino.
    """
    riga = DistintaBaseWood.query.get_or_404(id_riga)
    if not riga.gruppo_alternativa:
        return jsonify({'errore': True, 'messaggio': 'Questa riga non fa parte di un gruppo di alternative.'}), 400
    (DistintaBaseWood.query
     .filter_by(codice_padre=riga.codice_padre, gruppo_alternativa=riga.gruppo_alternativa)
     .update({'preferita': False}))
    riga.preferita = True
    db.session.commit()
    return jsonify({'ok': True})


@magazzino_bp.route('/api/distinta_base_wood/<int:id_riga>/toggle_contestuale', methods=['POST'])
def api_toggle_contestuale_wood(id_riga):
    """
    Isola lean one-piece-flow: attiva/disattiva 'contestuale' su una riga di
    distinta base — quando True, questo figlio viene trattato come nato e
    consumato nello stesso istante del padre (es. FRONTE+RETRO di un
    cavalletto saldati insieme), mai come stock preesistente da una fase a
    monte dichiarata a parte. Vedi _esplodi_fino_a_semilavorati_dichiarabili
    e _registra_evento_consuntivo in blueprints/produzione_pp/routes.py.
    """
    riga = DistintaBaseWood.query.get_or_404(id_riga)
    riga.contestuale = not riga.contestuale
    riga.data_flag_contestuale = datetime.utcnow() if riga.contestuale else None
    db.session.commit()
    return jsonify({'ok': True, 'contestuale': riga.contestuale})


@magazzino_bp.route('/api/distinta_base_wood/<int:id_riga>', methods=['DELETE'])
def api_del_distinta_wood(id_riga):
    """Elimina una riga dalla distinta base Iron Wood."""
    try:
        riga = DistintaBaseWood.query.get_or_404(id_riga)
        db.session.delete(riga)
        db.session.commit()
        return jsonify({'ok': True})
    except Exception as e:
        db.session.rollback()
        return jsonify({'errore': True, 'messaggio': str(e)}), 500


@magazzino_bp.route('/api/distinta_base_wood/<int:id_riga>', methods=['PUT'])
def api_modifica_distinta_wood(id_riga):
    """Modifica esplicitamente una riga BOM identificata dal suo ID."""
    try:
        riga = DistintaBaseWood.query.get_or_404(id_riga)
        data = request.get_json(force=True) or {}
        padre = (data.get('codice_padre') or riga.codice_padre).strip().upper()
        figlio = (data.get('codice_figlio') or riga.codice_figlio).strip().upper()
        if not padre or not figlio or padre == figlio:
            return jsonify({'errore': True, 'messaggio': 'Padre e figlio sono obbligatori e devono essere diversi.'}), 400
        try:
            quantita = float(data.get('quantita', riga.quantita))
            livello = int(data.get('livello', riga.livello or 1))
        except (ValueError, TypeError):
            return jsonify({'errore': True, 'messaggio': 'Quantità e livello devono essere numerici.'}), 400
        if quantita <= 0 or livello < 1:
            return jsonify({'errore': True, 'messaggio': 'La quantità deve essere maggiore di zero e il livello almeno 1.'}), 400
        doppia = DistintaBaseWood.query.filter_by(codice_padre=padre, codice_figlio=figlio).filter(DistintaBaseWood.id != id_riga).first()
        if doppia:
            return jsonify({'errore': True, 'messaggio': 'Esiste già una riga con lo stesso padre e figlio.'}), 400
        # Verifica ciclo indiretto: dopo padre -> figlio, figlio non deve poter raggiungere padre.
        archi = {}
        for x in DistintaBaseWood.query.filter(DistintaBaseWood.id != id_riga).all():
            archi.setdefault(x.codice_padre, set()).add(x.codice_figlio)
        archi.setdefault(padre, set()).add(figlio)
        da_visitare, visitati = [figlio], set()
        while da_visitare:
            c = da_visitare.pop()
            if c == padre:
                return jsonify({'errore': True, 'messaggio': 'Modifica non consentita: creerebbe un ciclo nella distinta base.'}), 400
            if c not in visitati:
                visitati.add(c); da_visitare.extend(archi.get(c, set()) - visitati)
        riga.codice_padre, riga.codice_figlio = padre, figlio
        riga.quantita, riga.livello = quantita, livello
        riga.note = (data.get('note') or '').strip()
        riga.gruppo_alternativa = (data.get('gruppo_alternativa') or '').strip().upper() or None
        riga.preferita = bool(data.get('preferita', True)) if riga.gruppo_alternativa else True
        riga.contestuale = bool(data.get('contestuale', riga.contestuale))
        if riga.gruppo_alternativa and riga.preferita:
            (DistintaBaseWood.query.filter_by(codice_padre=padre, gruppo_alternativa=riga.gruppo_alternativa)
             .filter(DistintaBaseWood.id != riga.id).update({'preferita': False}))
        db.session.commit()
        return jsonify({'ok': True})
    except Exception as e:
        db.session.rollback()
        return jsonify({'errore': True, 'messaggio': str(e)}), 500


def _sostituisci_sottoalbero_distinta(radici):
    """
    Cancella TUTTE le righe di distinta base (DistintaBaseWood) che
    discendono da una di queste radici — attraversando ricorsivamente
    padre→figlio, non solo il primo livello — così un caricamento massivo
    SOSTITUISCE davvero la struttura vecchia invece di accumularsi sopra
    (che lasciava rami con la vecchia numerazione appesi per sempre quando
    Zucchetti rinominava i codici intermedi).

    NON tocca SchedaLavorazioneWood (i "Parametri" impostati a mano) — è una
    tabella separata, indicizzata per la STESSA coppia padre/figlio: se la
    coppia ricompare identica nel nuovo file, i suoi parametri restano
    collegati automaticamente; se non ricompare più, restano semplicemente
    orfani (mai cancellati, per non perdere dati per errore).

    Ritorna il numero di righe cancellate.
    """
    da_visitare = list(radici)
    visitati = set()
    cancellate = 0
    while da_visitare:
        padre = da_visitare.pop()
        if padre in visitati:
            continue
        visitati.add(padre)
        figli = [r.codice_figlio for r in DistintaBaseWood.query.filter_by(codice_padre=padre).all()]
        if figli:
            cancellate += DistintaBaseWood.query.filter_by(codice_padre=padre).delete(synchronize_session=False)
            da_visitare.extend(figli)
    return cancellate


@magazzino_bp.route('/api/distinta_base_wood/importa', methods=['POST'])
def api_importa_distinta_wood():
    """
    Caricamento massivo da file Excel/CSV per la distinta Iron Wood.
    SOSTITUISCE la distinta base delle radici (CODART / codice_padre di primo
    livello) presenti nel file — cancella l'intero sottoalbero vecchio di ogni
    radice PRIMA di ricaricare quello nuovo, così una ristrutturazione dei
    codici intermedi lato Zucchetti (es. rinominati PINX1-x → PINX100-x) non
    lascia i rami vecchi appesi accanto ai nuovi. I Parametri di Lavorazione
    (SchedaLavorazioneWood) NON vengono mai toccati da questa cancellazione —
    tabella separata, indicizzata per la stessa coppia padre/figlio.
    """
    file = request.files.get('file_excel')
    if not file:
        return jsonify({'errore': True, 'messaggio': 'Nessun file selezionato.'}), 400
    try:
        import io
        import pandas as pd
        filename = file.filename.lower()
        raw = file.read()
        df = None
        if filename.endswith('.xls'):
            try:
                df = pd.read_excel(io.BytesIO(raw), engine='xlrd')
            except Exception:
                try:
                    df = pd.read_excel(io.BytesIO(raw), engine='openpyxl')
                except Exception as e:
                    return jsonify({'errore': True, 'messaggio': f'Errore lettura XLS: {e}'}), 400
        elif filename.endswith('.xlsx'):
            try:
                df = pd.read_excel(io.BytesIO(raw), engine='openpyxl')
            except Exception as e:
                return jsonify({'errore': True, 'messaggio': f'Errore lettura XLSX: {e}'}), 400
        elif filename.endswith('.csv'):
            for enc in ['utf-8', 'latin-1', 'cp1252']:
                try:
                    df = pd.read_csv(io.BytesIO(raw), encoding=enc, sep=None, engine='python')
                    break
                except Exception:
                    pass
        if df is None:
            return jsonify({'errore': True, 'messaggio': 'Formato file non supportato o illeggibile (usare .xlsx, .xls o .csv).'}), 400

        df.columns = [str(c).strip().lower() for c in df.columns]

        # ── FORMATO A: export Zucchetti multilivello (CODART, CODCOM, NUMLEV, QTAMOV, ...) ──
        # Un codice prodotto (CODART) ripetuto su più righe; NUMLEV = livello di
        # annidamento; CODCOM contiene il codice del componente preceduto da un
        # prefisso di punti/numero d'ordine (es. ". . 3 P6025" → componente "P6025").
        # Il padre di una riga di livello N è l'ultimo componente visto al livello
        # N-1 (o il CODART stesso se N=1). NUMLEV=0 è la riga di intestazione del
        # prodotto stesso, non una relazione BOM reale: si salta.
        if {'codart', 'codcom', 'numlev', 'qtamov'}.issubset(set(df.columns)):
            nuovi = aggiornati = scartate = 0
            righe_scartate = []

            radici_nel_file = {str(v).strip().upper() for v in df['codart'].dropna().unique()
                               if str(v).strip() and str(v).strip().lower() != 'nan'}
            righe_cancellate = _sostituisci_sottoalbero_distinta(radici_nel_file)
            db.session.flush()

            esistenti = {(r.codice_padre, r.codice_figlio): r for r in DistintaBaseWood.query.all()}
            descrizioni_da_salvare = {}

            root_corrente = None
            stack = {}
            for i, row in df.iterrows():
                codart = str(row['codart']).strip().upper()
                if not codart or codart.lower() == 'nan':
                    continue
                if codart != root_corrente:
                    root_corrente = codart
                    stack = {}

                try:
                    numlev = int(row['numlev'])
                except (ValueError, TypeError):
                    continue

                # DESCOM è la descrizione del codice di QUESTA riga (radice
                # compresa, quando numlev==0) — salvata a parte nella riserva
                # locale, mai in ArticoloML (magazzino condiviso di un'altra
                # azienda, mai scritto da qui).
                descom_raw = str(row.get('descom', '')).strip()
                if descom_raw and descom_raw.lower() != 'nan':
                    codice_di_questa_riga = codart if numlev == 0 else None  # il figlio si calcola sotto
                    if codice_di_questa_riga:
                        descrizioni_da_salvare[codice_di_questa_riga] = descom_raw

                if numlev == 0:
                    continue  # riga di intestazione del prodotto, non un componente

                codcom_raw = str(row['codcom']).strip()
                child = codcom_raw.split()[-1].strip().upper() if codcom_raw else ''
                if not child or child.lower() == 'nan':
                    scartate += 1
                    righe_scartate.append(f"riga {i+2}: componente illeggibile in CODCOM ('{codcom_raw}')")
                    continue
                if descom_raw and descom_raw.lower() != 'nan':
                    descrizioni_da_salvare[child] = descom_raw

                padre = root_corrente if numlev == 1 else stack.get(numlev - 1, root_corrente)
                if padre == child:
                    scartate += 1
                    righe_scartate.append(f"riga {i+2}: {child} risulterebbe componente di se stesso, saltata")
                    stack[numlev] = child
                    continue

                try:
                    qta = float(row['qtamov']) if pd.notna(row['qtamov']) else 1.0
                except (ValueError, TypeError):
                    qta = 1.0
                note = str(row.get('db__note', '')).strip()
                if note.lower() in ('nan', 'none'):
                    note = ''

                chiave = (padre, child)
                if chiave in esistenti:
                    r = esistenti[chiave]
                    r.quantita, r.livello, r.note = qta, numlev, note
                    aggiornati += 1
                else:
                    nr = DistintaBaseWood(codice_padre=padre, codice_figlio=child,
                                          quantita=qta, livello=numlev, note=note,
                                          creato_il=datetime.utcnow())
                    db.session.add(nr)
                    esistenti[chiave] = nr  # evita duplicati se la stessa coppia ricompare nel file
                    nuovi += 1

                stack[numlev] = child

            if descrizioni_da_salvare:
                esistenti_descr = {d.codice: d for d in
                                   DescrizioneCodiceWood.query.filter(DescrizioneCodiceWood.codice.in_(descrizioni_da_salvare.keys())).all()}
                for cod, descr in descrizioni_da_salvare.items():
                    if cod in esistenti_descr:
                        esistenti_descr[cod].descrizione = descr
                    else:
                        db.session.add(DescrizioneCodiceWood(codice=cod, descrizione=descr))

            db.session.commit()
            return jsonify({
                'ok': True, 'nuovi': nuovi, 'aggiornati': aggiornati,
                'cancellate': righe_cancellate, 'radici_sostituite': sorted(radici_nel_file),
                'descrizioni_salvate': len(descrizioni_da_salvare),
                'scartate': scartate, 'righe_scartate': righe_scartate[:30]
            })

        # ── FORMATO B: colonne semplici dirette (codice_padre, codice_figlio, ...) ──
        col_padre  = next((c for c in ['codice_padre', 'padre', 'codice padre'] if c in df.columns), None)
        col_figlio = next((c for c in ['codice_figlio', 'figlio', 'codice figlio'] if c in df.columns), None)
        if not col_padre or not col_figlio:
            return jsonify({'errore': True,
                             'messaggio': f'Colonne codice_padre/codice_figlio non trovate. Colonne nel file: {list(df.columns)}'}), 400
        col_qta    = next((c for c in ['quantita', 'quantità', 'qta'] if c in df.columns), None)
        col_liv    = next((c for c in ['livello', 'liv'] if c in df.columns), None)
        col_note   = next((c for c in ['note', 'nota'] if c in df.columns), None)

        radici_nel_file_b = {str(v).strip().upper() for v in df[col_padre].dropna().unique()
                             if str(v).strip() and str(v).strip().lower() != 'nan'}
        righe_cancellate_b = _sostituisci_sottoalbero_distinta(radici_nel_file_b)
        db.session.flush()

        nuovi = aggiornati = scartate = 0
        righe_scartate = []
        for i, row in df.iterrows():
            padre  = str(row[col_padre]).strip().upper()
            figlio = str(row[col_figlio]).strip().upper()
            if not padre or not figlio or padre.lower() == 'nan' or figlio.lower() == 'nan':
                scartate += 1
                righe_scartate.append(f"riga {i+2}: codice padre o figlio mancante")
                continue
            if padre == figlio:
                scartate += 1
                righe_scartate.append(f"riga {i+2}: {padre} non può essere componente di se stesso")
                continue

            try:
                qta = float(str(row.get(col_qta, 1) if col_qta else 1).replace(',', '.') or 1)
            except (ValueError, TypeError):
                qta = 1.0
            try:
                liv = int(float(row.get(col_liv, 1))) if col_liv and pd.notna(row.get(col_liv)) else 1
            except (ValueError, TypeError):
                liv = 1
            note = str(row.get(col_note, '')).strip() if col_note else ''
            if note.lower() in ('nan', 'none'):
                note = ''

            esistente = DistintaBaseWood.query.filter_by(codice_padre=padre, codice_figlio=figlio).first()
            if esistente:
                esistente.quantita = qta
                esistente.livello  = liv
                esistente.note     = note
                aggiornati += 1
            else:
                db.session.add(DistintaBaseWood(
                    codice_padre=padre, codice_figlio=figlio,
                    quantita=qta, livello=liv, note=note,
                    creato_il=datetime.utcnow()
                ))
                nuovi += 1

        db.session.commit()
        return jsonify({
            'ok': True, 'nuovi': nuovi, 'aggiornati': aggiornati,
            'cancellate': righe_cancellate_b, 'radici_sostituite': sorted(radici_nel_file_b),
            'scartate': scartate, 'righe_scartate': righe_scartate[:30]
        })
    except Exception as e:
        db.session.rollback()
        return jsonify({'errore': True, 'messaggio': str(e)}), 500


# ══════════════════════════════════════════════════════════════════════════════
#  FABBISOGNO PRODUZIONE — pensato per essere interrogato da MasterLogistic
#  (pull, non push): un canale SEPARATO dagli ordini clienti via PDF, per non
#  mescolare mai le due cose nello stesso motore/dashboard.
# ══════════════════════════════════════════════════════════════════════════════
def _flatten_componenti(componenti, aggregato):
    """Somma ricorsivamente le quantità totali di ogni componente (a tutti i
    livelli) in un unico dizionario {codice: quantita_totale}."""
    for c in componenti:
        aggregato[c['codice']] = aggregato.get(c['codice'], 0) + (c['quantita_totale'] or 0)
        if c.get('figli'):
            _flatten_componenti(c['figli'], aggregato)


@magazzino_bp.route('/api/ordini_produzione_aperti')
def api_ordini_produzione_aperti():
    """
    Elenco dei CODICI PADRE (solo il codice_articolo dell'OP, nessuna
    esplosione di distinta base — a differenza di /api/fabbisogno_produzione
    che scende ai componenti) attualmente su Ordini di Produzione aperti,
    con la quantità pianificata e il saldo ancora da produrre — per
    informare Commerciale/Post-vendita su MasterLogistic-WMS che quegli
    articoli sono in produzione, e in che quantità, PRIMA che il prodotto
    finito compaia caricato a magazzino. Nessuna scrittura qui: solo
    lettura, interrogato via HTTP da WMS (stesso pattern pull di
    /api/fabbisogno_produzione, nessun token — sola lettura, dato non
    sensibile).

    Aggregato per codice_articolo (un articolo può avere più OP aperti
    contemporaneamente, es. commesse diverse) — 'origine' elenca gli OP
    che compongono il totale, per un eventuale dettaglio lato WMS.
    """
    aggregato = {}  # codice_articolo -> {'qta_pianificata': ..., 'saldo': ..., 'origine': [...]}
    ordini = OrdineProduzione.query.filter(OrdineProduzione.stato.in_(STATI_CHE_IMPEGNANO)).all()
    for o in ordini:
        saldo = (o.qta_pianificata or 0) - (o.qta_buona or 0)
        if saldo <= 0:
            continue
        cod = o.codice_articolo
        if cod not in aggregato:
            aggregato[cod] = {'qta_pianificata': 0, 'saldo': 0, 'origine': []}
        aggregato[cod]['qta_pianificata'] += (o.qta_pianificata or 0)
        aggregato[cod]['saldo'] += saldo
        aggregato[cod]['origine'].append({
            'op_code': o.codice, 'commessa': o.commessa or '', 'cliente': o.cliente or '',
            'qta_pianificata': o.qta_pianificata, 'saldo': round(saldo, 3),
            'data_prevista': o.data_prevista.strftime('%d/%m/%Y') if o.data_prevista else None,
            'stato': o.stato,
        })

    risultato = []
    for codice, dati in aggregato.items():
        try:
            art = ArticoloML.query.filter_by(sku=codice).first()
        except Exception:
            db.session.rollback()
            art = None
        risultato.append({
            'codice':              codice,
            'descrizione':         art.descrizione if art else '',
            'qta_pianificata':     round(dati['qta_pianificata'], 3),
            'saldo_da_produrre':   round(dati['saldo'], 3),
            'numero_ordini':       len(dati['origine']),
            'origine':             dati['origine'],
        })
    risultato.sort(key=lambda x: x['codice'])
    return jsonify({'ordini_in_produzione': risultato, 'generato_il': datetime.utcnow().isoformat()})


@magazzino_bp.route('/api/fabbisogno_produzione')
def api_fabbisogno_produzione():
    """
    Fabbisogno di materie prime/semilavorati per TUTTI gli Ordini di
    Produzione Iron Wood ancora aperti (stato in STATI_CHE_IMPEGNANO, saldo
    da produrre > 0): per ognuno esplode la distinta base locale
    (distinta_base_wood) e aggrega i componenti necessari a ogni livello.
    Nessuna scrittura qui: solo lettura, per essere interrogato da MasterLogistic.

    NOTA: prima leggeva dalla tabella Commesse/RigaCommessa (sistema Iron
    Segnaletica, mai popolato nel flusso reale — gli ordini clienti vivono
    in Iron Segnaletica/MasterLogistic-WMS), che lasciava questo endpoint
    sempre vuoto. Ora legge OrdineProduzione, il flusso Iron Wood realmente
    usato — stessa fonte del motore di netting giacenza/impegni.
    """
    aggregato = {}
    origine = {}  # codice -> lista di {commessa, riga_codice, quantita, op_code}

    ordini = OrdineProduzione.query.filter(OrdineProduzione.stato.in_(STATI_CHE_IMPEGNANO)).all()
    for o in ordini:
        saldo = _saldo_materiale_op(o)
        if saldo <= 0:
            continue
        componenti = _esplodi_bom_wood(o.codice_articolo, qta=saldo)
        if not componenti:
            continue
        locale = {}
        _flatten_componenti(componenti, locale)
        for codice, qta in locale.items():
            aggregato[codice] = aggregato.get(codice, 0) + qta
            origine.setdefault(codice, []).append({
                'commessa': o.commessa, 'riga_codice': o.codice_articolo,
                'quantita': round(qta, 3), 'op_code': o.codice,
            })

    risultato = []
    for codice, qta in aggregato.items():
        try:
            art = ArticoloML.query.filter_by(sku=codice).first()
        except Exception:
            db.session.rollback()
            art = None
        risultato.append({
            'codice':              codice,
            'descrizione':         art.descrizione if art else '',
            'quantita_necessaria': round(qta, 3),
            'stock_noto':          art.stock if art else None,
            'origine':             origine.get(codice, []),
        })
    risultato.sort(key=lambda x: x['codice'])
    return jsonify({'fabbisogno': risultato, 'generato_il': datetime.utcnow().isoformat()})


# ══════════════════════════════════════════════════════════════════════════════
#  GIACENZA FISICA IRON WOOD — magazzino LOCALE (non più letto da altrove):
#  carico iniziale/aggiornamento da Excel/CSV, rettifiche manuali, storico
#  movimenti, e motore di netting multilivello per il controllo scorta ad
#  ogni Ordine di Produzione (giacenza − impegni già presi da altri OP aperti
#  = disponibile; solo il mancante genera fabbisogno dei componenti).
# ══════════════════════════════════════════════════════════════════════════════
STATI_CHE_IMPEGNANO = ('Rilasciato', 'In esecuzione', 'Tecnicamente completato')


def _registra_movimento_giacenza(codice, delta, tipo, riferimento='', note='', costo_unitario=None):
    """Applica un delta (positivo=carico, negativo=scarico) alla giacenza di un
    codice e registra il movimento in storico. Non fa il commit (lo fa il chiamante).
    costo_unitario è facoltativo: se dato, il movimento viene valorizzato
    (valore = costo_unitario × |delta|) — usato per i carichi a costo standard.

    Il codice è SEMPRE normalizzato in maiuscolo prima di toccare la
    Giacenza: è il punto unico da cui passano tutti i movimenti di
    magazzino (carico DDT, scarico produzione, rettifiche, import...), e
    senza questa normalizzazione un codice arrivato con maiuscole/minuscole
    diverse (es. "TTD65sp15" letto da un PDF invece di "TTD65SP15") crea
    silenziosamente una riga di Giacenza NUOVA e separata invece di
    aggiornare quella vera — il magazzino risulta "non movimentato" pur
    risultando l'ordine/DDT correttamente abbinato."""
    codice = (codice or '').strip().upper()
    g = GiacenzaWood.query.get(codice)
    if not g:
        g = GiacenzaWood(codice=codice, quantita=0)
        db.session.add(g)
    g.quantita = (g.quantita or 0) + delta
    g.aggiornato_il = datetime.utcnow()
    valore = round(costo_unitario * abs(delta), 4) if costo_unitario is not None else None
    # DATA DI CARICO scelta da chi dichiara (Mauri, 10/12/2026): una saldatura fatta 3 giorni fa e
    # caricata oggi deve risultare con la sua data, altrimenti cercando il carico non si ritrova.
    from flask import g as _richiesta, has_app_context
    data_mov = getattr(_richiesta, 'data_movimenti', None) if has_app_context() else None
    db.session.add(MovimentoGiacenzaWood(codice=codice, tipo=tipo, quantita=delta,
                                          costo_unitario=costo_unitario, valore=valore,
                                          riferimento=riferimento, note=note,
                                          creato_il=data_mov or datetime.utcnow()))


ORDINATO_CLIENTE_WMS_TTL_SECONDI = 600  # non richiamare WMS per lo stesso codice più spesso di così


def _aggiorna_dati_wms(g, forza=False):
    """
    Aggiorna GiacenzaWood.ordinato_cliente_wms E .scorta_minima_wms
    leggendo da MasterLogistic-WMS in UNA sola chiamata (ottieni_scheda_
    kanban restituisce entrambi i campi insieme) — chiamata SOLO su
    richiesta esplicita (pulsante), MAI durante il caricamento normale di
    una pagina: una pagina non deve mai dipendere da una chiamata di rete
    esterna per aprirsi (stesso principio già applicato al Kanban).
    Rispetta un TTL per non richiamare WMS inutilmente su un codice
    appena aggiornato. Un fallimento lascia i valori precedenti invariati.
    """
    ora = datetime.utcnow()
    aggiornato_di_recente = (g.ordinato_cliente_wms_aggiornato_il and
        (ora - g.ordinato_cliente_wms_aggiornato_il).total_seconds() < ORDINATO_CLIENTE_WMS_TTL_SECONDI)
    if not forza and aggiornato_di_recente:
        return
    try:
        scheda = ottieni_scheda_kanban(g.codice)
    except MasterLogisticError:
        return
    # 'riservato_clienti' — stesso campo già confermato e usato per il
    # Kanban ('Riservato'/Impegnato Clienti), qui riletto come "Ordinato da
    # Cliente" per Iron Wood: quanto è impegnato per i clienti su questo
    # SKU nella scheda WMS.
    ordinato = scheda.get('riservato_clienti')
    if ordinato is not None:
        g.ordinato_cliente_wms = ordinato
        g.ordinato_cliente_wms_aggiornato_il = ora
    scorta_min = scheda.get('scorta_minima')
    if scorta_min is not None:
        g.scorta_minima_wms = scorta_min
        g.scorta_minima_wms_aggiornato_il = ora
    # 'stock_verniciati' — lo stesso campo che il Kanban rilegge come
    # 'Finiti IS' (prodotto pronto presso Iron Segnaletica): mancava dal
    # calcolo del Fabbisogno di Alert Scorte Codici Padre, facendo
    # apparire in allarme anche codici con pezzi già disponibili là.
    finiti_is = scheda.get('stock_verniciati')
    if finiti_is is not None:
        g.finiti_is_wms = finiti_is
        g.finiti_is_wms_aggiornato_il = ora



@magazzino_bp.route('/api/giacenza_wood/<path:codice>/diagnostica-wms')
def api_diagnostica_wms_codice(codice):
    """
    ENDPOINT DIAGNOSTICO TEMPORANEO — mostra la risposta GREZZA di
    MasterLogistic-WMS per UN codice specifico, senza nessuna
    interpretazione sopra: per capire perché 'Finiti IS' (o altri campi)
    restano vuoti/'-' per alcuni codici (es. ZT, T250DT, T250) mentre per
    altri arrivano correttamente — se il problema è di rete/configurazione
    (eccezione sollevata) o se WMS risponde ma con quel campo esplicitamente
    nullo per quel codice specifico (il codice esiste ma senza quel dato,
    diverso da 'non lo trovo affatto').
    """
    try:
        grezzo = _kanban_stock_grezzo(codice)
    except MasterLogisticError as e:
        return jsonify({'ok': False, 'errore_di_rete_o_configurazione': str(e)})
    g = GiacenzaWood.query.get(codice)
    return jsonify({
        'ok': True,
        'risposta_grezza_wms': grezzo,
        'valori_attualmente_salvati_in_ironproduction': {
            'finiti_is_wms': g.finiti_is_wms if g else None,
            'finiti_is_wms_aggiornato_il': g.finiti_is_wms_aggiornato_il.isoformat() if (g and g.finiti_is_wms_aggiornato_il) else None,
            'scorta_minima_wms': g.scorta_minima_wms if g else None,
            'scorta_minima_wms_aggiornato_il': g.scorta_minima_wms_aggiornato_il.isoformat() if (g and g.scorta_minima_wms_aggiornato_il) else None,
            'ordinato_cliente_wms': g.ordinato_cliente_wms if g else None,
        } if g else 'Nessuna riga GiacenzaWood per questo codice',
    })


@magazzino_bp.route('/api/giacenza_wood/sincronizza-ordinato-cliente-wms', methods=['POST'])
def api_sincronizza_ordinato_cliente_wms():
    """
    Aggiorna 'Ordinato da Cliente (WMS)', 'Scorta Minima (WMS)' e 'Finiti
    IS (WMS)' per un elenco di codici passato nel body (JSON: {"codici":
    [...]}), o per TUTTI i codici padre se non specificato — azione
    ESPLICITA dal pulsante dedicato, mai automatica.

    BUG REALE TROVATO E CORRETTO (segnalato con screenshot, ZT sempre a
    zero/vuoto anche dopo aver premuto il pulsante): 'tutti i codici
    padre' qui considerava SOLO quelli con almeno un Ordine di Produzione
    — un codice marcato come padre SOLO manualmente (CodicePadreManuale:
    venduto ma non ancora messo in produzione dentro IronProduction, es.
    ZT) non aveva mai un OP, quindi restava fuori da questa lista e non
    veniva MAI sincronizzato, pur comparendo regolarmente in Alert Scorte
    Padre (che invece unisce ENTRAMBE le fonti, vedi
    calcola_alert_fabbisogno_codici_padre) — le due liste di 'codici
    padre' erano diverse, disallineando il pulsante dalla pagina che
    dovrebbe alimentare. Ora usa la STESSA identica unione.
    """
    d = request.get_json(silent=True) or {}
    codici = d.get('codici')
    if not codici:
        codici = sorted({r[0] for r in db.session.query(OrdineProduzione.codice_articolo).distinct().all()}
                         | {r[0] for r in db.session.query(CodicePadreManuale.codice).distinct().all()})
    if not codici:
        return jsonify({'ok': True, 'totale': 0, 'aggiornati': 0})

    righe_gz = GiacenzaWood.query.filter(GiacenzaWood.codice.in_(codici)).all()
    presenti = {g.codice for g in righe_gz}
    for c in sorted(set(codici) - presenti):
        nuova = GiacenzaWood(codice=c, quantita=0)
        db.session.add(nuova)
        righe_gz.append(nuova)

    aggiornati = 0
    for g in righe_gz:
        prima = (g.ordinato_cliente_wms, g.scorta_minima_wms, g.finiti_is_wms)
        _aggiorna_dati_wms(g, forza=True)
        if (g.ordinato_cliente_wms, g.scorta_minima_wms, g.finiti_is_wms) != prima:
            aggiornati += 1
    db.session.commit()
    return jsonify({'ok': True, 'totale': len(righe_gz), 'aggiornati': aggiornati})


def _grezzo_iw_per_codici(codici):
    """
    Grezzo IW per un elenco di codici — quantità di prodotto finito
    dichiarata completa (l'ULTIMA fase del Ciclo di Lavoro di quel
    codice — QUALUNQUE essa sia, non necessariamente "Saldatura") E
    approvata dalla Direzione, più le rettifiche manuali cumulative.
    FUNZIONE CONDIVISA: usata sia da _calcola_campi_giacenza (Magazzino/
    Alert Scorte) sia dalla Scheda WMS del Kanban Gruppi (card 'Grezzi
    IW') — stessa fonte, stesso numero ovunque compaia.

    BUG REALE CORRETTO: prima si cercava solo la fase con 'sald' nel
    nome — funziona per la maggior parte dei codici (Saldatura è
    l'ultima fase per loro), ma un codice come P60120SA ha Saldatura
    SEGUITA da Trapano, che è la VERA ultima fase del suo ciclo: i 60
    pezzi dichiarati completi a Trapano non finivano MAI in Grezzo IW,
    restando invisibili a tutto quello che dipende da questo numero
    (Materiali da Trattare, reintegro scarti, terzisti, vendita a Iron
    Segnaletica...). Ora si usa la STESSA identica regola già in uso
    per far avanzare l'OP (_e_ultima_fase_del_ciclo/avanza_op, in
    produzione_pp/routes.py) — qualunque fase sia l'ultima configurata
    nel Ciclo di Lavoro di quel codice, quella conta, non un nome
    fisso cercato per sottostringa.
    """
    grezzo_iw = {}
    if codici:
        # Import ritardato (non in cima al modulo): produzione_pp/routes.py
        # importa già _grezzo_iw_per_codici da QUESTO modulo — un import in
        # cima creerebbe un ciclo. A tempo di chiamata i moduli sono già
        # tutti caricati, quindi qui funziona senza problemi.
        from blueprints.produzione_pp.routes import _fasi_corrispondono

        ultima_fase_per_codice = {}
        for c in (CicloLavoroWood.query
                  .filter(CicloLavoroWood.codice.in_(codici))
                  .order_by(CicloLavoroWood.codice, CicloLavoroWood.sequenza.desc()).all()):
            if c.codice not in ultima_fase_per_codice and c.centro_costo:
                ultima_fase_per_codice[c.codice] = c.centro_costo.nome

        eventi = (db.session.query(OrdineProduzione.codice_articolo, EventoConsuntivoPP.fase,
                                    EventoConsuntivoPP.pezzi_buoni)
                  .join(EventoConsuntivoPP, EventoConsuntivoPP.op_code == OrdineProduzione.codice)
                  .filter(OrdineProduzione.codice_articolo.in_(codici),
                          EventoConsuntivoPP.componente.is_(None),
                          EventoConsuntivoPP.approvato_direzione.is_(True)).all())
        for cod, fase, buoni in eventi:
            ultima_fase = ultima_fase_per_codice.get(cod)
            # Nessun Ciclo di Lavoro configurato per questo codice: non
            # possiamo sapere qual è l'ultima fase — stessa filosofia di
            # _e_ultima_fase_del_ciclo, non blocchiamo, contiamo comunque.
            e_ultima = _fasi_corrispondono(ultima_fase, fase or '') if ultima_fase else True
            if e_ultima:
                grezzo_iw[cod] = grezzo_iw.get(cod, 0) + (buoni or 0)

    for cod, delta_tot in (db.session.query(RettificaGrezzoIW.codice, db.func.sum(RettificaGrezzoIW.delta))
                            .filter(RettificaGrezzoIW.codice.in_(codici))
                            .group_by(RettificaGrezzoIW.codice).all()):
        grezzo_iw[cod] = grezzo_iw.get(cod, 0) + (delta_tot or 0)
    return grezzo_iw


def _in_trattamento_per_codici(codici):
    """
    Quantità attualmente PRESSO IL TERZISTA (spedita ma non ancora
    rientrata) per un elenco di codici — stessa fonte/logica già usata per
    'In Trattamento' nella scheda WMS del Kanban (_aggiorna_grezzi_in_vern_
    da_ddt) e per il residuo per fornitore in Terzisti
    (api_residuo_per_fornitore): per ogni LavorazioneTerzista non ancora
    RIENTRATA, la quota ancora presso il terzista è qta spedita meno qta
    già rientrata parzialmente. FUNZIONE CONDIVISA, stesso numero ovunque
    compaia — qui usata per la colonna 'Q.tà in Trattamento' di Magazzino.
    """
    if not codici:
        return {}
    in_trattamento = {}
    codici_set = set(codici)
    query = LavorazioneTerzista.query.filter(LavorazioneTerzista.stato != 'RIENTRATA')
    for lav in query.all():
        try:
            note_j = json.loads(lav.note or '{}')
        except Exception:
            continue
        codice = (note_j.get('codice') or '').strip()
        if codice not in codici_set:
            continue
        qta_rientrata = int(note_j.get('qta_rientrata', 0))
        residua = max((lav.qta or 0) - qta_rientrata, 0)
        if residua > 0:
            in_trattamento[codice] = in_trattamento.get(codice, 0) + residua
    return in_trattamento


# ══════════════════════════════════════════════════════════════════════════════
#  SCARICO FINITI IW SU VENDITA IRON WOOD → IRON SEGNALETICA — chiamato da
#  MasterLogistic-WMS quando Iron Segnaletica carica lì il DDT di ACQUISTO
#  della merce venduta da Iron Wood. Il grezzo era già stato consumato molto
#  prima (Saldatura o Verniciatura interna) diventando "Finiti IW" — sia che
#  gli 80/100 pezzi siano rientrati verniciati da un terzista esterno, sia
#  che i restanti 20/100 siano stati verniciati al centro di costo interno
#  "Verniciatura" e dichiarati in produzione, finiscono nello STESSO bucket
#  "Finiti IW". La vendita a Iron Segnaletica scarica quindi FINITI IW, MAI
#  Grezzo IW (che a quel punto è già a zero da tempo per quei pezzi).
#  Auth: STESSO secret condiviso già usato per la direzione opposta
#  (masterlogistic_client.py — IronProduction → WMS manda
#  MASTERLOGISTIC_API_TOKEN, verificato da WMS come IRONPRODUCTION_API_TOKEN)
#  — qui usato al contrario, nessuna nuova variabile d'ambiente da configurare.
# ══════════════════════════════════════════════════════════════════════════════
def _auth_wms():
    token = current_app.config.get('MASTERLOGISTIC_API_TOKEN', '')
    if not token:
        return jsonify({'ok': False, 'error': 'Integrazione disabilitata: configurare MASTERLOGISTIC_API_TOKEN'}), 503
    bearer = request.headers.get('Authorization', '')
    got = bearer[7:].strip() if bearer.lower().startswith('bearer ') else request.headers.get('X-WMS-Token', '')
    if got != token:
        return jsonify({'ok': False, 'error': 'non autorizzato'}), 401


@magazzino_bp.route('/api/wms/scarica_finiti_iw', methods=['POST'])
def api_wms_scarica_finiti_iw():
    """
    Riduce FINITI IW per SKU/quantità indicati — sia il magazzino locale
    (GiacenzaWood, letto dalla pagina Materiali) sia il contatore Kanban
    (KanbanProdotto.verniciati, se il codice ha una scheda Kanban). Chiamato
    da MasterLogistic-WMS alla conferma di un DDT di ACQUISTO da Iron Wood:
    il prodotto è già finito/verniciato (a prescindere che sia rientrato da
    un terzista o verniciato al centro interno), quindi esce da qui, non dal
    Grezzo IW (già consumato molto prima).
    """
    auth = _auth_wms()
    if auth:
        return auth
    d = request.get_json(force=True)
    sku = str(d.get('sku', '')).strip()
    try:
        quantita = float(d.get('quantita'))
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'error': 'sku/quantita non validi'}), 400
    if not sku:
        return jsonify({'ok': False, 'error': 'SKU obbligatorio'}), 400
    if quantita <= 0:
        return jsonify({'ok': False, 'error': 'quantita deve essere positiva (questo endpoint scarica soltanto)'}), 400

    _registra_movimento_giacenza(sku, -quantita, 'scarico_produzione',
                                  riferimento='WMS', note='Venduto a Iron Segnaletica — DDT acquisto MasterLogistic-WMS')

    kanban_verniciati_dopo = None
    p = kanban_per_codice(sku)  # SKU esatto, mai 'inizia con' (fix 12/10/2026)
    if p:
        prima = p.verniciati or 0
        p.verniciati = max(0, prima - quantita)
        kanban_verniciati_dopo = p.verniciati
        if prima - quantita < 0:
            log(f"WARN scarico Finiti IW [{sku}]: richiesti {quantita} ma Kanban aveva solo {prima} "
                f"'verniciati' — contatore Kanban azzerato, verificare manualmente il disallineamento")

    db.session.commit()
    nuova_giacenza = GiacenzaWood.query.get(sku)
    log(f'Finiti IW scaricato da WMS: {sku} -{quantita} -> giacenza {nuova_giacenza.quantita if nuova_giacenza else "?"}'
        + (f', Kanban verniciati -> {kanban_verniciati_dopo}' if p else ' (nessuna scheda Kanban per questo codice)'))
    return jsonify({'ok': True, 'sku': sku,
                     'giacenza_residua': nuova_giacenza.quantita if nuova_giacenza else None,
                     'kanban_verniciati_residuo': kanban_verniciati_dopo})


@magazzino_bp.route('/api/wms/giacenza-completa', methods=['GET'])
def api_wms_giacenza_completa():
    """
    Richiesta esplicita di Mauri: "creami una pagina di allocazione dove
    pezzo per pezzo Angelo li sistema... per il passato dobbiamo fare un
    lavoro massivo" — MasterLogistic-WMS chiama questo endpoint per
    ottenere TUTTA la giacenza attuale Iron Wood (senza il limite di 200
    righe della pagina Materiali, pensato per la UI, non per un export
    completo) e generare l'arretrato da allocare fisicamente.

    Nessun filtro solo_bom qui: l'obiettivo è mappare fisicamente OGNI
    codice che risulta a magazzino oggi, anche uno estraneo alla distinta
    base corrente — se c'è fisicamente, va comunque messo da qualche
    parte.
    """
    auth = _auth_wms()
    if auth:
        return auth
    righe = GiacenzaWood.query.filter(GiacenzaWood.quantita > 0).all()
    return jsonify({'ok': True, 'giacenza': [{'codice': g.codice, 'quantita': g.quantita} for g in righe]})


def _tipologia_codice(codice):
    """Versione a singolo codice di _tipologie_per_codici — comodo per un
    endpoint che opera su un codice alla volta (es. impostare la scorta
    minima locale)."""
    return _tipologie_per_codici([codice]).get(codice, 'Da classificare')


LABEL_TIPO_APPROVVIGIONAMENTO = {
    'MATERIA_PRIMA_FORNITORE': 'Materia Prima (fornitore)',
    'COMPONENTE_ACQUISTO': "Componente d'Acquisto",
    'LASERATO': 'Laserato',
    'MATERIALE_CONSUMO': 'Materiale di Consumo',
    'MATERIALE_SICUREZZA': 'Materiale di Sicurezza',
    'PRODOTTI_UFFICIO': 'Prodotti per Ufficio',
    'PRODOTTI_COMMERCIALE': 'Prodotti per Commerciale',
}


def _tipologie_per_codici(codici):
    """
    Tipologia per un elenco di codici, come dict {codice: tipologia} — UNA
    query per categoria invece di una per codice. FUNZIONE CONDIVISA: usata
    sia da _calcola_campi_giacenza (Magazzino/Alert Scorte) sia dal filtro
    per tipologia dell'endpoint /api/giacenza_wood, applicato PRIMA del
    limite di 200 righe — senza questo, filtrare per tipologia solo tra le
    200 righe già estratte avrebbe fatto sparire codici del tipo cercato
    rimasti fuori dal limite.

    Codice Padre = ha almeno un Ordine di Produzione proprio, OPPURE è
    stato marcato manualmente come tale (CodicePadreManuale, per i codici
    venduti ma non ancora messi in produzione dentro IronProduction — senza
    un OP, la regola normale non li vede). Se non è nessuno dei due, guarda
    tipo_approvvigionamento (Parametri di Lavorazione). Se manca anche
    quello ma ha un Ciclo di Lavoro proprio, è un semilavorato realizzato
    internamente. Altrimenti non ancora classificato.
    """
    if not codici:
        return {}
    codici_padre_da_op = {r[0] for r in db.session.query(OrdineProduzione.codice_articolo)
                           .filter(OrdineProduzione.codice_articolo.in_(codici)).distinct().all()}
    codici_padre_manuali = {r[0] for r in db.session.query(CodicePadreManuale.codice)
                             .filter(CodicePadreManuale.codice.in_(codici)).distinct().all()}
    codici_padre = codici_padre_da_op | codici_padre_manuali
    codici_con_ciclo = {r[0] for r in db.session.query(CicloLavoroWood.codice)
                         .filter(CicloLavoroWood.codice.in_(codici)).distinct().all()}
    approvvigionamenti = {a.codice: a for a in ArticoloApprovvigionamento.query.filter(ArticoloApprovvigionamento.codice.in_(codici)).all()}

    risultato = {}
    for codice in codici:
        if codice in codici_padre:
            risultato[codice] = 'Codice Padre'
            continue
        art = approvvigionamenti.get(codice)
        if art and art.tipo_approvvigionamento in LABEL_TIPO_APPROVVIGIONAMENTO:
            risultato[codice] = LABEL_TIPO_APPROVVIGIONAMENTO[art.tipo_approvvigionamento]
            continue
        risultato[codice] = 'Semilavorato (centri di costo)' if codice in codici_con_ciclo else 'Da classificare'
    return risultato


def _calcola_campi_giacenza(righe):
    """
    Funzione CONDIVISA che calcola Impegnato/Ordinato/Grezzo IW/Ordinato in
    Produzione/Disponibilità (stretta e Allargata*)/Fabbisogno per un
    elenco di righe GiacenzaWood (vere o sintetiche, es. i codici della
    Distinta Base senza ancora una riga di giacenza propria) — usata SIA
    da /api/giacenza_wood (Magazzino) SIA da Alert Scorte Codici Padre,
    così le due pagine non possono MAI più mostrare un fabbisogno diverso
    per lo stesso codice: prima ognuna aveva la sua copia della formula e
    rischiavano (ed è successo) di disallinearsi.
    """
    codici = [g.codice for g in righe]
    if not codici:
        return []

    # BUG CORRETTO: 'Impegnato' non è più "quanto stock si è consumato nella
    # simulazione" (che saliva insieme allo stock stesso quando la domanda
    # superava la disponibilità — editare lo stock a mano faceva salire
    # l'impegno senza nessun nuovo OP) — ora è il fabbisogno LORDO richiesto
    # dagli OP aperti, che dipende solo da loro, mai dallo stock del
    # codice stesso. giacenza_residua resta comunque necessaria per
    # Disponibile/Fabbisogno più sotto.
    fabbisogno_lordo = {}
    giacenza_residua = _giacenza_residua_dopo_impegni(fabbisogno_lordo_out=fabbisogno_lordo)
    impegnato = {g.codice: round(fabbisogno_lordo.get(g.codice, 0), 4) for g in righe}

    ordinato = {}
    for cod, qta_orig, qta_ric in (db.session.query(RigaOrdineAcquistoWood.codice,
                                    RigaOrdineAcquistoWood.qta_originale, RigaOrdineAcquistoWood.qta_ricevuta)
                                    .join(OrdineAcquistoWood)
                                    .filter(RigaOrdineAcquistoWood.codice.in_(codici),
                                            OrdineAcquistoWood.stato_label != 'ORDINE_RICEVUTO').all()):
        residuo = (qta_orig or 0) - (qta_ric or 0)
        if residuo > 0:
            ordinato[cod] = ordinato.get(cod, 0) + residuo

    # Scorta minima: SOLO da MasterLogistic-WMS (non più un campo locale
    # editabile — la scorta minima "vera" vive già dentro WMS, qui è solo
    # una lettura di quel valore; None = non ancora sincronizzato, 0 non è
    # un'assunzione sicura da fare al posto suo).
    grezzo_iw = _grezzo_iw_per_codici(codici)
    in_trattamento = _in_trattamento_per_codici(codici)

    ordinato_produzione = {}
    for cod, qta_pian, qta_buona in (db.session.query(OrdineProduzione.codice_articolo,
                                      OrdineProduzione.qta_pianificata, OrdineProduzione.qta_buona)
                                      .filter(OrdineProduzione.codice_articolo.in_(codici),
                                              OrdineProduzione.stato.in_(['Creato', 'Rilasciato', 'In esecuzione'])).all()):
        residuo = max((qta_pian or 0) - (qta_buona or 0), 0)
        if residuo > 0:
            ordinato_produzione[cod] = ordinato_produzione.get(cod, 0) + residuo

    # BUG REALE TROVATO E CORRETTO: la descrizione veniva letta SOLO dalle
    # righe storiche degli Ordini di Acquisto (RigaOrdineAcquistoWood) — un
    # codice appena creato con 'Nuovo Codice' (Giacenza Iron Wood) salva la
    # sua descrizione in DescrizioneCodiceWood, la tabella CANONICA delle
    # descrizioni usata ovunque nel resto del programma — ma non avendo
    # ancora nessun ordine d'acquisto dietro, la descrizione scritta a mano
    # restava invisibile qui (e in Magazzino, stessa funzione condivisa),
    # anche se salvata correttamente. DescrizioneCodiceWood ha ora la
    # PRIORITÀ; la descrizione dall'ultimo ordine d'acquisto resta come
    # riserva solo per i codici (tipicamente materie prime) senza una
    # descrizione canonica propria.
    descrizioni = {}
    for cod, descr in (db.session.query(RigaOrdineAcquistoWood.codice, RigaOrdineAcquistoWood.descrizione)
                        .filter(RigaOrdineAcquistoWood.codice.in_(codici))
                        .order_by(RigaOrdineAcquistoWood.id.desc()).all()):
        descrizioni.setdefault(cod, descr)
    for cod, descr in (db.session.query(DescrizioneCodiceWood.codice, DescrizioneCodiceWood.descrizione)
                        .filter(DescrizioneCodiceWood.codice.in_(codici)).all()):
        if descr:
            descrizioni[cod] = descr

    approvvigionamenti = {a.codice: a for a in ArticoloApprovvigionamento.query.filter(ArticoloApprovvigionamento.codice.in_(codici)).all()}

    # Tipologia — incrocia le stesse fonti già usate nel resto dell'app:
    # Codice Padre = ha almeno un Ordine di Produzione proprio (stessa
    # definizione di calcola_alert_fabbisogno_codici_padre) — OPPURE è
    # stato marcato manualmente come tale (CodicePadreManuale, per i
    # codici venduti ma non ancora messi in produzione dentro
    # IronProduction: senza un OP, la regola normale non li vede). Se non è
    # nessuno dei due, guarda tipo_approvvigionamento (Parametri di
    # Lavorazione). Se manca anche quello ma ha un Ciclo di Lavoro proprio,
    # è un semilavorato realizzato internamente (lavorato ma mai venduto/
    # prodotto come OP a sé). Altrimenti non ancora classificato.
    codici_padre_da_op = {r[0] for r in db.session.query(OrdineProduzione.codice_articolo)
                           .filter(OrdineProduzione.codice_articolo.in_(codici)).distinct().all()}
    codici_padre_manuali = {r[0] for r in db.session.query(CodicePadreManuale.codice)
                             .filter(CodicePadreManuale.codice.in_(codici)).distinct().all()}
    tipologie = _tipologie_per_codici(codici)
    scorte_minime_locali = {s.codice: s.scorta_minima for s in ScortaMinimaWood.query.filter(ScortaMinimaWood.codice.in_(codici)).all()}

    righe_out = []
    for g in righe:
        imp = impegnato.get(g.codice, 0)
        ord_ = ordinato.get(g.codice, 0)
        grz = grezzo_iw.get(g.codice, 0)
        in_tratt = in_trattamento.get(g.codice, 0)
        ord_prod = ordinato_produzione.get(g.codice, 0)
        tipologia_codice = tipologie.get(g.codice, 'Da classificare')
        # Scorta minima: fonte/ammissibilità diversa a seconda del tipo —
        # su richiesta esplicita, prevista SOLO per Materia Prima,
        # Componente d'Acquisto e Laserato (i tipi che si comprano davvero
        # da un fornitore). Codice Padre = prodotto finito, la sua scorta
        # minima la decide MasterLogistic-WMS (già gestita là, IronProduction
        # la legge soltanto). Semilavorato e Da classificare = NESSUNA
        # scorta minima: un semilavorato lavorato internamente non si
        # "riordina" a un fornitore con una soglia di sicurezza — il suo
        # fabbisogno lo genera la produzione a monte, non un acquisto.
        TIPI_CON_SCORTA_LOCALE = ("Materia Prima (fornitore)", "Componente d'Acquisto", 'Laserato', 'Materiale di Consumo', 'Materiale di Sicurezza')
        e_codice_padre = tipologia_codice == 'Codice Padre'
        ammette_scorta_locale = tipologia_codice in TIPI_CON_SCORTA_LOCALE
        if e_codice_padre:
            scorta_min = getattr(g, 'scorta_minima_wms', None) or 0
            scorta_fonte = 'WMS'
        elif ammette_scorta_locale:
            scorta_min = scorte_minime_locali.get(g.codice) or 0
            scorta_fonte = 'locale'
        else:
            scorta_min = 0
            scorta_fonte = 'non_prevista'
        ord_cliente_wms = getattr(g, 'ordinato_cliente_wms', None) or 0
        # BUG REALE CORRETTO: 'in trattamento esterno' (già calcolato sopra,
        # in_trattamento) e 'Finiti IS' (presso Iron Segnaletica, letto da
        # WMS) non entravano MAI nel calcolo — un codice padre con 0
        # Grezzi/Finiti IW ma con pezzi già in lavorazione esterna o già
        # pronti a IS risultava comunque in fabbisogno pieno, come se quei
        # pezzi non esistessero. Segnalato con un caso preciso (T200: 300
        # a saldo produzione + 217 in trattamento + 3 Finiti IS, scorta
        # minima 600, impegni 140 → fabbisogno atteso 220, non 440).
        finiti_is = getattr(g, 'finiti_is_wms', None) or 0
        disp_contabile = round((g.quantita or 0) - imp + ord_, 4)
        disp_allargata = round((g.quantita or 0) + grz + in_tratt + finiti_is - imp + ord_ + ord_prod, 4)
        # Fabbisogno = MAX(Scorta Minima + Ordinato da Cliente (WMS) −
        # Disp. Contabile Allargata, 0): un ordine cliente reale letto da
        # WMS pesa di più della sola scorta di sicurezza — non la
        # sostituisce, si somma. Se un campo WMS non è mai stato
        # aggiornato (None), conta 0, non blocca il calcolo.
        fabbisogno = round(max(scorta_min + ord_cliente_wms - disp_allargata, 0), 4)
        righe_out.append({
            'codice': g.codice, 'descrizione': descrizioni.get(g.codice, ''), 'quantita': g.quantita,
            'unita_misura': approvvigionamenti.get(g.codice).unita_misura if approvvigionamenti.get(g.codice) else '',
            'tipologia': tipologia_codice,
            'ha_op_proprio': g.codice in codici_padre_da_op,
            'codice_padre_manuale': g.codice in codici_padre_manuali,
            'impegnato': imp, 'ordinato': ord_, 'disponibile_contabile': disp_contabile,
            'grezzo_iw': grz, 'in_trattamento': in_tratt, 'ordinato_produzione': ord_prod, 'disponibile_allargata': disp_allargata,
            'finiti_is_wms': getattr(g, 'finiti_is_wms', None),
            'finiti_is_wms_aggiornato_il': (g.finiti_is_wms_aggiornato_il.strftime('%d/%m/%Y %H:%M')
                if getattr(g, 'finiti_is_wms_aggiornato_il', None) else None),
            'scorta_minima': scorta_min,
            'scorta_minima_fonte': scorta_fonte,
            'scorta_minima_wms_aggiornato_il': (g.scorta_minima_wms_aggiornato_il.strftime('%d/%m/%Y %H:%M')
                if getattr(g, 'scorta_minima_wms_aggiornato_il', None) else None),
            'ordinato_cliente_wms': getattr(g, 'ordinato_cliente_wms', None),
            'ordinato_cliente_wms_aggiornato_il': (g.ordinato_cliente_wms_aggiornato_il.strftime('%d/%m/%Y %H:%M')
                if getattr(g, 'ordinato_cliente_wms_aggiornato_il', None) else None),
            'fabbisogno': fabbisogno,
            'aggiornato_il': g.aggiornato_il.strftime('%d/%m/%Y %H:%M') if getattr(g, 'aggiornato_il', None) else '',
        })
    return righe_out


def calcola_alert_fabbisogno_codici_padre():
    """
    Codici PADRE = codici per cui esiste ALMENO UN Ordine di Produzione
    (codice_articolo) — cioè prodotti finiti gestiti come articolo
    autonomo, non semilavorati (i semilavorati non hanno mai un proprio
    OP: vengono lavorati DENTRO l'OP del prodotto finito, tracciati per
    componente — vedi EventoConsuntivoPP.componente). Più solido della
    posizione nella Distinta Base: un codice padre può benissimo comparire
    ANCHE come componente di un altro assieme più grande (es. un kit) e
    restare comunque un prodotto finito a sé — la Distinta Base da sola
    non basta a distinguerlo.
    PIÙ i codici marcati manualmente (CodicePadreManuale) — venduti ma non
    ancora messi in produzione dentro IronProduction, quindi senza nessun
    OP che li faccia riconoscere dalla regola sopra.
    Il cui Fabbisogno è diverso da zero. Riusa _calcola_campi_giacenza —
    LA STESSA funzione di /api/giacenza_wood (Magazzino) — così non può
    mai dare un numero diverso da quello che vedi in Magazzino per lo
    stesso codice.
    """
    from models import GiacenzaWood

    codici_padre = sorted({r[0] for r in db.session.query(OrdineProduzione.codice_articolo).distinct().all()}
                           | {r[0] for r in db.session.query(CodicePadreManuale.codice).distinct().all()})
    if not codici_padre:
        return []

    righe_gz = GiacenzaWood.query.filter(GiacenzaWood.codice.in_(codici_padre)).all()
    presenti = {g.codice for g in righe_gz}
    # Un codice padre senza ancora nessuna riga di giacenza propria (mai
    # movimentato) deve comunque poter avere fabbisogno visibile — stessa
    # regola già usata in /api/giacenza_wood per non nasconderlo.
    righe_gz = list(righe_gz) + [GiacenzaWood(codice=c, quantita=0) for c in sorted(set(codici_padre) - presenti)]

    righe_out = _calcola_campi_giacenza(righe_gz)
    risultati = [r for r in righe_out if r['fabbisogno'] > 0]
    risultati.sort(key=lambda r: -r['fabbisogno'])
    return risultati


@magazzino_bp.route('/api/giacenza_wood', methods=['GET'])
def api_giacenza_lista():
    """Elenco giacenze, con limite di default (200) + ricerca — stesso principio
    già usato per distinta_base_wood, per non appesantire la pagina con import enormi.
    Arricchito con la metodologia MasterLogistic-WMS: Impegnato (da OP aperti),
    Ordinato (da OA ancora da ricevere), Disponibile Contabile e Fabbisogno
    rispetto alla Scorta Minima configurabile.
    ?solo_bom=1 restringe ai codici che compaiono davvero nella Distinta Base
    Iron Wood (come padre o come figlio) — usato dalla pagina Magazzino per
    escludere qualunque codice estraneo (es. rimasto da un vecchio import)."""
    LIMITE_DEFAULT = 200
    q = (request.args.get('q') or '').strip()
    solo_bom = request.args.get('solo_bom') == '1'
    tipo_filtro = (request.args.get('tipo') or '').strip()
    query = GiacenzaWood.query
    if solo_bom:
        # BUG REALE TROVATO E CORRETTO: il pool includeva SOLO i codici che
        # compaiono davvero nella Distinta Base (come padre o figlio) — un
        # codice appena creato con 'Nuovo Codice' (caricamento manuale
        # anagrafica, PRIMA di essere usato in qualunque distinta) non vi
        # comparirà mai finché qualcuno non lo assegna a una distinta —
        # restava invisibile alla ricerca anche subito dopo averlo creato
        # sulla STESSA pagina, un caso reale segnalato ('10201 creato come
        # scritto ma se lo cerco non lo vedo'). Un codice registrato in
        # ArticoloApprovvigionamento è una scelta DELIBERATA e recente
        # (l'opposto di 'un codice estraneo rimasto da un vecchio import',
        # il caso che questo filtro voleva davvero escludere) — va incluso
        # nel pool esattamente come i codici di distinta.
        codici_bom = {r[0] for r in db.session.query(DistintaBaseWood.codice_padre).distinct().all()} | \
                     {r[0] for r in db.session.query(DistintaBaseWood.codice_figlio).distinct().all()} | \
                     {r[0] for r in db.session.query(ArticoloApprovvigionamento.codice).distinct().all()}
        query = query.filter(GiacenzaWood.codice.in_(codici_bom))
    # Filtro per tipologia (Codice Padre / Materia Prima / Materiale in
    # Acquisto / Semilavorato / ecc.) — applicato QUI, PRIMA del limite di
    # 200 righe: la tipologia non è un campo salvato su GiacenzaWood, va
    # calcolata sull'insieme di codici rilevante (codici_bom se solo_bom,
    # altrimenti quelli già a magazzino) e usata per restringere la query
    # via IN(...) — applicarla DOPO il limite avrebbe fatto sparire codici
    # del tipo cercato rimasti fuori dalle 200 righe più recenti.
    if tipo_filtro:
        pool_codici = list(codici_bom) if solo_bom else [c for c, in db.session.query(GiacenzaWood.codice).all()]
        tipologie_pool = _tipologie_per_codici(pool_codici)
        codici_del_tipo = {c for c, t in tipologie_pool.items() if t == tipo_filtro}
        query = query.filter(GiacenzaWood.codice.in_(codici_del_tipo))
    totale = query.count()
    codici_bom_ricerca = set()
    if q:
        codici_per_descrizione = {c for c, in db.session.query(RigaOrdineAcquistoWood.codice)
                                   .filter(RigaOrdineAcquistoWood.descrizione.ilike(f'%{q}%')).distinct().all()}
        query = query.filter(db.or_(GiacenzaWood.codice.ilike(f'%{q}%'),
                                     GiacenzaWood.codice.in_(codici_per_descrizione)))
        totale = query.count()
        # Un codice della Distinta Base senza NESSUNA giacenza registrata non
        # esiste come riga GiacenzaWood: senza questo, cercandolo per nome non
        # lo si troverebbe MAI, impedendo di inserirne il primo carico.
        if solo_bom:
            ql = q.lower()
            pool_per_mancanti = (codici_del_tipo if tipo_filtro else codici_bom)
            codici_bom_ricerca = {c for c in pool_per_mancanti if ql in c.lower()}
    righe = query.order_by(GiacenzaWood.aggiornato_il.desc()).limit(LIMITE_DEFAULT).all()
    # Giacenza Iron Wood è guidata dalla distinta impostata in Parametri: anche
    # un componente senza movimento/stock registrato deve comparire a zero, per
    # rendere visibile il fabbisogno invece di nasconderlo.
    if solo_bom and not q:
        pool_mancanti = (codici_del_tipo if tipo_filtro else codici_bom)
        presenti = {g.codice for g in righe}
        mancanti = sorted(pool_mancanti - presenti)
        spazio = max(LIMITE_DEFAULT - len(righe), 0)
        righe.extend(GiacenzaWood(codice=codice, quantita=0) for codice in mancanti[:spazio])
        totale = len(pool_mancanti)
    elif solo_bom and q and codici_bom_ricerca:
        presenti = {g.codice for g in righe}
        mancanti = sorted(codici_bom_ricerca - presenti)
        righe.extend(GiacenzaWood(codice=codice, quantita=0) for codice in mancanti)
        totale += len(mancanti)
    codici = [g.codice for g in righe]

    righe_out = _calcola_campi_giacenza(righe)

    return jsonify({
        'righe': righe_out,
        'totale': totale, 'mostrate': len(righe), 'filtrato': bool(q) or bool(tipo_filtro), 'limite': LIMITE_DEFAULT,
    })


@magazzino_bp.route('/api/giacenza_wood/<codice>/impegni-op')
def api_giacenza_impegni_op(codice):
    """
    Per un codice specifico: QUALI Ordini di Produzione aperti generano
    l'"Impegnato OP" mostrato nella pagina Materiali, e quanto ciascuno —
    stesso popup pattern già presente in MasterLogistic-WMS per gli Impegni
    Clienti, qui applicato agli OP invece che agli ordini di vendita.
    Ripete la STESSA simulazione priorità-based di _giacenza_residua_dopo_impegni,
    tenendo il dettaglio per-OP che quella scarta: per ogni OP che tocca
    questo codice nella sua esplosione di distinta, quanto ne richiede
    (fabbisogno) — NON quanto ne ha effettivamente trovato/consumato dalla
    giacenza (che dipenderebbe dallo stock del codice stesso, disallineando
    questo popup dal totale "Impegnato" mostrato in tabella — bug corretto
    lì: vedi _giacenza_residua_dopo_impegni).
    """
    codice = codice.strip()
    giacenza_residua = {g.codice: g.quantita for g in GiacenzaWood.query.all()}
    op_aperti = (OrdineProduzione.query.filter(OrdineProduzione.stato.in_(STATI_CHE_IMPEGNANO))
                 .order_by(*_ordine_impegno()).all())
    mappa = _carica_mappa_distinta_base_wood()
    righe = []
    for op in op_aperti:
        saldo = _saldo_materiale_op(op)
        if saldo <= 0:
            continue
        out = {}
        _netta_e_esplodi_wood(op.codice_articolo, saldo, giacenza_residua, out, mappa=mappa,
                               escludi_fabbisogno_per=op.codice_articolo, op=op)
        tocco = out.get(codice)
        if tocco and tocco['fabbisogno'] > 0:
            righe.append({
                'op_code': op.codice, 'codice_articolo': op.codice_articolo,
                'commessa': op.commessa or '', 'priorita': op.priorita,
                'stato': op.stato, 'consumato': round(tocco['fabbisogno'], 4),
            })
    return jsonify(ok=True, codice=codice, impegni=righe,
                    totale=round(sum(r['consumato'] for r in righe), 4))


@magazzino_bp.route('/api/giacenza_wood/<codice>/ordini-fornitori')
def api_giacenza_ordini_fornitori(codice):
    """
    Per un codice specifico: QUALI Ordini di Acquisto ancora aperti generano
    l'"Ordinato Fornitori" mostrato nella pagina Materiali, e quanto ciascuno
    — stesso popup pattern già usato per /impegni-op, qui applicato alle
    righe di Ordine di Acquisto invece che agli OP di produzione. Stessa
    regola di residuo usata in _calcola_campi_giacenza per il totale
    "Ordinato Fornitori" in tabella (qta_originale - qta_ricevuta, solo
    ordini non ancora ORDINE_RICEVUTO): qui si tiene il dettaglio per-ordine
    che quel totale scarta.
    """
    codice = codice.strip()
    righe = []
    query = (db.session.query(RigaOrdineAcquistoWood, OrdineAcquistoWood)
             .join(OrdineAcquistoWood)
             .filter(RigaOrdineAcquistoWood.codice == codice,
                     OrdineAcquistoWood.stato_label != 'ORDINE_RICEVUTO')
             .order_by(OrdineAcquistoWood.data_consegna.asc(), OrdineAcquistoWood.id.asc()))
    for riga, ordine in query.all():
        residuo = round((riga.qta_originale or 0) - (riga.qta_ricevuta or 0), 4)
        if residuo <= 0:
            continue
        righe.append({
            'ordine_n': ordine.ordine_n or 'N/D', 'fornitore': ordine.fornitore or 'Sconosciuto',
            'stato_label': ordine.stato_label,
            'data_consegna': ordine.data_consegna.strftime('%d/%m/%Y') if ordine.data_consegna else None,
            'residuo': residuo,
        })
    return jsonify(ok=True, codice=codice, ordini=righe,
                    totale=round(sum(r['residuo'] for r in righe), 4))


@magazzino_bp.route('/api/ordini-produzione/<op_code>/diagnostica-esplosione')
def api_diagnostica_esplosione_op(op_code):
    """
    Diagnostica GREZZA dell'esplosione distinta base di UN OP specifico:
    ogni nodo toccato (fabbisogno, quanto trovato in giacenza, quanto
    mancante che continua a scendere sotto), PIÙ la giacenza fisica di ogni
    nodo così com'è nel database in questo momento. Serve a vedere ESATTAMENTE
    a quale livello l'esplosione smette di trovare scorta (es. il semilavorato
    che una fase ha già prodotto: se qui risulta 0, il carico a magazzino di
    quella dichiarazione non è mai avvenuto o è finito da qualche altra parte;
    se risulta ok ma l'esplosione lo ignora comunque, il problema è nel
    netting). ATTENZIONE: gira l'esplosione ISOLATA per questo solo OP,
    partendo dalla giacenza attuale — non replica l'ordine di priorità
    condiviso con gli altri OP aperti (quello lo fa /impegni-op), qui serve
    solo a vedere l'albero di QUESTO OP da solo.
    """
    o = OrdineProduzione.query.filter_by(codice=op_code.strip()).first()
    if not o:
        return jsonify(ok=False, error='Ordine di produzione non trovato'), 404
    saldo = _saldo_materiale_op(o)
    giacenza_residua = {g.codice: g.quantita for g in GiacenzaWood.query.all()}
    out = {}
    if saldo > 0:
        _netta_e_esplodi_wood(o.codice_articolo, saldo, giacenza_residua, out, op=o)
    nodi = [{
        'codice': cod, 'fabbisogno': round(r['fabbisogno'], 4), 'usato_da_giacenza': round(r['usato'], 4),
        'mancante_sceso_sotto': round(r['mancante'], 4),
        'giacenza_attuale_nel_db': GiacenzaWood.query.get(cod).quantita if GiacenzaWood.query.get(cod) else 0,
    } for cod, r in out.items()]
    nodi.sort(key=lambda n: -n['fabbisogno'])
    return jsonify(ok=True, op_code=o.codice, codice_articolo=o.codice_articolo,
                    qta_pianificata=o.qta_pianificata, qta_buona=o.qta_buona, saldo_op=saldo, nodi=nodi)


@magazzino_bp.route('/api/distinta-base-wood/<codice_padre>/righe-grezze')
def api_distinta_righe_grezze(codice_padre):
    """
    Righe GREZZE di DistintaBaseWood per un codice_padre, così come sono
    salvate — nessuna esplosione, nessun netting, solo quello che c'è
    scritto nel database. Con un parametro ?profondita=N (default 2) scende
    anche nei figli, per vedere se lo STESSO codice compare come figlio di
    PIÙ padri diversi lungo l'albero (possibile, per via del vincolo di
    unicità su codice_padre+codice_figlio: non può essere una riga
    duplicata, ma può essere raggiunto da due punti diversi dell'albero —
    doppio conteggio nel fabbisogno se i due percorsi non sono davvero
    entrambi reali).
    """
    profondita_max = min(int(request.args.get('profondita', 2)), 4)

    def esplora(padre, liv):
        righe = DistintaBaseWood.query.filter_by(codice_padre=padre).order_by(DistintaBaseWood.id).all()
        out = []
        for r in righe:
            riga = {
                'id': r.id, 'codice_figlio': r.codice_figlio, 'quantita': r.quantita, 'livello': r.livello,
                'gruppo_alternativa': r.gruppo_alternativa, 'preferita': r.preferita, 'note': r.note or '',
            }
            if liv < profondita_max:
                riga['figli'] = esplora(r.codice_figlio, liv + 1)
            out.append(riga)
        return out

    albero = esplora(codice_padre.strip(), 0)
    return jsonify(ok=True, codice_padre=codice_padre.strip(), albero=albero)


@magazzino_bp.route('/api/giacenza_wood/<codice>/scorta_minima', methods=['PUT'])
def api_giacenza_scorta_minima(codice):
    """
    DISATTIVATO su richiesta esplicita: la Scorta Minima adesso è SOLO una
    lettura da MasterLogistic-WMS (dove è già modificabile alla fonte),
    non più un campo locale editabile qui — vedi _calcola_campi_giacenza
    e la route /api/giacenza_wood/sincronizza-ordinato-cliente-wms.
    Route lasciata qui (non rimossa) solo per compatibilità di eventuali
    chiamate residue, ma risponde sempre con errore esplicativo.
    """
    return jsonify({'errore': True,
                     'messaggio': "La Scorta Minima non è più modificabile qui: si legge automaticamente da MasterLogistic-WMS. Modificala là."}), 410


@magazzino_bp.route('/api/giacenza_wood/<codice>/codice-padre-manuale', methods=['POST', 'DELETE'])
def api_codice_padre_manuale(codice):
    """
    Marca/smarca manualmente un codice come "Codice Padre" anche senza
    nessun Ordine di Produzione proprio — per i codici venduti ma non
    ancora messi in produzione dentro IronProduction (prodotti fuori
    sistema, o nuovi non ancora partiti): senza questo, la regola normale
    ("ha un OP") non li vede mai come Codice Padre. Non richiede PIN: stesso
    livello di fiducia di una modifica inline di classificazione, reversibile
    in un click.
    POST per marcare, DELETE per smarcare.
    """
    codice = codice.strip().upper()
    if request.method == 'DELETE':
        riga = CodicePadreManuale.query.get(codice)
        if riga:
            db.session.delete(riga)
            db.session.commit()
        return jsonify(ok=True, marcato=False)
    d = request.get_json(silent=True) or {}
    riga = CodicePadreManuale.query.get(codice)
    if not riga:
        riga = CodicePadreManuale(codice=codice)
        db.session.add(riga)
    riga.nota = (d.get('nota') or '').strip()
    riga.marcato_il = datetime.utcnow()
    db.session.commit()
    return jsonify(ok=True, marcato=True)


@magazzino_bp.route('/api/giacenza_wood/<codice>/ricostruisci-da-ddt', methods=['POST'])
def api_ricostruisci_da_ddt(codice):
    """
    Ricostruisce lo stock di UN codice partendo SOLO dai rientri DDT
    terzista già registrati (i movimenti 'carico_produzione' con nota che
    inizia per 'Rientro DDT terzista' — vedi blueprints/terzisti/routes.py::
    _aggiorna_kanban_da_rientro_ddt), scartando qualunque altro movimento
    accumulato nel frattempo (rettifiche manuali di test, doppie
    battiture, ecc.) — per rimettere i numeri comparabili quando lo stock
    si è "sporcato" durante le prove.
    Elimina tutti i movimenti NON-DDT per questo codice, poi riporta la
    giacenza alla sola somma di quelli DDT rimasti. Non tocca gli OP,
    le dichiarazioni, né altri codici.
    """
    codice = codice.strip().upper()
    tutti = MovimentoGiacenzaWood.query.filter(
        db.func.upper(MovimentoGiacenzaWood.codice) == codice).all()
    movimenti_ddt = [m for m in tutti if (m.note or '').startswith('Rientro DDT terzista')]
    movimenti_altri = [m for m in tutti if m not in movimenti_ddt]

    n_rimossi = len(movimenti_altri)
    for m in movimenti_altri:
        db.session.delete(m)

    totale_ddt = round(sum(m.quantita for m in movimenti_ddt), 4)
    g = GiacenzaWood.query.get(codice)
    if not g:
        g = GiacenzaWood(codice=codice, quantita=0)
        db.session.add(g)
    valore_precedente = g.quantita or 0
    g.quantita = totale_ddt
    g.aggiornato_il = datetime.utcnow()

    db.session.add(AuditPP(op_code='', azione='RICOSTRUZIONE_DA_DDT',
                            dettaglio=f'{codice}: stock riportato da {valore_precedente} a {totale_ddt} '
                                      f'(solo {len(movimenti_ddt)} rientri DDT), rimossi {n_rimossi} altri movimenti'))
    db.session.commit()
    return jsonify(ok=True, codice=codice, stock_precedente=valore_precedente, stock_nuovo=totale_ddt,
                    movimenti_ddt_conservati=len(movimenti_ddt), movimenti_rimossi=n_rimossi)


@magazzino_bp.route('/api/giacenza_wood/<codice>/rettifica-grezzo-iw', methods=['POST'])
def api_rettifica_grezzo_iw(codice):
    """
    Rettifica manuale (Angelo) al Grezzo IW calcolato in automatico da
    MasterWork: scarti, rotture in trasporto tra produzione e magazzino,
    o qualunque altra correzione che l'automatico non vede. Cumulativa —
    non sovrascrive, si somma alla serie storica (come i movimenti di
    giacenza), quindi resta tracciabile chi ha corretto cosa e perché.
    """
    codice = codice.strip()
    d = request.get_json(force=True)
    try:
        delta = float(d.get('delta'))
    except (TypeError, ValueError):
        return jsonify({'errore': True, 'messaggio': 'Il valore deve essere un numero (positivo o negativo)'}), 400
    if delta == 0:
        return jsonify({'errore': True, 'messaggio': 'Inserisci un valore diverso da zero'}), 400
    note = (d.get('note') or '').strip()
    db.session.add(RettificaGrezzoIW(codice=codice, delta=delta, note=note))
    db.session.commit()
    return jsonify({'ok': True})


@magazzino_bp.route('/api/giacenza_wood/<codice>/rettifiche-grezzo-iw')
def api_lista_rettifiche_grezzo_iw(codice):
    righe = (RettificaGrezzoIW.query.filter_by(codice=codice.strip())
             .order_by(RettificaGrezzoIW.creato_il.desc()).all())
    return jsonify([{
        'delta': r.delta, 'note': r.note,
        'creato_il': r.creato_il.strftime('%d/%m/%Y %H:%M') if r.creato_il else '',
    } for r in righe])


@magazzino_bp.route('/api/giacenza_wood/<codice>/scorta-minima-locale', methods=['POST'])
def api_imposta_scorta_minima_locale(codice):
    """
    Imposta la scorta minima LOCALE (ScortaMinimaWood) per un codice —
    prevista SOLO per Materia Prima, Componente d'Acquisto e Laserato (i
    tipi che si comprano davvero da un fornitore, quindi ha senso una
    soglia di sicurezza). Rifiutata per:
    - Codice Padre: la scorta minima la decide MasterLogistic-WMS, non
      IronProduction — due fonti in conflitto sullo stesso codice
      sarebbero pericolose (quale vince davvero?)
    - Semilavorato: lavorato internamente, non si "riordina" a un
      fornitore — il suo fabbisogno lo genera la produzione a monte, non
      un acquisto con soglia di sicurezza
    - Da classificare: prima va classificato (Parametri di Lavorazione →
      tipo di approvvigionamento), altrimenti non si sa nemmeno se la
      scorta minima ha senso per quel codice

    Sovrascrive il valore precedente (non cumulativo come Grezzo IW: qui
    è una soglia configurata, non un movimento storico da sommare).
    """
    codice = codice.strip()
    tipologia_codice = _tipologia_codice(codice)
    TIPI_CON_SCORTA_LOCALE = ("Materia Prima (fornitore)", "Componente d'Acquisto", 'Laserato', 'Materiale di Consumo', 'Materiale di Sicurezza')
    if tipologia_codice == 'Codice Padre':
        return jsonify({'errore': True, 'messaggio':
            "La scorta minima di un Codice Padre è gestita da MasterLogistic-WMS, "
            "non modificabile qui — usa il pulsante 🔄 per aggiornarla da WMS."}), 400
    if tipologia_codice not in TIPI_CON_SCORTA_LOCALE:
        return jsonify({'errore': True, 'messaggio':
            f"La scorta minima è prevista solo per Materia Prima, Componente d'Acquisto e Laserato — "
            f"questo codice è classificato come '{tipologia_codice}', non modificabile."}), 400
    d = request.get_json(force=True)
    try:
        valore = float(d.get('scorta_minima'))
    except (TypeError, ValueError):
        return jsonify({'errore': True, 'messaggio': 'Il valore deve essere un numero'}), 400
    if valore < 0:
        return jsonify({'errore': True, 'messaggio': 'La scorta minima non può essere negativa'}), 400
    riga = ScortaMinimaWood.query.get(codice)
    if riga:
        riga.scorta_minima = valore
    else:
        db.session.add(ScortaMinimaWood(codice=codice, scorta_minima=valore))
    db.session.commit()
    log(f'Scorta minima locale impostata: {codice} -> {valore}')
    return jsonify({'ok': True, 'codice': codice, 'scorta_minima': valore})


@magazzino_bp.route('/api/giacenza_wood/<codice>/movimenti')
def api_giacenza_movimenti(codice):
    limite = min(max(request.args.get('limite', 50, type=int) or 50, 1), 500)
    return jsonify(_movimenti_json(codice, limite))


@magazzino_bp.route('/api/movimento-giacenza/<int:mid>/correggi', methods=['POST'])
def api_correggi_movimento(mid):
    """Corregge la quantità di una rettifica (inventario o modifica manuale) già registrata, senza
    aggiungere righe: la giacenza si sposta della sola differenza. Non vale per carichi/scarichi
    di acquisto o produzione, che hanno il loro documento."""
    m = MovimentoGiacenzaWood.query.get_or_404(mid)
    if m.tipo not in TIPI_RETTIFICA_CORREGGIBILI:
        return jsonify(ok=False, error='Si possono correggere solo le rettifiche (inventario o modifiche manuali)'), 400
    try:
        nuova = float((request.get_json(silent=True) or {}).get('quantita'))
    except (TypeError, ValueError):
        return jsonify(ok=False, error='Quantità non valida'), 400
    differenza = nuova - m.quantita
    if differenza == 0:
        return jsonify(ok=True, invariata=True)
    g = GiacenzaWood.query.get(m.codice)
    if not g:
        g = GiacenzaWood(codice=m.codice, quantita=0)
        db.session.add(g)
    g.quantita = (g.quantita or 0) + differenza
    g.aggiornato_il = datetime.utcnow()
    vecchia = m.quantita
    m.quantita = nuova
    if m.tipo != 'rettifica_inventario' and nuova != 0:
        m.tipo = 'carico_manuale' if nuova > 0 else 'scarico_manuale'
    m.note = (f'{m.note or ""} · corretta il {datetime.now().strftime("%d/%m %H:%M")} (era {vecchia:+g})').strip(' ·')[:300]
    db.session.commit()
    log(f'Rettifica {mid} su {m.codice} corretta: {vecchia} -> {nuova}')
    return jsonify(ok=True, codice=m.codice, giacenza=g.quantita)


@magazzino_bp.route('/api/giacenza_wood/rettifica', methods=['POST'])
def api_giacenza_rettifica():
    """Carico/scarico manuale su un singolo codice (es. rettifica da inventario fisico)."""
    d = request.get_json(force=True)
    codice = (d.get('codice') or '').strip()
    if not codice:
        return jsonify({'errore': True, 'messaggio': 'Codice obbligatorio'}), 400
    try:
        delta = float(d.get('quantita'))
    except (TypeError, ValueError):
        return jsonify({'errore': True, 'messaggio': 'Quantità non valida'}), 400
    if delta == 0:
        return jsonify({'errore': True, 'messaggio': 'La quantità non può essere zero'}), 400
    tipo = 'carico_manuale' if delta > 0 else 'scarico_manuale'
    if d.get('nuovo_stock') is not None:
        # Dalla tabella Magazzino si scrive lo stock VERO: se lo si ricorregge entro mezz'ora
        # si aggiusta la rettifica appena fatta invece di aggiungere un'altra riga.
        try:
            nuovo_stock = float(d.get('nuovo_stock'))
        except (TypeError, ValueError):
            return jsonify({'errore': True, 'messaggio': 'Stock non valido'}), 400
        _registra_rettifica(codice, nuovo_stock, tipo, (d.get('note') or 'Modifica da Magazzino').strip())
    else:
        _registra_movimento_giacenza(codice, delta, tipo, note=(d.get('note') or '').strip())
    unita = (d.get('unita_misura') or '').strip().upper()[:20]
    if unita:
        articolo = ArticoloApprovvigionamento.query.filter_by(codice=codice).first()
        if articolo is None:
            articolo = ArticoloApprovvigionamento(codice=codice)
            db.session.add(articolo)
        articolo.unita_misura = unita
    db.session.commit()
    g = GiacenzaWood.query.get(codice)
    return jsonify({'ok': True, 'codice': codice, 'quantita': g.quantita})


@magazzino_bp.route('/api/giacenza_wood/importa', methods=['POST'])
def api_importa_giacenza():
    """
    Caricamento massivo/aggiornamento giacenza da Excel/CSV — colonne lette per
    nome: 'codice' (o 'sku'/'articolo') e 'quantita' (o 'giacenza'/'qta').
    UPSERT: imposta la giacenza al valore del file (non somma) e registra la
    differenza rispetto al valore precedente come movimento 'rettifica_import'
    — così il primo caricamento fa da carico iniziale e i successivi da
    aggiornamento, senza mai perdere lo storico di cosa è cambiato.
    """
    file = request.files.get('file_excel')
    if not file:
        return jsonify({'errore': True, 'messaggio': 'Nessun file selezionato.'}), 400
    try:
        import io
        import pandas as pd
        filename = file.filename.lower()
        raw = file.read()
        df = None
        if filename.endswith('.xls'):
            try:
                df = pd.read_excel(io.BytesIO(raw), engine='xlrd')
            except Exception:
                df = pd.read_excel(io.BytesIO(raw), engine='openpyxl')
        elif filename.endswith('.xlsx'):
            df = pd.read_excel(io.BytesIO(raw), engine='openpyxl')
        elif filename.endswith('.csv'):
            for enc in ['utf-8', 'latin-1', 'cp1252']:
                try:
                    df = pd.read_csv(io.BytesIO(raw), encoding=enc, sep=None, engine='python')
                    break
                except Exception:
                    pass
        if df is None:
            return jsonify({'errore': True, 'messaggio': 'Formato file non supportato o illeggibile (usare .xlsx, .xls o .csv).'}), 400

        df.columns = [str(c).strip().lower() for c in df.columns]
        col_codice = next((c for c in ('codice', 'sku', 'articolo', 'codart') if c in df.columns), None)
        col_qta    = next((c for c in ('quantita', 'quantità', 'giacenza', 'qta') if c in df.columns), None)
        col_unita  = next((c for c in ('unita_misura', 'unità di misura', 'unita', 'u.m.', 'um') if c in df.columns), None)
        if not col_codice or not col_qta:
            return jsonify({'errore': True,
                             'messaggio': f'Colonne non trovate. Attese "codice" e "quantita", trovate: {", ".join(df.columns)}'}), 400

        nuovi = aggiornati = scartate = 0
        for _, row in df.iterrows():
            codice = str(row[col_codice]).strip()
            if not codice or codice.lower() == 'nan':
                scartate += 1
                continue
            try:
                nuova_qta = float(row[col_qta])
            except (TypeError, ValueError):
                scartate += 1
                continue
            # L'unità è anagrafica del codice, non del singolo movimento: se presente
            # nell'import la aggiorniamo nella stessa tabella usata da Parametri.
            if col_unita and str(row[col_unita]).lower() != 'nan':
                unita = str(row[col_unita]).strip().upper()[:20]
                if unita:
                    articolo = ArticoloApprovvigionamento.query.filter_by(codice=codice).first()
                    if articolo is None:
                        articolo = ArticoloApprovvigionamento(codice=codice)
                        db.session.add(articolo)
                    articolo.unita_misura = unita
            g = GiacenzaWood.query.get(codice)
            if g is None:
                _registra_movimento_giacenza(codice, nuova_qta, 'carico_iniziale', note='Import massivo')
                nuovi += 1
            else:
                delta = nuova_qta - (g.quantita or 0)
                if delta != 0:
                    _registra_movimento_giacenza(codice, delta, 'rettifica_import', note='Import massivo (aggiornamento)')
                    aggiornati += 1
        db.session.commit()
        return jsonify({'ok': True, 'nuovi': nuovi, 'aggiornati': aggiornati, 'scartate': scartate,
                        'totale_righe_file': len(df)})
    except Exception as e:
        db.session.rollback()
        return jsonify({'errore': True, 'messaggio': f'Errore durante l\'import: {e}'}), 500


def _leggi_file_tabellare_tollerante(raw, filename):
    """
    Legge un file caricato in modo TOLLERANTE al formato REALE, non solo
    all'estensione dichiarata — i gestionali datati come Zucchetti a volte
    esportano un "finto excel": una tabella HTML salvata con estensione
    .xlsx (Excel la apre comunque, convertendola al volo, ma openpyxl no
    — genererebbe un errore o un file illeggibile se ci si fermasse al
    primo tentativo). Prova in ordine: vero .xlsx/.xls, poi HTML (il
    "finto excel"), poi CSV — mai un solo tentativo secondo l'estensione.
    Ritorna (dataframe, formato_rilevato) oppure (None, None) se nessun
    formato ha funzionato.
    """
    filename = (filename or '').lower()
    tentativi = []
    if filename.endswith('.xls'):
        tentativi = [('xls', lambda: pd.read_excel(io.BytesIO(raw), engine='xlrd')),
                     ('xlsx', lambda: pd.read_excel(io.BytesIO(raw), engine='openpyxl'))]
    elif filename.endswith('.csv'):
        tentativi = [('csv', None)]  # gestito a parte sotto, prova più encoding
    else:
        tentativi = [('xlsx', lambda: pd.read_excel(io.BytesIO(raw), engine='openpyxl')),
                     ('xls', lambda: pd.read_excel(io.BytesIO(raw), engine='xlrd'))]

    for formato, leggi in tentativi:
        if leggi is None:
            continue
        try:
            df = leggi()
            if df is not None and len(df.columns) > 1:
                return df, formato
        except Exception:
            pass

    # "Finto excel" — tabella HTML travestita da .xlsx/.xls: pandas.read_html
    # (via lxml) la legge comunque, esattamente come farebbe Excel aprendola.
    try:
        tabelle = pd.read_html(io.BytesIO(raw))
        if tabelle:
            df = max(tabelle, key=lambda t: t.shape[0] * t.shape[1])
            if len(df.columns) > 1:
                return df, 'html (finto excel)'
    except Exception:
        pass

    # CSV, come ultima spiaggia (o primo tentativo se l'estensione lo dichiarava).
    for enc in ['utf-8', 'latin-1', 'cp1252']:
        try:
            df = pd.read_csv(io.BytesIO(raw), encoding=enc, sep=None, engine='python')
            if df is not None and len(df.columns) > 1:
                return df, 'csv'
        except Exception:
            pass

    return None, None


# Nome colonna GSMA_SIF (Zucchetti) → nome interno. Solo le colonne che
# servono per l'anagrafica — MAI 'ESISATTU'/'RISEATTU' qui: le giacenze di
# Zucchetti sono un dato storico non più controllato, la quantità vera si
# stabilisce con un inventario fisico (vedi Inventario Magazzino), non
# importando un numero che nessuno controlla più da quando è stato scritto.
COLONNE_ZUCCHETTI_ANAGRAFICA = {
    'categoria': 'categoria', 'arcodart': 'codice', 'ardesart': 'descrizione', 'arunmis1': 'unita_misura',
}

# Categoria Zucchetti (testo libero in maiuscolo) → categoria interna
# (TIPI_APPROVVIGIONAMENTO). Un valore NON riconosciuto non viene mai
# scartato silenziosamente: finisce in DA_CLASSIFICARE, segnalato
# chiaramente nell'anteprima — Angelo lo vede e decide lui, invece di
# perdere righe senza saperlo.
MAPPA_CATEGORIA_ZUCCHETTI = {
    'CONSUMABILI': 'MATERIALE_CONSUMO',
    'MATERIALE DI CONSUMO': 'MATERIALE_CONSUMO',
    'PRODOTTI DELLA SICUREZZA': 'MATERIALE_SICUREZZA',
    'MATERIALE DI SICUREZZA': 'MATERIALE_SICUREZZA',
    'SICUREZZA': 'MATERIALE_SICUREZZA',
    'MATERIA PRIMA': 'MATERIA_PRIMA_FORNITORE',
    'MATERIE PRIME': 'MATERIA_PRIMA_FORNITORE',
    'COMPONENTI ACQUISTO': 'COMPONENTE_ACQUISTO',
    "COMPONENTI D'ACQUISTO": 'COMPONENTE_ACQUISTO',
    'LASERATI': 'LASERATO',
    'PRODOTTI UFFICIO': 'PRODOTTI_UFFICIO',
    'UFFICIO': 'PRODOTTI_UFFICIO',
    'PRODOTTI COMMERCIALE': 'PRODOTTI_COMMERCIALE',
    'COMMERCIALE': 'PRODOTTI_COMMERCIALE',
}


def _parse_import_anagrafica_zucchetti(raw, filename):
    """
    Legge il file (tollerante al 'finto excel', vedi
    _leggi_file_tabellare_tollerante) e lo traduce in una lista di righe
    pronte {codice, descrizione, unita_misura, categoria_zucchetti,
    tipo_approvvigionamento} — SENZA scrivere nulla sul database: usata
    sia per l'anteprima sia per la conferma, stessa unica lettura per non
    rischiare che le due fasi vedano il file in modo diverso.
    Solleva ValueError con un messaggio chiaro se il file non è leggibile
    o mancano le colonne indispensabili (codice/descrizione).
    """
    df, formato = _leggi_file_tabellare_tollerante(raw, filename)
    if df is None:
        raise ValueError('File non leggibile in nessun formato riconosciuto (provato: xlsx, xls, "finto excel"/HTML, csv).')

    df.columns = [str(c).strip().lower() for c in df.columns]
    mancanti = [c for c in ('arcodart', 'ardesart') if c not in df.columns]
    if mancanti:
        raise ValueError(f'Colonne Zucchetti attese mancanti: {", ".join(mancanti)}. '
                          f'Trovate nel file: {", ".join(df.columns)}')

    righe = []
    for _, row in df.iterrows():
        codice = str(row.get('arcodart', '')).strip()
        if not codice or codice.lower() == 'nan':
            continue
        descrizione = str(row.get('ardesart', '') or '').strip()
        if descrizione.lower() == 'nan':
            descrizione = ''
        unita = str(row.get('arunmis1', '') or '').strip()
        if unita.lower() == 'nan':
            unita = ''
        categoria_zucchetti = str(row.get('categoria', '') or '').strip().upper()
        tipo = MAPPA_CATEGORIA_ZUCCHETTI.get(categoria_zucchetti, 'DA_CLASSIFICARE')
        righe.append({
            'codice': codice, 'descrizione': descrizione, 'unita_misura': unita[:20],
            'categoria_zucchetti': categoria_zucchetti, 'tipo_approvvigionamento': tipo,
        })
    return righe, formato


@magazzino_bp.route('/api/anagrafica_wood/importa_zucchetti', methods=['POST'])
def api_importa_anagrafica_zucchetti():
    """
    Caricamento massivo dell'ANAGRAFICA magazzino IW da un export
    Zucchetti (colonne CATEGORIA/ARCODART/ARDESART/ARUNMIS1) — SOLO
    codice/descrizione/categoria/unità di misura, MAI la quantità (vedi
    COLONNE_ZUCCHETTI_ANAGRAFICA). Due passi obbligati:
    - senza 'conferma' nel form → SOLO anteprima, nessuna scrittura:
      quanti codici nuovi, quanti già esistenti (aggiornati), quante
      categorie non riconosciute (finiscono in "Da Classificare").
    - con 'conferma'='true' → applica davvero, stesso file ricaricato
      (niente stato lato server da tenere in sincrono tra i due passi).
    UPSERT su ArticoloApprovvigionamento (tipo/unità) e
    DescrizioneCodiceWood (descrizione) — non tocca mai GiacenzaWood.
    """
    file = request.files.get('file')
    if not file:
        return jsonify({'ok': False, 'error': 'Nessun file selezionato.'}), 400
    conferma = (request.form.get('conferma') or '').lower() == 'true'

    try:
        righe, formato = _parse_import_anagrafica_zucchetti(file.read(), file.filename)
    except ValueError as e:
        return jsonify({'ok': False, 'error': str(e)}), 400

    if not righe:
        return jsonify({'ok': False, 'error': 'Nessuna riga valida trovata nel file.'}), 400

    codici = [r['codice'] for r in righe]
    esistenti = {a.codice for a in ArticoloApprovvigionamento.query.filter(ArticoloApprovvigionamento.codice.in_(codici)).all()}
    non_riconosciute = sorted({r['categoria_zucchetti'] for r in righe if r['tipo_approvvigionamento'] == 'DA_CLASSIFICARE' and r['categoria_zucchetti']})
    conteggio_per_categoria = {}
    for r in righe:
        conteggio_per_categoria[r['tipo_approvvigionamento']] = conteggio_per_categoria.get(r['tipo_approvvigionamento'], 0) + 1

    if not conferma:
        return jsonify({
            'ok': True, 'anteprima': True, 'formato_rilevato': formato,
            'totale_righe': len(righe),
            'nuovi': len([c for c in codici if c not in esistenti]),
            'aggiornati': len([c for c in codici if c in esistenti]),
            'categorie_non_riconosciute': non_riconosciute,
            'conteggio_per_categoria': {LABEL_TIPO_APPROVVIGIONAMENTO.get(t, t): n for t, n in conteggio_per_categoria.items()},
            'esempio_righe': righe[:5],
        })

    nuovi = aggiornati = 0
    for r in righe:
        a = ArticoloApprovvigionamento.query.filter_by(codice=r['codice']).first()
        if a is None:
            a = ArticoloApprovvigionamento(codice=r['codice'])
            db.session.add(a)
            nuovi += 1
        else:
            aggiornati += 1
        a.tipo_approvvigionamento = r['tipo_approvvigionamento']
        if r['unita_misura']:
            a.unita_misura = r['unita_misura']
        if r['descrizione']:
            d = DescrizioneCodiceWood.query.get(r['codice'])
            if d is None:
                db.session.add(DescrizioneCodiceWood(codice=r['codice'], descrizione=r['descrizione']))
            else:
                d.descrizione = r['descrizione']
    db.session.commit()
    return jsonify({'ok': True, 'anteprima': False, 'nuovi': nuovi, 'aggiornati': aggiornati, 'totale_righe': len(righe)})


@magazzino_bp.route('/api/anagrafica_wood/nuovo_codice', methods=['POST'])
def api_anagrafica_wood_nuovo_codice():
    """
    Caricamento manuale SINGOLO — un codice alla volta, stesso principio
    del massivo: solo codice/descrizione/categoria/unità di misura, MAI
    la quantità (si imposta con l'Inventario). Non lega il codice a una
    categoria già scelta a monte come /api/inventario/<tipo>/nuovo-codice
    (quello nasce dentro l'Inventario, già dentro un gruppo aperto) —
    qui la categoria è un campo del form, per un caricamento libero.
    """
    d = request.get_json(force=True)
    codice = (d.get('codice') or '').strip()
    descrizione = (d.get('descrizione') or '').strip()
    unita_misura = (d.get('unita_misura') or '').strip()
    tipo = (d.get('tipo_approvvigionamento') or 'DA_CLASSIFICARE').strip()
    if not codice:
        return jsonify(ok=False, error='Il codice è obbligatorio'), 400
    if tipo not in TIPI_APPROVVIGIONAMENTO:
        return jsonify(ok=False, error='Categoria non valida'), 400
    if ArticoloApprovvigionamento.query.filter_by(codice=codice).first():
        return jsonify(ok=False, error=f'Il codice "{codice}" esiste già'), 409
    db.session.add(ArticoloApprovvigionamento(codice=codice, tipo_approvvigionamento=tipo, unita_misura=unita_misura))
    if descrizione and not DescrizioneCodiceWood.query.get(codice):
        db.session.add(DescrizioneCodiceWood(codice=codice, descrizione=descrizione))
    db.session.commit()
    return jsonify(ok=True)


def _netta_e_esplodi_wood(codice, qta, giacenza_residua, out, _visitati=None, _profondita=0, _max_profondita=12, mappa=None, escludi_fabbisogno_per=None, op=None):
    if op is not None and _profondita == 0:
        # Sostituzioni materiale di QUESTO OP (vedi sostituzioni_attive)
        with sostituzioni_attive(op):
            return _netta_e_esplodi_wood(codice, qta, giacenza_residua, out, _visitati, _profondita,
                                          _max_profondita, mappa=mappa,
                                          escludi_fabbisogno_per=escludi_fabbisogno_per)
    return _netta_e_esplodi_wood_impl(codice, qta, giacenza_residua, out, _visitati, _profondita,
                                       _max_profondita, mappa=mappa, escludi_fabbisogno_per=escludi_fabbisogno_per)


def _netta_e_esplodi_wood_impl(codice, qta, giacenza_residua, out, _visitati=None, _profondita=0, _max_profondita=12, mappa=None, escludi_fabbisogno_per=None):
    """
    Esplode la distinta Iron Wood da `codice` per una quantità `qta`, NETTANDO
    ad ogni nodo contro `giacenza_residua` (dict mutabile {codice: qta libera},
    CONSUMATO in-place: chiamate successive vedono meno disponibilità — così
    più OP processati in sequenza si contendono realisticamente la stessa
    scorta, primo arrivato primo servito).
    Solo la quota MANCANTE (non coperta da giacenza) cascata sui componenti:
    un semilavorato già pronto a scorta non genera fabbisogno inutile dei
    suoi figli (ferro, laserati, ecc.).
    Accumula in `out` (dict) una riga per ogni codice toccato in QUESTA
    esplosione: {fabbisogno, usato, mancante} — sommati se il codice compare
    più volte nell'albero (es. la stessa vite in più punti).
    'mappa' opzionale (vedi _carica_mappa_distinta_base_wood): se fornita,
    evita una query per nodo — indispensabile quando si esplodono le
    distinte di molti OP nella stessa richiesta (es. Situazione Ordini di
    Produzione, Monitor Macchina).

    'escludi_fabbisogno_per': BUG CORRETTO — il primo nodo esplorato è
    SEMPRE il codice_articolo dell'OP stesso (il prodotto che quell'OP sta
    producendo), non un materiale che consuma. Senza questa esclusione,
    quel nodo veniva registrato in 'out' come qualunque altro componente:
    per un Codice Padre (es. T200) che ha un proprio OP aperto, "Impegnato"
    in Magazzino mostrava un numero anche per T200 stesso — come se l'OP
    "impegnasse" il prodotto che lui stesso sta creando. Passando qui il
    codice_articolo dell'OP, quel SINGOLO nodo di partenza (profondità 0)
    non viene registrato in 'out' — ma l'esplosione dei suoi componenti
    (i materiali che servono per PRODURLO) continua identica. Se lo stesso
    codice ricompare più sotto nell'albero come VERO componente di
    qualcos'altro (es. in un kit), quello conta regolarmente: l'esclusione
    vale solo per l'esatta chiamata di partenza.
    """
    if _visitati is None:
        _visitati = set()
    if codice in _visitati or _profondita >= _max_profondita or qta <= 0:
        return
    _visitati = _visitati | {codice}

    disponibile_prima = giacenza_residua.get(codice, 0.0)
    # REGOLA (Mauri, 12/10/2026, OP-2026-000077 PINX110: 44 finiti a magazzino scalati
    # dall'OL Saldatura, 237 -> 193): la giacenza del PRODOTTO FINITO dell'OP non
    # scala MAI quell'OP — l'OP e' produzione AGGIUNTIVA (100 pronti + nuova
    # commessa da 100 = arrivare a 200). Valgono solo i semilavorati/componenti.
    # Il nodo di partenza (profondita' 0) e' sempre il codice da PRODURRE: non si
    # netta contro la sua giacenza, ne' la consuma (resta libera per altri OP che
    # lo usano davvero come componente, es. un kit).
    if _profondita == 0:
        disponibile_prima = 0.0
    # BUG CORRETTO: se la giacenza di questo codice è NEGATIVA (es. da
    # scorrettezze storiche pregresse), min(negativo, qta) restituiva un
    # 'usato' negativo — che invece di ridurre il mancante lo FACEVA
    # AUMENTARE oltre il fabbisogno reale (600 diventava 1060, poi 1200,
    # raddoppiando via via scendendo nell'albero). Giacenza negativa deve
    # sempre contare come "zero disponibile", mai come disponibilità
    # negativa che si propaga amplificando il fabbisogno a valle.
    usato = min(max(disponibile_prima, 0.0), qta)
    if _profondita > 0:
        giacenza_residua[codice] = disponibile_prima - usato
    mancante = qta - usato

    if not (_profondita == 0 and codice == escludi_fabbisogno_per):
        riga = out.setdefault(codice, {'fabbisogno': 0.0, 'usato': 0.0, 'mancante': 0.0})
        riga['fabbisogno'] += qta
        riga['usato']      += usato
        riga['mancante']   += mancante

    if mancante <= 0:
        return
    righe_bom = _righe_bom_attive_wood(codice, mappa=mappa)
    for r in righe_bom:
        qta_figlio = (r.quantita or 1.0) * mancante
        _netta_e_esplodi_wood(r.codice_figlio, qta_figlio, giacenza_residua, out, _visitati, _profondita + 1, _max_profondita, mappa=mappa, escludi_fabbisogno_per=escludi_fabbisogno_per)


def _saldo_materiale_op(o):
    """
    Quanto materiale GREZZO/materia prima serve ANCORA per completare
    questo OP — DIVERSO da "saldo da produrre" (qta_pianificata −
    qta_buona, che riflette solo l'ULTIMA fase del ciclo, quella che rende
    il prodotto davvero finito). La materia prima invece si scarica alla
    PRIMA fase del ciclo (_e_prima_fase_del_ciclo, in produzione_pp/
    routes.py) — un codice con più fasi (es. Taglio poi Satinatura) ha già
    consumato tutta la materia prima quando Taglio è stato dichiarato
    completo, anche se Satinatura (l'ultima fase) non si è ancora mosso e
    qta_buona resta a zero.

    BUG REALE CORRETTO: la simulazione "Impegnato"/disponibilità materiale
    usava SEMPRE qta_pianificata − qta_buona per decidere quanta materia
    prima serve ancora — per un codice a più fasi, questo continuava a
    prevedere l'INTERA quantità come 'ancora da comprare' anche quando la
    prima fase aveva già scaricato tutto il necessario, perché qta_buona
    (legato all'ultima fase) non si era ancora mosso.

    Per un codice a fase singola, prima fase e ultima fase coincidono:
    stesso risultato di qta_pianificata − qta_buona, nessuna differenza —
    questa funzione è un no-op per la stragrande maggioranza dei codici,
    cambia solo quelli con più fasi e progresso parziale.
    """
    pianificata = o.qta_pianificata or 0
    prima = (CicloLavoroWood.query.filter_by(codice=o.codice_articolo)
             .order_by(CicloLavoroWood.sequenza).first())
    if not prima or not prima.centro_costo:
        return max(pianificata - (o.qta_buona or 0), 0)
    from blueprints.produzione_pp.routes import _fasi_corrispondono
    eventi = EventoConsuntivoPP.query.filter_by(op_code=o.codice, componente=None).all()
    dichiarato_prima_fase = sum(e.pezzi_buoni or 0 for e in eventi if _fasi_corrispondono(prima.centro_costo.nome, e.fase))
    return max(pianificata - dichiarato_prima_fase, 0)


def _giacenza_residua_dopo_impegni(escludi_op_id=None, mappa=None, fabbisogno_lordo_out=None):
    """
    Parte dalla giacenza fisica attuale e simula il consumo di TUTTI gli OP
    aperti (stato in STATI_CHE_IMPEGNANO), servendo PRIMA gli OP con priorità
    più alta (numero più basso), e a parità di priorità i più vecchi — così
    quando il materiale non basta per tutti, a decidere chi lo riceve per
    primo è la priorità che il capo ha impostato sull'OP (colonna PRIO in
    Ordini di Produzione), non semplicemente chi è stato creato prima.
    Ritorna il dict {codice: qta rimasta} DOPO aver tolto quanto già
    impegnato da quegli OP. 'mappa' opzionale: vedi _carica_mappa_distinta_base_wood.

    'fabbisogno_lordo_out': dict opzionale passato dal chiamante — se dato,
    viene RIEMPITO con il fabbisogno LORDO per codice (quanto viene
    richiesto dagli OP aperti, PRIMA di nettare contro la giacenza propria
    di quel nodo). Serve per "Impegnato" in Magazzino: BUG CORRETTO — prima
    'Impegnato = Stock − Residuo' faceva salire l'impegno insieme allo
    stock ogni volta che la domanda totale superava la disponibilità (es.
    editi lo stock da 5 a 20 senza nessun nuovo OP, e "Impegnato" saliva da
    5 a 20 lo stesso, perché saliva insieme a quanto stock c'era da
    "consumare" nella simulazione). Il fabbisogno lordo invece dipende SOLO
    da quanto chiedono gli OP aperti a monte nella distinta — mai dallo
    stock del nodo stesso — quindi editare lo stock a mano non lo sposta
    mai, come deve essere.
    """
    giacenza_residua = {g.codice: g.quantita for g in GiacenzaWood.query.all()}
    op_aperti = (OrdineProduzione.query.filter(OrdineProduzione.stato.in_(STATI_CHE_IMPEGNANO))
                 .order_by(*_ordine_impegno()).all())
    out_condiviso = {} if fabbisogno_lordo_out is not None else None
    for op in op_aperti:
        if escludi_op_id and op.id == escludi_op_id:
            continue
        saldo = _saldo_materiale_op(op)
        if saldo > 0:
            _netta_e_esplodi_wood(op.codice_articolo, saldo, giacenza_residua,
                                   out_condiviso if out_condiviso is not None else {}, mappa=mappa,
                                   escludi_fabbisogno_per=op.codice_articolo, op=op)
    if fabbisogno_lordo_out is not None:
        for cod, r in out_condiviso.items():
            fabbisogno_lordo_out[cod] = r['fabbisogno']
    return giacenza_residua


def impegni_op_per_codice(giacenza_iniziale=None, mappa=None):
    """
    Dettaglio degli IMPEGNI per codice: per ogni Ordine di Produzione aperto
    (STATI_CHE_IMPEGNANO, in ordine di priorità — stessa coda di
    _giacenza_residua_dopo_impegni), quanto di ogni codice serve a
    quell'OP (fabbisogno lordo), quanto è già coperto dalla giacenza
    (usato) e quanto MANCA. Somma dei 'fabbisogno' per codice = Impegnato
    di Magazzino (stessa esplosione, stesso netting).

    'giacenza_iniziale' opzionale ({codice: qta}): per simulare una
    giacenza diversa da quella attuale — es. lo Smistamento DDT la usa
    SENZA la merce del DDT stesso, per sapere a chi mancava prima che
    arrivasse.

    Ritorna {codice: [ {op_id, op_code, commessa, cliente, codice_articolo,
    descrizione_op, priorita, data_prevista, fabbisogno, coperto, mancante} ]}.
    """
    if giacenza_iniziale is None:
        giacenza = {g.codice: g.quantita for g in GiacenzaWood.query.all()}
    else:
        giacenza = dict(giacenza_iniziale)
    if mappa is None:
        mappa = _carica_mappa_distinta_base_wood()
    op_aperti = (OrdineProduzione.query.filter(OrdineProduzione.stato.in_(STATI_CHE_IMPEGNANO))
                 .order_by(*_ordine_impegno()).all())
    risultato = {}
    for op in op_aperti:
        saldo = _saldo_materiale_op(op)
        if saldo <= 0:
            continue
        out = {}
        _netta_e_esplodi_wood(op.codice_articolo, saldo, giacenza, out, mappa=mappa,
                               escludi_fabbisogno_per=op.codice_articolo, op=op)
        for cod, r in out.items():
            if r['fabbisogno'] <= 0:
                continue
            risultato.setdefault(cod, []).append({
                'op_id': op.id, 'op_code': op.codice, 'commessa': op.commessa or '',
                'cliente': op.cliente or '', 'codice_articolo': op.codice_articolo,
                'descrizione_op': op.descrizione or '', 'priorita': op.priorita,
                'data_prevista': op.data_prevista.isoformat() if op.data_prevista else None,
                'fabbisogno': round(r['fabbisogno'], 4), 'coperto': round(r['usato'], 4),
                'mancante': round(r['mancante'], 4),
            })
    return risultato


def _residuo_giacenza_progressivo(op_aperti=None, mappa=None):
    """
    Versione efficiente di _giacenza_residua_dopo_impegni pensata per essere
    chiamata UNA VOLTA SOLA per ottenere il residuo di TUTTI gli OP aperti
    insieme, invece che una volta per OP dentro un ciclo — il pattern
    "for o in ordini: _giacenza_residua_dopo_impegni(escludi_op_id=o.id)"
    è O(N²) (per ogni OP riesplode la distinta di TUTTI gli altri OP da
    zero) e con qualche decina di OP aperti porta i tempi di risposta da
    millisecondi a decine di secondi.

    Un solo passaggio in ordine di priorità: per ogni OP salva la giacenza
    residua PRIMA di servirlo (cioè dopo aver servito solo chi ha priorità
    pari o superiore ed è quindi davanti a lui in coda), poi lo consuma e
    passa al successivo. Semanticamente equivalente a "quanto materiale mi
    aspetto di trovare disponibile quando tocca a me", coerente con la stessa
    logica di priorità già usata ovunque nell'app (P1 più urgente di P9).

    Ritorna (residuo_per_op, residuo_finale): il primo è {op.id: {codice: qta
    residua prima di servire quell'OP}} per gli OP che impegnano davvero
    materiale (STATI_CHE_IMPEGNANO); il secondo è il residuo DOPO aver
    servito tutti — da usare per un OP che non impegna nulla (es. ancora
    'Creato', non rilasciato): per lui escludere se stesso è un no-op, quindi
    il suo residuo coincide con quello finale.
    """
    if op_aperti is None:
        op_aperti = (OrdineProduzione.query.filter(OrdineProduzione.stato.in_(STATI_CHE_IMPEGNANO))
                     .order_by(*_ordine_impegno()).all())
    giacenza = {g.codice: g.quantita for g in GiacenzaWood.query.all()}
    residuo_per_op = {}
    for op in op_aperti:
        residuo_per_op[op.id] = dict(giacenza)  # snapshot prima di servire QUESTO OP
        saldo = _saldo_materiale_op(op)
        if saldo > 0:
            _netta_e_esplodi_wood(op.codice_articolo, saldo, giacenza, {}, mappa=mappa, op=op)
    return residuo_per_op, giacenza


def _wip_fase_per_codice(codici=None):
    """
    {codice: {centro_costo_id: quantita}} dalle righe WipFaseWood — "WIP
    Station" (richiesta Mauri, 03/10/2026). SOLO i codici che hanno almeno
    una riga compaiono nel dict: l'ASSENZA di righe per un codice significa
    "nessuna suddivisione per fase inserita ancora", e chi usa questo dict
    (vedi _gia_disponibile_per_fase) deve allora trattare tutta la giacenza
    di quel codice come valida per ogni fase del suo ciclo — comportamento
    identico a prima dell'introduzione di questa tabella, per tutti i
    codici mono-fase (la grande maggioranza).
    """
    q = WipFaseWood.query
    if codici is not None:
        codici = list(codici)
        if not codici:
            return {}
        q = q.filter(WipFaseWood.codice.in_(codici))
    risultato = {}
    for w in q.all():
        risultato.setdefault(w.codice, {})[w.centro_costo_id] = w.quantita or 0
    return risultato


def _gia_disponibile_per_fase(codice, centro_id, gia_disponibile_flat, wip_per_codice):
    """
    Quanto della giacenza già disponibile (calcolata come sempre, a monte di
    questa funzione — impegni/priorità tra OP compresi) vale davvero come
    "già fatto" per QUESTA specifica fase (centro_id) del Ciclo di Lavoro di
    'codice'.

    BUG REALE TROVATO E CORRETTO (segnalato: PINX110/PINXTT110, Mauri
    03/10/2026): un codice con ciclo a più fasi (es. Segatrice poi
    Satinatrice) applicava la STESSA giacenza totale come "già fatto" a
    OGNI fase — con 287 pezzi totali di cui 191 già oltre la Satinatrice e
    96 fermi dopo la sola Segatrice, la Satinatrice veniva considerata
    chiusa (saldo 0) tanto quanto la Segatrice, quando in realtà mancavano
    ancora 96 pezzi da satinare. Usa le righe inserite in "WIP Station"
    (WipFaseWood, vedi _wip_fase_per_codice) per sapere quanto è fermo ad
    ALMENO questa fase: una riga registrata su una fase con sequenza >= a
    quella richiesta vale come già disponibile anche qui (chi ha già
    superato la Satinatrice, sequenza 2, ha ovviamente già superato anche
    la Segatrice, sequenza 1).

    Se per 'codice' non è stata inserita nessuna riga WIP, ritorna
    gia_disponibile_flat INVARIATO — nessun comportamento esistente cambia
    per i codici senza suddivisione per fase.

    Il risultato non supera mai gia_disponibile_flat: la suddivisione per
    fase può solo RESTRINGERE quanto già calcolato a monte (es. da impegni
    di OP a priorità più alta), mai aumentarlo.
    """
    wip_righe = wip_per_codice.get(codice)
    if not wip_righe:
        return gia_disponibile_flat
    sequenza_per_centro = {c.centro_costo_id: c.sequenza for c in
                            CicloLavoroWood.query.filter_by(codice=codice).all()}
    sequenza_richiesta = sequenza_per_centro.get(centro_id)
    if sequenza_richiesta is None:
        return gia_disponibile_flat
    totale_fase_o_oltre = sum(q for cid, q in wip_righe.items()
                               if sequenza_per_centro.get(cid, -1) >= sequenza_richiesta)
    return min(gia_disponibile_flat, totale_fase_o_oltre)


def _consuma_wip_multi_fase(codice, qta_consumata):
    """
    BUG REALE CORRETTO (segnalato da Mauri, 06/10/2026 — caso PINXTT110):
    quando la giacenza PIANA di un codice con Ciclo di Lavoro a più fasi
    viene SCARICATA perché consumata come COMPONENTE da un'altra
    dichiarazione (es. PINXTT110 consumato per produrre PINX110-A), la
    suddivisione per fase (WipFaseWood — "WIP Station") non si muoveva:
    _avanza_wip_fase_automatico sposta la WIP solo del codice che si sta
    DICHIARANDO (avanzamento tra le SUE fasi), mai di un codice consumato
    come materiale da un ALTRO codice. Risultato: la WIP restava "indietro"
    rispetto alla giacenza piana (es. Satinatrice=287 ma giacenza piana
    scesa a 250 dopo un consumo di 37 pezzi) — proprio il disallineamento
    segnalato dall'avviso "la somma inserita non coincide con la giacenza"
    sulla pagina WIP Station.

    Si consuma SEMPRE a partire dalla fase PIÙ AVANZATA del ciclo (quella
    con sequenza più alta che ha ancora pezzi): solo i pezzi che hanno
    completato l'intera lavorazione (o la fase più avanzata finora
    raggiunta) sono fisicamente pronti per essere usati come componente di
    un altro codice, quindi sono quelli "spesi" per primi — stessa logica
    di _gia_disponibile_per_fase, letta al contrario. Se quella fase da
    sola non basta (più pezzi consumati di quanti risultino completi a
    quella fase — caso limite, dato storico disallineato), scende alla
    fase precedente per il resto, senza mai portare una riga sotto zero.

    Nessun effetto per un codice mono-fase o senza Ciclo di Lavoro (niente
    da spezzare tra fasi — la sola giacenza piana resta la fonte di
    verità), né per un codice senza nessuna riga WIP ancora inserita.
    Non deve MAI bloccare lo scarico magazzino: qualunque errore resta
    qui, solo loggato (stessa cautela di _avanza_wip_fase_automatico).
    """
    if qta_consumata <= 0:
        return
    try:
        fasi = (CicloLavoroWood.query.filter_by(codice=codice)
                .order_by(CicloLavoroWood.sequenza.desc()).all())
        if len(fasi) < 2:
            return
        residuo = qta_consumata
        for f in fasi:
            if residuo <= 0:
                break
            riga = WipFaseWood.query.filter_by(codice=codice, centro_costo_id=f.centro_costo_id).first()
            if not riga or not riga.quantita:
                continue
            tolto = min(riga.quantita, residuo)
            riga.quantita = max(riga.quantita - tolto, 0)
            riga.aggiornato_il = datetime.utcnow()
            residuo -= tolto
    except Exception as e:
        log(f'AVVISO consumo automatico WIP per fase non riuscito — {codice}: {e}')


@magazzino_bp.route('/api/fabbisogno_disponibilita')
def api_fabbisogno_disponibilita():
    """
    Controllo scorta per un codice+quantità (tipicamente l'OP che si sta per
    creare, o un OP esistente da verificare): per ogni componente toccato
    dall'esplosione, mostra Giacenza fisica, Già impegnato da altri OP aperti,
    Disponibile, Fabbisogno di QUESTO OP, Mancante da acquistare/produrre.
    Parametri: ?codice=...&qta=...  oppure ?op_id=... (usa l'OP esistente,
    escludendolo dal calcolo di "già impegnato" per non contare se stesso).
    """
    codice = (request.args.get('codice') or '').strip()
    qta_str = request.args.get('qta')
    op_id = request.args.get('op_id', type=int)

    if op_id:
        op = OrdineProduzione.query.get_or_404(op_id)
        codice = op.codice_articolo
        qta = _saldo_materiale_op(op)
    else:
        if not codice:
            return jsonify({'errore': True, 'messaggio': 'Specificare "codice" e "qta", oppure "op_id"'}), 400
        try:
            qta = float(qta_str)
        except (TypeError, ValueError):
            return jsonify({'errore': True, 'messaggio': 'Quantità non valida'}), 400

    giacenza_iniziale = {g.codice: g.quantita for g in GiacenzaWood.query.all()}
    giacenza_residua = _giacenza_residua_dopo_impegni(escludi_op_id=op_id)
    disponibile_prima_di_questo = dict(giacenza_residua)

    righe = {}
    if qta > 0 and codice:
        _netta_e_esplodi_wood(codice, qta, giacenza_residua, righe, escludi_fabbisogno_per=codice,
                              op=(OrdineProduzione.query.get(op_id) if op_id else None))

    risultato = []
    for cod, r in righe.items():
        giacenza_tot = giacenza_iniziale.get(cod, 0.0)
        disponibile = disponibile_prima_di_questo.get(cod, 0.0)
        gia_impegnato = giacenza_tot - disponibile
        risultato.append({
            'codice':              cod,
            'giacenza':            round(giacenza_tot, 3),
            'gia_impegnato':       round(max(gia_impegnato, 0), 3),
            'disponibile':         round(max(disponibile, 0), 3),
            'fabbisogno_nuovo_op': round(r['fabbisogno'], 3),
            'mancante':            round(r['mancante'], 3),
        })
    risultato.sort(key=lambda x: (-x['mancante'], x['codice']))
    return jsonify({'codice': codice, 'qta': qta, 'righe': risultato})


# ══════════════════════════════════════════════════════════════════════════════
#  CODICI PADRE DISPONIBILI — per il widget di selezione nella pagina Ordini di
#  Produzione: elenca SOLO i codici che sono "padre" in distinta_base_wood
#  (cioè prodotti finiti Iron Wood con una distinta associata), non un
#  qualsiasi codice del magazzino condiviso.
# ══════════════════════════════════════════════════════════════════════════════
@magazzino_bp.route('/api/codici_padre_wood')
def api_codici_padre_wood():
    """Solo codici PADRE della distinta Iron Wood — presi da IronProduction, nessuna dipendenza da MasterLogistic.
    Include la descrizione (ArticoloML, con fallback su DescrizioneCodiceWood — stesso pattern già usato altrove
    per i codici Iron Wood) così il form Nuovo Ordine di Produzione può auto-compilarla appena si sceglie il codice,
    senza doverla scrivere a mano."""
    codici = [row[0] for row in db.session.query(DistintaBaseWood.codice_padre).distinct()
              .order_by(DistintaBaseWood.codice_padre).all()]
    descr_map = {}
    if codici:
        try:
            for a in ArticoloML.query.filter(ArticoloML.sku.in_(codici)).all():
                if a.descrizione:
                    descr_map[a.sku] = a.descrizione
        except Exception:
            db.session.rollback()
        codici_senza = [c for c in codici if c not in descr_map]
        if codici_senza:
            for d in DescrizioneCodiceWood.query.filter(DescrizioneCodiceWood.codice.in_(codici_senza)).all():
                if d.descrizione:
                    descr_map[d.codice] = d.descrizione
    return jsonify([{'codice': c, 'descrizione': descr_map.get(c, '')} for c in codici])


# ══════════════════════════════════════════════════════════════════════════════
#  TUTTI I CODICI IRON WOOD (padre + figlio) — usati per il popup Ciclo di
#  Lavoro. Presi solo da IronProduction, nessuna dipendenza da MasterLogistic.
# ══════════════════════════════════════════════════════════════════════════════
@magazzino_bp.route('/api/codici_wood_tutti')
def api_codici_wood_tutti():
    padri  = {row[0] for row in db.session.query(DistintaBaseWood.codice_padre).distinct().all()}
    figli  = {row[0] for row in db.session.query(DistintaBaseWood.codice_figlio).distinct().all()}
    codici = sorted(padri | figli)
    return jsonify([{'codice': c, 'e_padre': c in padri} for c in codici])


@magazzino_bp.route('/api/ricerca_materiale_wood')
def api_ricerca_materiale_wood():
    """
    Menù a ricerca intelligente per la scelta del codice materiale (usato
    nella maschera di conferma Dichiarazione di Produzione, per sostituire o
    aggiungere un codice — es. era finito il ferro sp.3, si è usato lo
    sp.4): cerca su CODICE o DESCRIZIONE, case-insensitive, in ArticoloML
    (fonte principale, con stock) e — per i codici che ArticoloML non
    conosce ancora — nella riserva locale DescrizioneCodiceWood (da
    caricamento massivo Zucchetti). Query vuota o troppo corta (<2 caratteri)
    non esegue nulla lato server: la UI mostra un elenco iniziale limitato
    solo su focus, per non restituire l'intero catalogo articoli.
    """
    q = (request.args.get('q') or '').strip()
    if len(q) < 2:
        return jsonify([])
    like = f'%{q}%'
    risultati = {}
    try:
        for a in (ArticoloML.query
                  .filter(db.or_(ArticoloML.sku.ilike(like), ArticoloML.descrizione.ilike(like)))
                  .order_by(ArticoloML.sku).limit(30).all()):
            risultati[a.sku] = {'codice': a.sku, 'descrizione': a.descrizione or '', 'stock': a.stock}
    except Exception:
        db.session.rollback()
    if len(risultati) < 30:
        gia_visti = set(risultati.keys())
        for d in (DescrizioneCodiceWood.query
                  .filter(db.or_(DescrizioneCodiceWood.codice.ilike(like), DescrizioneCodiceWood.descrizione.ilike(like)))
                  .filter(~DescrizioneCodiceWood.codice.in_(gia_visti) if gia_visti else True)
                  .order_by(DescrizioneCodiceWood.codice).limit(30 - len(risultati)).all()):
            risultati[d.codice] = {'codice': d.codice, 'descrizione': d.descrizione or '', 'stock': None}
    q_lower = q.lower()
    lista = list(risultati.values())
    lista.sort(key=lambda r: (0 if r['codice'].lower().startswith(q_lower) else 1, r['codice']))
    return jsonify(lista[:30])


# ══════════════════════════════════════════════════════════════════════════════
#  CENTRI DI COSTO / REPARTI IRON WOOD — macchine (piegatrice, sega,
#  foratura...) o lavorazioni esterne (verniciatura esterna, piega esterna).
#  Prerequisito dei Cicli di Lavoro: ogni fase del ciclo punta a uno di questi.
# ══════════════════════════════════════════════════════════════════════════════
@magazzino_bp.route('/api/centri_costo_wood')
def api_centri_costo_lista():
    righe = CentroCostoWood.query.order_by(CentroCostoWood.nome).all()
    return jsonify([{
        'id': c.id, 'nome': c.nome, 'esterno': c.esterno,
        'costo_orario': c.costo_orario or 0, 'note': c.note,
        'attivo': c.attivo if c.attivo is not None else True,
        'reparto_gruppo': c.reparto_gruppo or '',
        'escluso_da_monitor_produzione': c.escluso_da_monitor_produzione or False,
        'tariffa_manodopera_diretta_oraria': c.tariffa_manodopera_diretta_oraria or 0,
    } for c in righe])


@magazzino_bp.route('/api/centri_costo_wood', methods=['POST'])
def api_centri_costo_crea():
    d = request.get_json(force=True)
    nome = (d.get('nome') or '').strip()
    if not nome:
        return jsonify({'errore': True, 'messaggio': 'Il nome del reparto/centro di costo è obbligatorio'}), 400
    esistente = CentroCostoWood.query.filter(db.func.lower(CentroCostoWood.nome) == nome.lower()).first()
    if esistente:
        return jsonify({'errore': True, 'messaggio': f'Esiste già un centro di costo chiamato "{nome}"'}), 409
    try:
        costo_orario = float(d.get('costo_orario') or 0)
    except (TypeError, ValueError):
        return jsonify({'errore': True, 'messaggio': 'Costo orario non valido'}), 400
    c = CentroCostoWood(nome=nome, esterno=bool(d.get('esterno')), costo_orario=costo_orario,
                         note=(d.get('note') or '').strip())
    db.session.add(c)
    db.session.commit()
    return jsonify({'ok': True, 'id': c.id})


@magazzino_bp.route('/api/centri_costo_wood/<int:cid>', methods=['PUT'])
def api_centri_costo_modifica(cid):
    c = CentroCostoWood.query.get_or_404(cid)
    d = request.get_json(force=True)
    if 'costo_orario' in d:
        try:
            c.costo_orario = float(d.get('costo_orario') or 0)
        except (TypeError, ValueError):
            return jsonify({'errore': True, 'messaggio': 'Costo orario non valido'}), 400
    if 'esterno' in d:
        c.esterno = bool(d.get('esterno'))
    if 'escluso_da_monitor_produzione' in d:
        c.escluso_da_monitor_produzione = bool(d.get('escluso_da_monitor_produzione'))
    if 'note' in d:
        c.note = (d.get('note') or '').strip()
    db.session.commit()
    return jsonify({'ok': True})


@magazzino_bp.route('/api/centri_costo_wood/<int:cid>', methods=['DELETE'])
def api_centri_costo_elimina(cid):
    c = CentroCostoWood.query.get_or_404(cid)
    in_uso = CicloLavoroWood.query.filter_by(centro_costo_id=cid).count()
    if in_uso:
        return jsonify({'errore': True, 'messaggio': f'Impossibile eliminare: usato in {in_uso} fase/i di ciclo di lavoro'}), 409
    db.session.delete(c)
    db.session.commit()
    return jsonify({'ok': True})


# ══════════════════════════════════════════════════════════════════════════════
#  CONFIGURAZIONE DETTAGLIATA CENTRO DI COSTO — anagrafica estesa, capacità/
#  driver, costi pianificati storicizzati, tariffa calcolata. Il valore
#  calcolato viene scritto in CentroCostoWood.costo_orario /
#  tariffa_manodopera_diretta_oraria: tutto il resto del programma (Costo
#  Standard, Cicli di Lavoro) continua a leggere solo quei due campi, senza
#  bisogno di modifiche altrove — retrocompatibile con l'inserimento manuale
#  rapido già esistente, che resta comunque possibile in qualunque momento.
# ══════════════════════════════════════════════════════════════════════════════
def _ore_pratiche_pianificate(c):
    """Capacità pratica: ore teoriche × risorse equivalenti × efficienza%. None se non calcolabile (per non dividere per zero)."""
    if not c.ore_teoriche_periodo or c.ore_teoriche_periodo <= 0:
        return None
    n_risorse = c.n_risorse_equivalenti if c.n_risorse_equivalenti and c.n_risorse_equivalenti > 0 else 1
    pct = c.pct_efficienza if c.pct_efficienza is not None else 100
    return c.ore_teoriche_periodo * n_risorse * (pct / 100.0)


def _costi_pianificati_correnti(centro_costo_id):
    """Le voci di costo pianificato ATTUALMENTE valide (valido_al IS NULL) per un centro."""
    return (CostoPianificatoCentroWood.query
            .filter_by(centro_costo_id=centro_costo_id, valido_al=None)
            .order_by(CostoPianificatoCentroWood.voce).all())


@magazzino_bp.route('/api/centri_costo_wood/<int:cid>/configurazione')
def api_centro_costo_configurazione(cid):
    c = CentroCostoWood.query.get_or_404(cid)
    correnti = _costi_pianificati_correnti(cid)
    storico = (CostoPianificatoCentroWood.query.filter_by(centro_costo_id=cid)
               .order_by(CostoPianificatoCentroWood.voce, CostoPianificatoCentroWood.valido_dal.desc()).all())
    ore_pratiche = _ore_pratiche_pianificate(c)
    totale_costi_centro = sum(v.importo for v in correnti if v.voce != 'manodopera_diretta')
    costo_manodopera = sum(v.importo for v in correnti if v.voce == 'manodopera_diretta')
    tariffa_centro_calcolata = round(totale_costi_centro / ore_pratiche, 4) if ore_pratiche else None
    tariffa_manodopera_calcolata = round(costo_manodopera / ore_pratiche, 4) if ore_pratiche else None

    return jsonify({
        'id': c.id, 'nome': c.nome, 'esterno': c.esterno, 'note': c.note,
        'reparto_gruppo': c.reparto_gruppo, 'attivo': c.attivo,
        'escluso_da_monitor_produzione': c.escluso_da_monitor_produzione,
        'fornitore_esterno': c.fornitore_esterno, 'tariffa_esterna': c.tariffa_esterna,
        'lead_time_esterno_giorni': c.lead_time_esterno_giorni,
        'lead_time_esterno_manuale': bool(c.lead_time_esterno_manuale),
        'lead_time_esterno_n_osservazioni': c.lead_time_esterno_n_osservazioni or 0,
        'driver_attivita': c.driver_attivita, 'n_risorse_equivalenti': c.n_risorse_equivalenti,
        'ore_teoriche_periodo': c.ore_teoriche_periodo, 'pct_efficienza': c.pct_efficienza,
        'periodo_riferimento': c.periodo_riferimento,
        'costo_orario_attuale': c.costo_orario,
        'tariffa_manodopera_diretta_oraria_attuale': c.tariffa_manodopera_diretta_oraria,
        'ore_pratiche_pianificate': round(ore_pratiche, 4) if ore_pratiche else None,
        'totale_costi_centro_correnti': round(totale_costi_centro, 4),
        'totale_manodopera_diretta_corrente': round(costo_manodopera, 4),
        'tariffa_centro_calcolata': tariffa_centro_calcolata,
        'tariffa_manodopera_calcolata': tariffa_manodopera_calcolata,
        'costi_pianificati_correnti': [{
            'id': v.id, 'voce': v.voce, 'importo': v.importo,
            'valido_dal': v.valido_dal.isoformat() if v.valido_dal else None, 'note': v.note,
        } for v in correnti],
        'storico_costi_pianificati': [{
            'id': v.id, 'voce': v.voce, 'importo': v.importo,
            'valido_dal': v.valido_dal.isoformat() if v.valido_dal else None,
            'valido_al': v.valido_al.isoformat() if v.valido_al else None, 'note': v.note,
        } for v in storico],
        'voci_disponibili': VOCI_COSTO_PIANIFICATO_WOOD,
        'driver_disponibili': DRIVER_ATTIVITA_WOOD,
    })


@magazzino_bp.route('/api/centri_costo_wood/<int:cid>/configurazione', methods=['PUT'])
def api_centro_costo_configurazione_salva(cid):
    c = CentroCostoWood.query.get_or_404(cid)
    d = request.get_json(force=True)
    try:
        if 'esterno' in d: c.esterno = bool(d['esterno'])
        if 'attivo' in d: c.attivo = bool(d['attivo'])
        if 'escluso_da_monitor_produzione' in d: c.escluso_da_monitor_produzione = bool(d['escluso_da_monitor_produzione'])
        if 'reparto_gruppo' in d: c.reparto_gruppo = (d.get('reparto_gruppo') or '').strip()
        if 'note' in d: c.note = (d.get('note') or '').strip()
        if 'fornitore_esterno' in d: c.fornitore_esterno = (d.get('fornitore_esterno') or '').strip()
        if 'tariffa_esterna' in d:
            v = d.get('tariffa_esterna')
            c.tariffa_esterna = float(v) if v not in (None, '') else None
            if c.tariffa_esterna is not None and c.tariffa_esterna < 0:
                return jsonify({'errore': True, 'messaggio': 'La tariffa esterna non può essere negativa'}), 400
        if 'lead_time_esterno_giorni' in d:
            v = d.get('lead_time_esterno_giorni')
            c.lead_time_esterno_giorni = float(v) if v not in (None, '') else None
            if c.lead_time_esterno_giorni is not None and c.lead_time_esterno_giorni < 0:
                return jsonify({'errore': True, 'messaggio': 'Il lead time non può essere negativo'}), 400
        if 'lead_time_esterno_manuale' in d:
            c.lead_time_esterno_manuale = bool(d['lead_time_esterno_manuale'])
        if 'driver_attivita' in d:
            driver = d.get('driver_attivita')
            if driver not in DRIVER_ATTIVITA_WOOD:
                return jsonify({'errore': True, 'messaggio': 'Driver di attività non valido'}), 400
            c.driver_attivita = driver
        if 'n_risorse_equivalenti' in d:
            c.n_risorse_equivalenti = float(d.get('n_risorse_equivalenti') or 1)
            if c.n_risorse_equivalenti <= 0:
                return jsonify({'errore': True, 'messaggio': 'Il numero di risorse equivalenti deve essere maggiore di zero'}), 400
        if 'ore_teoriche_periodo' in d:
            c.ore_teoriche_periodo = float(d.get('ore_teoriche_periodo') or 0)
            if c.ore_teoriche_periodo < 0:
                return jsonify({'errore': True, 'messaggio': 'Le ore teoriche non possono essere negative'}), 400
        if 'pct_efficienza' in d:
            c.pct_efficienza = float(d.get('pct_efficienza') or 0)
            if not (0 <= c.pct_efficienza <= 100):
                return jsonify({'errore': True, 'messaggio': "L'efficienza deve essere tra 0 e 100%"}), 400
        if 'periodo_riferimento' in d:
            periodo = d.get('periodo_riferimento')
            if periodo not in ('settimanale', 'mensile', 'annuale'):
                return jsonify({'errore': True, 'messaggio': 'Periodo di riferimento non valido'}), 400
            c.periodo_riferimento = periodo
    except (TypeError, ValueError):
        return jsonify({'errore': True, 'messaggio': 'Valore numerico non valido'}), 400
    db.session.commit()
    return jsonify({'ok': True})


@magazzino_bp.route('/api/centri_costo_wood/<int:cid>/costi_pianificati', methods=['POST'])
def api_centro_costo_costo_pianificato_upsert(cid):
    """
    Imposta l'importo corrente di una voce di costo pianificato. Se la voce
    esiste già con un importo diverso, chiude la riga corrente (valido_al =
    oggi) e ne apre una nuova — non sovrascrive mai un valore storico.
    Se l'importo è identico a quello già corrente, non fa nulla (evita righe
    duplicate inutili quando si preme salva senza cambiare niente).
    """
    CentroCostoWood.query.get_or_404(cid)
    d = request.get_json(force=True)
    voce = d.get('voce')
    if voce not in VOCI_COSTO_PIANIFICATO_WOOD:
        return jsonify({'errore': True, 'messaggio': 'Voce di costo non valida'}), 400
    try:
        importo = float(d.get('importo'))
    except (TypeError, ValueError):
        return jsonify({'errore': True, 'messaggio': 'Importo non valido'}), 400
    if importo < 0:
        return jsonify({'errore': True, 'messaggio': "L'importo non può essere negativo"}), 400
    note = (d.get('note') or '').strip()

    oggi = date.today()
    corrente = CostoPianificatoCentroWood.query.filter_by(centro_costo_id=cid, voce=voce, valido_al=None).first()
    if corrente and corrente.importo == importo and corrente.note == note:
        return jsonify({'ok': True, 'invariato': True})
    if corrente:
        corrente.valido_al = oggi
    nuova = CostoPianificatoCentroWood(centro_costo_id=cid, voce=voce, importo=importo,
                                        valido_dal=oggi, note=note)
    db.session.add(nuova)
    db.session.commit()
    return jsonify({'ok': True, 'id': nuova.id})


@magazzino_bp.route('/api/centri_costo_wood/<int:cid>/calcola_tariffa', methods=['POST'])
def api_centro_costo_calcola_tariffa(cid):
    """
    Calcola la tariffa oraria dai costi pianificati correnti / capacità
    pratica, e la SALVA in costo_orario (+ tariffa_manodopera_diretta_oraria) —
    da quel momento il motore di Costo Standard la usa automaticamente, senza
    bisogno di ricalcolare nient'altro a mano.
    """
    c = CentroCostoWood.query.get_or_404(cid)
    ore_pratiche = _ore_pratiche_pianificate(c)
    if not ore_pratiche:
        return jsonify({'errore': True,
                        'messaggio': 'Capacità pratica non calcolabile: imposta "Ore teoriche periodo" (> 0) nella scheda del centro.'}), 400
    correnti = _costi_pianificati_correnti(cid)
    if not correnti:
        return jsonify({'errore': True,
                        'messaggio': 'Nessun costo pianificato inserito per questo centro — aggiungine almeno uno prima di calcolare la tariffa.'}), 400
    totale_costi_centro = sum(v.importo for v in correnti if v.voce != 'manodopera_diretta')
    costo_manodopera = sum(v.importo for v in correnti if v.voce == 'manodopera_diretta')
    c.costo_orario = round(totale_costi_centro / ore_pratiche, 4)
    c.tariffa_manodopera_diretta_oraria = round(costo_manodopera / ore_pratiche, 4)
    db.session.commit()
    return jsonify({'ok': True, 'costo_orario': c.costo_orario,
                    'tariffa_manodopera_diretta_oraria': c.tariffa_manodopera_diretta_oraria,
                    'ore_pratiche_pianificate': round(ore_pratiche, 4)})


# ══════════════════════════════════════════════════════════════════════════════
#  CICLI DI LAVORO IRON WOOD — sequenza di reparti (con produttività oraria
#  specifica) per un codice padre O figlio della distinta Iron Wood.
# ══════════════════════════════════════════════════════════════════════════════
def _ciclo_riga(r):
    return {
        'id': r.id, 'codice': r.codice, 'sequenza': r.sequenza,
        'centro_costo_id': r.centro_costo_id,
        'centro_costo_nome': r.centro_costo.nome if r.centro_costo else '',
        'centro_costo_esterno': r.centro_costo.esterno if r.centro_costo else False,
        'produttivita_oraria': r.produttivita_oraria, 'scarto_max_pct': r.scarto_max_pct, 'note': r.note,
        'produttivita_oraria_manuale': bool(r.produttivita_oraria_manuale),
        'produttivita_pezzi_osservati': r.produttivita_pezzi_osservati or 0,
        'lotto_trasferimento_minimo': r.lotto_trasferimento_minimo,
    }


@magazzino_bp.route('/api/ciclo_lavoro_wood')
def api_ciclo_lavoro_lista():
    codice_filtro = request.args.get('codice', '').strip()
    codici_filtro = request.args.get('codici', '').strip()
    q = CicloLavoroWood.query
    if codice_filtro:
        q = q.filter_by(codice=codice_filtro)
    elif codici_filtro:
        lista = [c.strip() for c in codici_filtro.split(',') if c.strip()]
        q = q.filter(CicloLavoroWood.codice.in_(lista))
    righe = q.order_by(CicloLavoroWood.codice, CicloLavoroWood.sequenza).all()
    return jsonify([_ciclo_riga(r) for r in righe])


@magazzino_bp.route('/api/ciclo_lavoro_wood', methods=['POST'])
def api_ciclo_lavoro_crea():
    d = request.get_json(force=True)
    codice = (d.get('codice') or '').strip()
    if not codice:
        return jsonify({'errore': True, 'messaggio': 'Il codice è obbligatorio'}), 400
    try:
        sequenza = int(d.get('sequenza'))
    except (TypeError, ValueError):
        return jsonify({'errore': True, 'messaggio': 'La sequenza deve essere un numero intero'}), 400
    try:
        centro_costo_id = int(d.get('centro_costo_id'))
    except (TypeError, ValueError):
        return jsonify({'errore': True, 'messaggio': 'Seleziona un reparto/centro di costo'}), 400
    if not CentroCostoWood.query.get(centro_costo_id):
        return jsonify({'errore': True, 'messaggio': 'Reparto/centro di costo non trovato'}), 404
    try:
        produttivita = float(d.get('produttivita_oraria') or 0)
    except (TypeError, ValueError):
        return jsonify({'errore': True, 'messaggio': 'La produttività oraria deve essere un numero'}), 400
    if produttivita <= 0:
        # BUG REALE CORRETTO: prima si poteva salvare una fase senza
        # nessuna produttività (0 o vuoto) — il Gantt/Avanzamento
        # Commesse per quella fase calcolava sempre 0 ore necessarie,
        # 0 giorni di carico: la fase restava invisibile a tutta la
        # pianificazione, senza nemmeno un errore chiaro al momento del
        # salvataggio. Ora è obbligatoria una stima, anche approssimativa
        # (senza ancora lo storico) — si affina da sola più avanti se non
        # viene bloccata a mano (produttivita_oraria_manuale).
        return jsonify({'errore': True, 'messaggio':
            "Serve una stima dei pezzi/ora, anche approssimativa se non hai ancora lo storico — "
            "senza questo dato la fase resta invisibile al Gantt (calcolerebbe sempre 0 giorni di carico)."}), 400
    try:
        scarto_max_pct = float(d['scarto_max_pct']) if d.get('scarto_max_pct') not in (None, '') else None
    except (TypeError, ValueError):
        return jsonify({'errore': True, 'messaggio': 'Lo scarto massimo deve essere un numero'}), 400
    try:
        lotto_trasferimento_minimo = int(d['lotto_trasferimento_minimo']) if d.get('lotto_trasferimento_minimo') not in (None, '') else None
    except (TypeError, ValueError):
        return jsonify({'errore': True, 'messaggio': 'Il lotto di trasferimento deve essere un numero intero'}), 400
    if lotto_trasferimento_minimo is not None and lotto_trasferimento_minimo <= 0:
        return jsonify({'errore': True, 'messaggio': 'Il lotto di trasferimento deve essere maggiore di zero'}), 400

    esistente = CicloLavoroWood.query.filter_by(codice=codice, sequenza=sequenza).first()
    manuale = bool(d.get('produttivita_oraria_manuale'))
    if esistente:
        # aggiorna la fase esistente invece di duplicarla (stesso codice+sequenza)
        esistente.centro_costo_id = centro_costo_id
        esistente.produttivita_oraria = produttivita
        esistente.produttivita_oraria_manuale = manuale
        esistente.scarto_max_pct = scarto_max_pct
        esistente.lotto_trasferimento_minimo = lotto_trasferimento_minimo
        esistente.note = (d.get('note') or '').strip()
        db.session.commit()
        return jsonify({'ok': True, 'id': esistente.id, 'aggiornata': True})

    r = CicloLavoroWood(codice=codice, sequenza=sequenza, centro_costo_id=centro_costo_id,
                         produttivita_oraria=produttivita, produttivita_oraria_manuale=manuale,
                         scarto_max_pct=scarto_max_pct, lotto_trasferimento_minimo=lotto_trasferimento_minimo,
                         note=(d.get('note') or '').strip())
    db.session.add(r)
    db.session.commit()
    return jsonify({'ok': True, 'id': r.id, 'aggiornata': False})


@magazzino_bp.route('/api/ciclo_lavoro_wood/<int:rid>', methods=['DELETE'])
def api_ciclo_lavoro_elimina(rid):
    r = CicloLavoroWood.query.get_or_404(rid)
    db.session.delete(r)
    db.session.commit()
    return jsonify({'ok': True})


# ══════════════════════════════════════════════════════════════════════════════
#  COSTO STANDARD IRON WOOD — logica SAP: Materiali (BOM ricorsiva) +
#  Lavorazione (Routing/Ciclo di Lavoro) + Overhead (% su materiali+lavorazione).
#  Un codice foglia (classificato come materia prima/componente
#  acquisto/laserato in ArticoloApprovvigionamento) non ha BOM/routing sotto:
#  il suo costo standard è semplicemente il prezzo d'acquisto registrato.
# ══════════════════════════════════════════════════════════════════════════════
def _overhead_pct():
    """LEGACY — mantenuta solo per non rompere eventuali chiamate esterne, non più usata dal motore di calcolo."""
    imp = ImpostazioneCostoWood.query.first()
    return imp.aliquota_overhead_pct if imp else 0


def _overhead_pct_materiali():
    imp = ImpostazioneCostoWood.query.first()
    return imp.aliquota_overhead_materiali_pct if imp else 0


def _overhead_pct_produzione():
    imp = ImpostazioneCostoWood.query.first()
    return imp.aliquota_overhead_produzione_pct if imp else 0


def _calcola_costo_standard(codice, _visitati=None, _cache=None, _profondita=0, _max_profondita=15):
    """
    Ricorsivo bottom-up, logica SAP: Materiali + Lavorazione (SOLO macchina/
    reparto) + Manodopera diretta (tariffa propria, separata) + Overhead a
    DUE basi distinte — Overhead Materiali (% su costo_materiali) e Overhead
    Produzione (% su costo_lavorazione + costo_manodopera). Le due aliquote
    si applicano ad OGNI livello della distinta: un semilavorato porta il
    proprio overhead già dentro il suo costo_totale, e quando diventa
    "materiale" del prodotto sopra, l'overhead materiali del padre si
    riapplica su di lui — è corretto, è così anche in SAP.
    Ritorna sempre le stesse chiavi anche in caso di ciclo nella distinta o
    profondità eccessiva. 'codici_senza_costo': i codici foglia nell'albero
    classificati ma senza prezzo — il contributo è 0 per necessità di
    calcolo, il totale va considerato NON AFFIDABILE finché non si registra
    il prezzo: non inventiamo mai un valore, lo segnaliamo sempre.
    """
    vuoto = {'costo_materiali': 0.0, 'costo_lavorazione': 0.0, 'costo_manodopera': 0.0,
             'costo_overhead': 0.0, 'costo_overhead_materiali': 0.0, 'costo_overhead_produzione': 0.0,
             'costo_totale': 0.0, 'ore_manodopera_standard': 0.0, 'codici_senza_costo': set()}
    if _visitati is None:
        _visitati = set()
    if _cache is None:
        _cache = {}
    if codice in _cache:
        return _cache[codice]
    if codice in _visitati or _profondita >= _max_profondita:
        return vuoto
    _visitati = _visitati | {codice}

    approvv = ArticoloApprovvigionamento.query.filter_by(codice=codice).first()
    if approvv and approvv.tipo_approvvigionamento != 'DA_CLASSIFICARE':
        if approvv.costo_acquisto_standard is None:
            risultato = dict(vuoto); risultato['codici_senza_costo'] = {codice}
        else:
            prezzo = round(approvv.costo_acquisto_standard, 4)
            risultato = dict(vuoto); risultato['costo_materiali'] = prezzo; risultato['costo_totale'] = prezzo
        _cache[codice] = risultato
        return risultato

    costo_materiali = 0.0
    ore_materiali = 0.0
    codici_senza_costo = set()
    for r in _righe_bom_attive_wood(codice):
        sub = _calcola_costo_standard(r.codice_figlio, _visitati, _cache, _profondita + 1, _max_profondita)
        costo_materiali += sub['costo_totale'] * (r.quantita or 1.0)
        ore_materiali += sub['ore_manodopera_standard'] * (r.quantita or 1.0)
        codici_senza_costo |= sub['codici_senza_costo']

    costo_lavorazione = 0.0    # SOLO macchina/reparto (costo_orario, esclusa manodopera)
    costo_manodopera = 0.0     # manodopera diretta, tariffa propria (tariffa_manodopera_diretta_oraria)
    ore_dirette = 0.0
    for f in CicloLavoroWood.query.filter_by(codice=codice).all():
        if f.produttivita_oraria and f.produttivita_oraria > 0 and f.centro_costo:
            ore_fase = 1.0 / f.produttivita_oraria
            ore_dirette += ore_fase
            costo_lavorazione += ore_fase * (f.centro_costo.costo_orario or 0)
            costo_manodopera += ore_fase * (f.centro_costo.tariffa_manodopera_diretta_oraria or 0)

    oh_materiali_pct = _overhead_pct_materiali()
    oh_produzione_pct = _overhead_pct_produzione()
    costo_overhead_materiali = costo_materiali * (oh_materiali_pct / 100.0)
    costo_overhead_produzione = (costo_lavorazione + costo_manodopera) * (oh_produzione_pct / 100.0)
    costo_overhead = costo_overhead_materiali + costo_overhead_produzione
    costo_totale = costo_materiali + costo_lavorazione + costo_manodopera + costo_overhead

    risultato = {
        'costo_materiali':           round(costo_materiali, 4),
        'costo_lavorazione':         round(costo_lavorazione, 4),
        'costo_manodopera':          round(costo_manodopera, 4),
        'costo_overhead':            round(costo_overhead, 4),
        'costo_overhead_materiali':  round(costo_overhead_materiali, 4),
        'costo_overhead_produzione': round(costo_overhead_produzione, 4),
        'costo_totale':              round(costo_totale, 4),
        'ore_manodopera_standard':   round(ore_dirette + ore_materiali, 4),
        'codici_senza_costo':        codici_senza_costo,
    }
    _cache[codice] = risultato
    return risultato


def _costo_standard_serializzabile(r):
    """Converte il dict di _calcola_costo_standard in una forma JSON-friendly (set -> list ordinata)."""
    out = dict(r)
    out['codici_senza_costo'] = sorted(r.get('codici_senza_costo', set()))
    out['completo'] = len(out['codici_senza_costo']) == 0
    return out


def _valore_wip_a_fase(codice, centro_costo_id):
    """
    Costo standard CONGELATO (richiesta Mauri, 03/10/2026: "ci servirà per
    calcolare le scorte finali") accumulato per 1 pezzo di 'codice' fermo
    ALMENO alla fase 'centro_costo_id' — materiali per intero (si consumano
    alla prima fase, quindi pesano su ogni fase successiva) + lavorazione/
    manodopera/overhead SOLO delle fasi già fatte fino a qui, non di quelle
    ancora da fare. Stessa filosofia di LegameCostoStandardOrdineWood: usa
    l'ULTIMA versione di Costo Standard SALVATA per quel codice (le tariffe
    congelate in quel momento, CostoStandardVersioneFaseWood), non le
    tariffe correnti di CentroCostoWood — un conguaglio tariffe si vede solo
    al prossimo "Ricalcola e salva" di quel codice, non istante per istante.

    Ritorna (valore_unitario, versione_id) — (None, None) se per 'codice'
    non è mai stato salvato un Costo Standard: niente da cui valorizzare,
    non si inventa un numero (stessa filosofia di 'codici_senza_costo' in
    _calcola_costo_standard — si segnala, non si stima).

    La sequenza che identifica "fino a quale fase" è quella ATTUALE del
    Ciclo di Lavoro (CicloLavoroWood) — se il ciclo è cambiato DOPO l'ultimo
    salvataggio del Costo Standard, il confronto può non essere più esatto:
    rischio accettato, stesso compromesso di ogni dato "congelato" nell'app
    (si aggiorna solo ricalcolando lo standard, mai da solo).
    """
    sequenza_richiesta = (CicloLavoroWood.query
                           .filter_by(codice=codice, centro_costo_id=centro_costo_id)
                           .with_entities(CicloLavoroWood.sequenza).scalar())
    if sequenza_richiesta is None:
        return None, None
    versione = (CostoStandardVersioneWood.query.filter_by(codice=codice)
                .order_by(CostoStandardVersioneWood.versione.desc()).first())
    if not versione:
        return None, None

    lavorazione_cum = manodopera_cum = 0.0
    for f in versione.fasi:
        if f.sequenza is not None and f.sequenza <= sequenza_richiesta and f.produttivita_oraria_congelata:
            ore_pz = 1.0 / f.produttivita_oraria_congelata
            lavorazione_cum += ore_pz * (f.costo_orario_congelato or 0)
            manodopera_cum += ore_pz * (f.tariffa_manodopera_congelata or 0)

    costo_materiali = versione.costo_materiali or 0.0
    overhead_materiali_cum = versione.costo_overhead_materiali or 0.0  # pesa per intero da subito (materiali interi)
    overhead_produzione_cum = (lavorazione_cum + manodopera_cum) * ((versione.overhead_produzione_pct_usata or 0) / 100.0)
    valore_unitario = costo_materiali + overhead_materiali_cum + lavorazione_cum + manodopera_cum + overhead_produzione_cum
    return round(valore_unitario, 4), versione.id


def _annota_costo_albero(componenti, _cache):
    """
    Cammina l'albero già costruito da _esplodi_bom_wood e annota, per ogni
    nodo, il costo standard UNITARIO di quel codice specifico (non
    ri-sommando i suoi figli qui: un semilavorato usa il proprio costo
    standard già calcolato ricorsivamente da _calcola_costo_standard — i
    figli mostrati sotto sono dettaglio informativo, non vanno sommati di
    nuovo al padre). Segnala sempre esplicitamente quando il costo non è
    disponibile, senza mai mostrare uno zero silenzioso.
    """
    for c in componenti:
        approvv = ArticoloApprovvigionamento.query.filter_by(codice=c['codice']).first()
        ha_figli_bom = bool(c.get('figli'))
        if approvv and approvv.tipo_approvvigionamento != 'DA_CLASSIFICARE':
            c['tipo'] = 'ACQUISTO'
            c['origine_costo'] = approvv.tipo_approvvigionamento
            if approvv.costo_acquisto_standard is None:
                c['costo_unitario'] = None
                c['costo_esteso'] = None
                c['disponibile'] = False
            else:
                c['costo_unitario'] = round(approvv.costo_acquisto_standard, 4)
                c['costo_esteso'] = round(approvv.costo_acquisto_standard * c['quantita_totale'], 4)
                c['disponibile'] = True
        else:
            sub = _calcola_costo_standard(c['codice'], _cache=_cache)
            c['tipo'] = 'SEMILAVORATO' if ha_figli_bom else ('DA_CLASSIFICARE' if not approvv else approvv.tipo_approvvigionamento)
            c['origine_costo'] = 'CALCOLATO_BOM_ROUTING' if ha_figli_bom else 'NON_CLASSIFICATO'
            if sub['codici_senza_costo']:
                c['costo_unitario'] = None
                c['costo_esteso'] = None
                c['disponibile'] = False
            else:
                c['costo_unitario'] = sub['costo_totale']
                c['costo_esteso'] = round(sub['costo_totale'] * c['quantita_totale'], 4)
                c['disponibile'] = True
        _annota_costo_albero(c.get('figli', []), _cache)


@magazzino_bp.route('/api/costo_standard/<codice>/dettaglio_materiali')
def api_costo_standard_dettaglio_materiali(codice):
    """
    Esplosione GERARCHICA (multilivello, non appiattita) della distinta con
    costo standard unitario/esteso per ogni componente e la sua origine
    (prezzo d'acquisto registrato, oppure calcolato da BOM+routing per un
    semilavorato interno) — dietro al pulsante "Materiali" della pagina
    Costo Standard. I componenti senza prezzo/costo configurato sono
    segnalati esplicitamente (disponibile=false), mai mostrati come zero.
    """
    cache = {}
    componenti = _esplodi_bom_wood(codice, qta=1.0)
    _annota_costo_albero(componenti, cache)
    radice = _calcola_costo_standard(codice, _cache=cache)
    return jsonify({
        'codice': codice,
        'costo_radice': _costo_standard_serializzabile(radice),
        'componenti': componenti,
    })


def _crea_versione_costo_standard(codice):
    """
    Calcola il costo standard di un codice e lo salva SIA nella tabella
    "ultimo calcolo" (CostoStandardWood, per la vista rapida) SIA come nuova
    riga immutabile in CostoStandardVersioneWood (versione incrementale) —
    ogni chiamata crea sempre una nuova versione, mai sovrascrive una
    versione precedente. Ritorna (dict_calcolo, oggetto_versione).
    """
    r = _costo_standard_serializzabile(_calcola_costo_standard(codice))

    cs = CostoStandardWood.query.get(codice)
    if not cs:
        cs = CostoStandardWood(codice=codice)
        db.session.add(cs)
    cs.costo_materiali          = r['costo_materiali']
    cs.costo_lavorazione        = r['costo_lavorazione']
    cs.costo_manodopera         = r['costo_manodopera']
    cs.costo_overhead           = r['costo_overhead']
    cs.costo_overhead_materiali = r['costo_overhead_materiali']
    cs.costo_overhead_produzione = r['costo_overhead_produzione']
    cs.costo_totale             = r['costo_totale']
    cs.ore_manodopera_standard  = r['ore_manodopera_standard']
    cs.completo                 = r['completo']
    cs.codici_senza_costo       = ','.join(r['codici_senza_costo'])
    cs.calcolato_il             = datetime.utcnow()

    ultima_versione = (db.session.query(db.func.max(CostoStandardVersioneWood.versione))
                       .filter_by(codice=codice).scalar() or 0)
    versione = CostoStandardVersioneWood(
        codice=codice, versione=ultima_versione + 1,
        costo_materiali=r['costo_materiali'], costo_lavorazione=r['costo_lavorazione'],
        costo_manodopera=r['costo_manodopera'],
        costo_overhead=r['costo_overhead'], costo_overhead_materiali=r['costo_overhead_materiali'],
        costo_overhead_produzione=r['costo_overhead_produzione'], costo_totale=r['costo_totale'],
        ore_manodopera_standard=r['ore_manodopera_standard'],
        overhead_materiali_pct_usata=_overhead_pct_materiali(), overhead_produzione_pct_usata=_overhead_pct_produzione(),
        completo=r['completo'], codici_senza_costo=','.join(r['codici_senza_costo']),
    )
    db.session.add(versione)
    db.session.flush()  # per avere versione.id disponibile subito, senza commit qui (lo fa il chiamante)

    # Dettaglio per componente, congelato in QUESTO momento — riusa la stessa
    # esplosione/annotazione del popup "Materiali", poi appiattisce sommando
    # le quantità se un codice compare più volte nell'albero (il prezzo resta
    # lo stesso ovunque compaia, quindi non serve mediarlo).
    albero = _esplodi_bom_wood(codice, qta=1.0)
    cache_costi = {}
    _annota_costo_albero(albero, cache_costi)
    dettaglio_per_codice = {}
    def _raccogli_dettaglio(nodi):
        for n in nodi:
            riga = dettaglio_per_codice.setdefault(n['codice'], {'quantita': 0.0, 'prezzo': n['costo_unitario'], 'tipo': n['tipo']})
            riga['quantita'] += n['quantita_totale']
            _raccogli_dettaglio(n.get('figli', []))
    _raccogli_dettaglio(albero)
    for cod, info in dettaglio_per_codice.items():
        db.session.add(CostoStandardVersioneDettaglioWood(
            versione_id=versione.id, codice_componente=cod, quantita_standard=round(info['quantita'], 4),
            prezzo_standard_unitario=info['prezzo'], tipo=info['tipo'],
        ))

    # Congela le fasi di routing DEL CODICE STESSO (non dei sottocomponenti:
    # solo il routing del codice calcolato viene mai confrontato a consuntivo
    # con gli eventi di produzione) — reparto, produttività e tariffe di
    # QUESTO momento, per poter isolare in futuro una vera varianza di tariffa.
    for f in CicloLavoroWood.query.filter_by(codice=codice).all():
        if f.centro_costo:
            db.session.add(CostoStandardVersioneFaseWood(
                versione_id=versione.id, sequenza=f.sequenza, nome_reparto=f.centro_costo.nome,
                produttivita_oraria_congelata=f.produttivita_oraria or 0,
                costo_orario_congelato=f.centro_costo.costo_orario or 0,
                tariffa_manodopera_congelata=f.centro_costo.tariffa_manodopera_diretta_oraria or 0,
            ))

    return r, versione


@magazzino_bp.route('/api/costo_standard/<codice>')
def api_costo_standard_calcola(codice):
    """Calcolo LIVE (non salvato, nessuna nuova versione) — usato per anteprima prima di 'Ricalcola e salva'."""
    r = _costo_standard_serializzabile(_calcola_costo_standard(codice))
    return jsonify({'codice': codice, **r})


@magazzino_bp.route('/api/costo_standard/<codice>/salva', methods=['POST'])
def api_costo_standard_salva(codice):
    """Calcola e PERSISTE il costo standard di un codice: aggiorna la vista
    rapida (CostoStandardWood) e crea una nuova versione immutabile."""
    r, versione = _crea_versione_costo_standard(codice)
    db.session.commit()
    return jsonify({'ok': True, 'codice': codice, 'versione': versione.versione, **r})


@magazzino_bp.route('/api/costo_standard/<codice>/versioni')
def api_costo_standard_versioni(codice):
    """Storico di tutte le versioni salvate del costo standard di un codice."""
    versioni = (CostoStandardVersioneWood.query.filter_by(codice=codice)
                .order_by(CostoStandardVersioneWood.versione.desc()).all())
    return jsonify([{
        'id': v.id, 'versione': v.versione, 'costo_materiali': v.costo_materiali,
        'costo_lavorazione': v.costo_lavorazione, 'costo_overhead': v.costo_overhead,
        'costo_totale': v.costo_totale, 'ore_manodopera_standard': v.ore_manodopera_standard,
        'overhead_pct_usata': v.overhead_pct_usata, 'completo': v.completo,
        'codici_senza_costo': v.codici_senza_costo.split(',') if v.codici_senza_costo else [],
        'calcolato_il': v.calcolato_il.strftime('%d/%m/%Y %H:%M') if v.calcolato_il else None,
    } for v in versioni])


@magazzino_bp.route('/api/costo_standard')
def api_costo_standard_lista():
    """Elenco dei costi standard già salvati (i codici padre della distinta Iron Wood, con o senza calcolo salvato)."""
    padri = sorted({row[0] for row in db.session.query(DistintaBaseWood.codice_padre).distinct().all()})
    salvati = {c.codice: c for c in CostoStandardWood.query.all()}
    risultato = []
    for codice in padri:
        cs = salvati.get(codice)
        risultato.append({
            'codice': codice,
            'costo_materiali':          cs.costo_materiali if cs else None,
            'costo_lavorazione':        cs.costo_lavorazione if cs else None,
            'costo_manodopera':         cs.costo_manodopera if cs else None,
            'costo_overhead':           cs.costo_overhead if cs else None,
            'costo_overhead_materiali': cs.costo_overhead_materiali if cs else None,
            'costo_overhead_produzione': cs.costo_overhead_produzione if cs else None,
            'costo_totale':             cs.costo_totale if cs else None,
            'ore_manodopera_standard':  cs.ore_manodopera_standard if cs else None,
            'completo':                 cs.completo if cs else None,
            'codici_senza_costo':       cs.codici_senza_costo.split(',') if cs and cs.codici_senza_costo else [],
            'calcolato_il':             cs.calcolato_il.strftime('%d/%m/%Y %H:%M') if cs and cs.calcolato_il else None,
        })
    return jsonify(risultato)


@magazzino_bp.route('/api/impostazioni_costo', methods=['GET', 'PUT'])
def api_impostazioni_costo():
    """
    Due aliquote separate, come in SAP (costing sheet): Overhead Materiali
    (% su costo_materiali) e Overhead Produzione (% su lavorazione+manodopera).
    Non una percentuale unica su tutto.
    """
    imp = ImpostazioneCostoWood.query.first()
    if request.method == 'GET':
        return jsonify({
            'aliquota_overhead_materiali_pct': imp.aliquota_overhead_materiali_pct if imp else 0,
            'aliquota_overhead_produzione_pct': imp.aliquota_overhead_produzione_pct if imp else 0,
        })
    d = request.get_json(force=True)
    try:
        materiali_pct = float(d.get('aliquota_overhead_materiali_pct') or 0)
        produzione_pct = float(d.get('aliquota_overhead_produzione_pct') or 0)
    except (TypeError, ValueError):
        return jsonify({'errore': True, 'messaggio': 'Aliquota non valida'}), 400
    if materiali_pct < 0 or produzione_pct < 0:
        return jsonify({'errore': True, 'messaggio': 'Le aliquote non possono essere negative'}), 400
    if not imp:
        imp = ImpostazioneCostoWood()
        db.session.add(imp)
    imp.aliquota_overhead_materiali_pct = materiali_pct
    imp.aliquota_overhead_produzione_pct = produzione_pct
    imp.aggiornato_il = datetime.utcnow()
    db.session.commit()
    return jsonify({'ok': True, 'aliquota_overhead_materiali_pct': imp.aliquota_overhead_materiali_pct,
                    'aliquota_overhead_produzione_pct': imp.aliquota_overhead_produzione_pct})


# ══════════════════════════════════════════════════════════════════════════════
#  SCHEDE DI LAVORAZIONE IRON WOOD — Taglio / Piega / Satinatura, inserite a
#  mano da Angelo (le sue schede erano sparse in Excel diversi tra loro).
#  Matrici e Rulli sono anagrafiche di supporto per i menu a tendina della
#  Scheda Piega, identificate dal proprio codice (come qualsiasi altro codice).
# ══════════════════════════════════════════════════════════════════════════════
@magazzino_bp.route('/parametri-lavorazione-wood')
def pagina_parametri_lavorazione():
    return render_template('parametri_lavorazione_wood.html', active='parametri_lavorazione')


@magazzino_bp.route('/contapieghe-wood')
def pagina_contapieghe():
    return render_template('contapieghe_wood.html', active='contapieghe')


@magazzino_bp.route('/esploratore-prodotto')
def pagina_esploratore_prodotto():
    """
    Vista visiva alternativa dello stesso esploso BOM + Ciclo di Lavoro già
    disponibile in Parametri di Lavorazione — stesso endpoint dati
    (/api/distinta_base_wood/<codice>), nessun nuovo calcolo lato server:
    solo una presentazione più immediata a colpo d'occhio (card, colori,
    nodi apribili/richiudibili) per chi deve leggerla al volo, non editarla.
    """
    return render_template('esploratore_prodotto.html', active='esploratore_prodotto')


@magazzino_bp.route('/schede-lavorazione-wood')
def pagina_schede_lavorazione():
    """Vecchio indirizzo — redirect di cortesia verso la pagina rinominata."""
    from flask import redirect, url_for
    return redirect(url_for('magazzino.pagina_parametri_lavorazione'))


def _crud_anagrafica_semplice(Model, nome_singolare):
    """Fabbrica per le due anagrafiche identiche Matrici/Rulli (lista + crea + elimina)."""
    def lista():
        righe = Model.query.order_by(Model.codice).all()
        return jsonify([{'id': r.id, 'codice': r.codice, 'descrizione': r.descrizione} for r in righe])

    def crea():
        d = request.get_json(force=True)
        codice = (d.get('codice') or '').strip().upper()
        if not codice:
            return jsonify({'errore': True, 'messaggio': f'Il codice {nome_singolare} è obbligatorio'}), 400
        if Model.query.filter_by(codice=codice).first():
            return jsonify({'errore': True, 'messaggio': f'Esiste già un/a {nome_singolare} con codice "{codice}"'}), 409
        r = Model(codice=codice, descrizione=(d.get('descrizione') or '').strip())
        db.session.add(r); db.session.commit()
        return jsonify({'ok': True, 'id': r.id})

    def elimina(rid):
        r = Model.query.get_or_404(rid)
        db.session.delete(r); db.session.commit()
        return jsonify({'ok': True})

    return lista, crea, elimina


_lista_matrici, _crea_matrice, _elimina_matrice = _crud_anagrafica_semplice(MatriceWood, 'matrice')
magazzino_bp.add_url_rule('/api/matrici_wood', 'lista_matrici', _lista_matrici, methods=['GET'])
magazzino_bp.add_url_rule('/api/matrici_wood', 'crea_matrice', _crea_matrice, methods=['POST'])
magazzino_bp.add_url_rule('/api/matrici_wood/<int:rid>', 'elimina_matrice', _elimina_matrice, methods=['DELETE'])

_lista_rulli, _crea_rullo, _elimina_rullo = _crud_anagrafica_semplice(RulloWood, 'rullo')
magazzino_bp.add_url_rule('/api/rulli_wood', 'lista_rulli', _lista_rulli, methods=['GET'])
magazzino_bp.add_url_rule('/api/rulli_wood', 'crea_rullo', _crea_rullo, methods=['POST'])
magazzino_bp.add_url_rule('/api/rulli_wood/<int:rid>', 'elimina_rullo', _elimina_rullo, methods=['DELETE'])

_lista_contromatrici, _crea_contromatrice, _elimina_contromatrice = _crud_anagrafica_semplice(ContromatriceWood, 'contromatrice')
magazzino_bp.add_url_rule('/api/contromatrici_wood', 'lista_contromatrici', _lista_contromatrici, methods=['GET'])
magazzino_bp.add_url_rule('/api/contromatrici_wood', 'crea_contromatrice', _crea_contromatrice, methods=['POST'])
magazzino_bp.add_url_rule('/api/contromatrici_wood/<int:rid>', 'elimina_contromatrice', _elimina_contromatrice, methods=['DELETE'])


# ══════════════════════════════════════════════════════════════════════════════
#  CONTAPIEGHE — manutenzione preventiva matrici/contromatrici (Piega/
#  Curvatubi). Il contatore si incrementa da solo ad ogni dichiarazione di
#  produzione (vedi _registra_evento_consuntivo in produzione_pp/routes.py,
#  blocco "Contapieghe automatico matrice/contromatrice") — qui solo lettura,
#  impostazione della soglia di vita e reset (quando lo stampo viene
#  sostituito/rettificato). Nessun blocco alla dichiarazione: solo un
#  avviso visivo quando si supera la soglia impostata.
# ══════════════════════════════════════════════════════════════════════════════
def _riga_contapieghe(r):
    soglia = r.vita_max_pieghe
    pct = round(100 * r.contapieghe / soglia, 1) if soglia else None
    return {
        'id': r.id, 'codice': r.codice, 'descrizione': r.descrizione or '',
        'contapieghe': r.contapieghe or 0, 'vita_max_pieghe': soglia,
        'percentuale_vita': pct,
        'oltre_soglia': bool(soglia and (r.contapieghe or 0) >= soglia),
    }


@magazzino_bp.route('/api/contapieghe')
def api_contapieghe():
    matrici = MatriceWood.query.order_by(MatriceWood.codice).all()
    contromatrici = ContromatriceWood.query.order_by(ContromatriceWood.codice).all()
    return jsonify({
        'matrici': [_riga_contapieghe(r) for r in matrici],
        'contromatrici': [_riga_contapieghe(r) for r in contromatrici],
    })


def _aggiorna_contapieghe(Model, rid, d):
    r = Model.query.get_or_404(rid)
    if 'vita_max_pieghe' in d:
        val = d.get('vita_max_pieghe')
        try:
            r.vita_max_pieghe = int(val) if val not in (None, '') else None
        except (TypeError, ValueError):
            return jsonify({'errore': True, 'messaggio': 'Vita max pieghe non valida'}), 400
    if d.get('reset'):
        r.contapieghe = 0
    db.session.commit()
    return jsonify({'ok': True, 'riga': _riga_contapieghe(r)})


@magazzino_bp.route('/api/contapieghe/matrice/<int:rid>', methods=['POST'])
def api_aggiorna_contapieghe_matrice(rid):
    return _aggiorna_contapieghe(MatriceWood, rid, request.get_json(force=True))


@magazzino_bp.route('/api/contapieghe/contromatrice/<int:rid>', methods=['POST'])
def api_aggiorna_contapieghe_contromatrice(rid):
    return _aggiorna_contapieghe(ContromatriceWood, rid, request.get_json(force=True))


@magazzino_bp.route('/api/lunghezze_barra_wood', methods=['GET'])
def api_lista_lunghezze_barra():
    righe = LunghezzaBarraWood.query.order_by(LunghezzaBarraWood.valore_mm).all()
    return jsonify([{'id': r.id, 'valore_mm': r.valore_mm,
                      'etichetta': r.etichetta or f'{r.valore_mm/1000:g} mt'} for r in righe])


@magazzino_bp.route('/api/lunghezze_barra_wood', methods=['POST'])
def api_crea_lunghezza_barra():
    d = request.get_json(force=True)
    try:
        valore_mm = float(d.get('valore_mm'))
    except (TypeError, ValueError):
        return jsonify({'errore': True, 'messaggio': 'Il valore in mm è obbligatorio e numerico'}), 400
    if LunghezzaBarraWood.query.filter_by(valore_mm=valore_mm).first():
        return jsonify({'errore': True, 'messaggio': 'Esiste già una lunghezza barra con questo valore'}), 409
    r = LunghezzaBarraWood(valore_mm=valore_mm, etichetta=(d.get('etichetta') or '').strip())
    db.session.add(r); db.session.commit()
    return jsonify({'ok': True, 'id': r.id})


@magazzino_bp.route('/api/lunghezze_barra_wood/<int:rid>', methods=['DELETE'])
def api_elimina_lunghezza_barra(rid):
    r = LunghezzaBarraWood.query.get_or_404(rid)
    db.session.delete(r); db.session.commit()
    return jsonify({'ok': True})


def _flatten_albero_lavorazione(codice_radice, _visitati=None, _profondita=0, _max_profondita=15, mappa=None):
    """
    Percorre tutta la Distinta Base a partire da codice_radice e ritorna la
    lista di TUTTE le coppie (codice_padre, codice_figlio) raggiungibili, a
    qualunque livello — usa _righe_bom_attive_wood, quindi se un componente
    ha alternative (es. barra 7m/6m) considera solo quella attiva. Un guard
    su _visitati evita loop infiniti in caso di cicli accidentali nella BOM.

    BUG REALE TROVATO E CORRETTO (segnalato: 'errore di rete durante il
    salvataggio' nella Tabella di Lavorazione — causa vera non la rete ma
    troppe query in sequenza): questa funzione chiamava
    _righe_bom_attive_wood UNA VOLTA PER OGNI NODO dell'albero, senza mai
    passare la 'mappa' precaricata — esattamente il caso che il commento
    di _carica_mappa_distinta_base_wood avverte già di evitare ('con
    distinte larghe/profonde diventa lentissimo'). Con una distinta reale
    di qualche decina di codici, questo significava altrettante query
    sequenziali solo per aprire la pagina — abbastanza lento da far
    scadere in timeout la richiesta successiva di salvataggio cella,
    apparendo come 'errore di rete' pur non essendolo mai stato.

    Ora carica la mappa UNA sola volta (al primo livello di ricorsione,
    se non già fornita) e la passa invariata a ogni chiamata ricorsiva —
    una singola query per l'intero albero, non più una per nodo.
    """
    if mappa is None:
        mappa = _carica_mappa_distinta_base_wood()
    if _visitati is None:
        _visitati = set()
    if codice_radice in _visitati or _profondita > _max_profondita:
        return []
    _visitati.add(codice_radice)
    coppie = []
    figli = _righe_bom_attive_wood(codice_radice, mappa=mappa)
    for f in figli:
        coppie.append((codice_radice, f.codice_figlio))
    for f in figli:
        coppie.extend(_flatten_albero_lavorazione(f.codice_figlio, _visitati, _profondita + 1, _max_profondita, mappa=mappa))
    return coppie


@magazzino_bp.route('/api/parametri_lavorazione_wood/albero/<codice_radice>')
def api_albero_parametri_lavorazione(codice_radice):
    """
    Come /api/schede_lavorazione_wood/albero, ma PIATTO — un codice, una
    riga, non più coppie padre/figlio: niente distinzione da mostrare né
    da capire, solo l'elenco di tutti i codici che compaiono nell'albero
    di questa radice (compresa la radice stessa) con i loro parametri.
    """
    codice_radice = codice_radice.strip().upper()
    coppie = _flatten_albero_lavorazione(codice_radice)
    codici = sorted({codice_radice} | {f for _, f in coppie})
    if not codici or (len(codici) == 1 and not coppie):
        return jsonify({'trovato': False, 'righe': []})

    parametri = {p.codice: p for p in ParametriLavorazioneWood.query.filter(ParametriLavorazioneWood.codice.in_(codici)).all()}
    conteggio_fasi = dict(
        db.session.query(CicloLavoroWood.codice, db.func.count(CicloLavoroWood.id))
        .filter(CicloLavoroWood.codice.in_(codici))
        .group_by(CicloLavoroWood.codice).all()
    )
    approvvigionamenti = {a.codice: a for a in ArticoloApprovvigionamento.query.filter(ArticoloApprovvigionamento.codice.in_(codici)).all()}
    mappe_masterwork = {m.codice_ironproduction: m for m in
                         MappaCodiceMasterWork.query.filter(MappaCodiceMasterWork.codice_ironproduction.in_(codici)).all()}

    righe = []
    for cod in codici:
        p = parametri.get(cod)
        a = approvvigionamenti.get(cod)
        mw = mappe_masterwork.get(cod)
        righe.append({
            'codice': cod,
            'n_fasi_ciclo_lavoro': conteggio_fasi.get(cod, 0),
            'codice_masterwork': mw.codice_masterwork if mw else '',
            'fase_masterwork': mw.fase_masterwork if mw else '',
            'approvvigionamento': {'tipo_approvvigionamento': a.tipo_approvvigionamento if a else 'DA_CLASSIFICARE',
                                    'unita_misura': a.unita_misura if a else ''},
            'lunghezza_barra_mm': p.lunghezza_barra_mm if p else None,
            'spessore_mm': p.spessore_mm if p else None,
            'pezzi_per_barra': p.pezzi_per_barra if p else None,
            'sviluppo': p.sviluppo if p else '',
            'matrice_id': p.matrice_id if p else None,
            'punto_zero': p.punto_zero if p else '',
            'indice_assorbimento': p.indice_assorbimento if p else '',
            'rullo_id': p.rullo_id if p else None,
            'contromatrice_id': p.contromatrice_id if p else None,
            'impostazione_satinatrice': p.impostazione_satinatrice if p else '',
            'note': p.note if p else '',
            'ripartizione_produzione': bool(p.ripartizione_produzione) if p else False,
        })
    return jsonify({'trovato': True, 'righe': righe})


@magazzino_bp.route('/api/parametri_lavorazione_wood', methods=['POST'])
def api_upsert_parametri_lavorazione():
    d = request.get_json(force=True)
    codice = (d.get('codice') or '').strip().upper()
    if not codice:
        return jsonify({'errore': True, 'messaggio': 'Codice obbligatorio'}), 400
    try:
        lunghezza_barra_mm = float(d['lunghezza_barra_mm']) if d.get('lunghezza_barra_mm') not in (None, '') else None
        spessore_mm = float(d['spessore_mm']) if d.get('spessore_mm') not in (None, '') else None
        pezzi_per_barra = float(d['pezzi_per_barra']) if d.get('pezzi_per_barra') not in (None, '') else None
        matrice_id = int(d['matrice_id']) if d.get('matrice_id') not in (None, '') else None
        rullo_id = int(d['rullo_id']) if d.get('rullo_id') not in (None, '') else None
        contromatrice_id = int(d['contromatrice_id']) if d.get('contromatrice_id') not in (None, '') else None
    except (TypeError, ValueError):
        return jsonify({'errore': True, 'messaggio': 'Valori numerici non validi'}), 400
    if matrice_id and not MatriceWood.query.get(matrice_id):
        return jsonify({'errore': True, 'messaggio': 'Matrice non trovata'}), 404
    if rullo_id and not RulloWood.query.get(rullo_id):
        return jsonify({'errore': True, 'messaggio': 'Rullo non trovato'}), 404
    if contromatrice_id and not ContromatriceWood.query.get(contromatrice_id):
        return jsonify({'errore': True, 'messaggio': 'Contromatrice non trovata'}), 404

    valori = dict(
        lunghezza_barra_mm=lunghezza_barra_mm, spessore_mm=spessore_mm, pezzi_per_barra=pezzi_per_barra,
        sviluppo=(d.get('sviluppo') or '').strip(), matrice_id=matrice_id,
        punto_zero=(d.get('punto_zero') or '').strip(),
        indice_assorbimento=(d.get('indice_assorbimento') or '').strip(),
        rullo_id=rullo_id, contromatrice_id=contromatrice_id,
        impostazione_satinatrice=(d.get('impostazione_satinatrice') or '').strip(),
        note=(d.get('note') or '').strip(),
    )
    esistente = ParametriLavorazioneWood.query.get(codice)
    if esistente:
        for k, v in valori.items():
            setattr(esistente, k, v)
    else:
        db.session.add(ParametriLavorazioneWood(codice=codice, **valori))
    db.session.commit()
    return jsonify({'ok': True})


@magazzino_bp.route('/inventario')
def pagina_inventario():
    """
    Inventario Magazzino — conteggio fisico delle scorte, organizzato per
    gruppo (le stesse categorie di TIPI_APPROVVIGIONAMENTO). Pensata per
    funzionare identica su PC (Angelo) e tablet (magazziniere): un solo
    file HTML responsive, niente versione separata per il tablet — meno
    codice da tenere allineato, stesso comportamento ovunque.
    """
    return render_template('magazzino/inventario.html', active='inventario')


@magazzino_bp.route('/api/inventario/gruppi')
def api_inventario_gruppi():
    """Un gruppo per ogni categoria configurata (LABEL_TIPO_APPROVVIGIONAMENTO),
    col conteggio di quanti codici ci sono dentro — per non aprire un gruppo vuoto."""
    conteggi = dict(db.session.query(ArticoloApprovvigionamento.tipo_approvvigionamento,
                                      db.func.count(ArticoloApprovvigionamento.id))
                     .group_by(ArticoloApprovvigionamento.tipo_approvvigionamento).all())
    return jsonify([{'tipo': tipo, 'etichetta': label, 'n_codici': conteggi.get(tipo, 0)}
                     for tipo, label in LABEL_TIPO_APPROVVIGIONAMENTO.items()])


@magazzino_bp.route('/api/inventario/<tipo>')
def api_inventario_articoli(tipo):
    """Tutti i codici di questo gruppo, con la giacenza ATTUALE registrata
    (0 se non è mai stata toccata — es. appena importato, mai contato)."""
    if tipo not in LABEL_TIPO_APPROVVIGIONAMENTO:
        return jsonify(ok=False, error='Categoria non valida'), 404
    articoli = ArticoloApprovvigionamento.query.filter_by(tipo_approvvigionamento=tipo).order_by(ArticoloApprovvigionamento.codice).all()
    codici = [a.codice for a in articoli]
    descrizioni = {d.codice: d.descrizione for d in DescrizioneCodiceWood.query.filter(DescrizioneCodiceWood.codice.in_(codici)).all()} if codici else {}
    giacenze = {g.codice: g for g in GiacenzaWood.query.filter(GiacenzaWood.codice.in_(codici)).all()} if codici else {}
    righe = []
    for a in articoli:
        g = giacenze.get(a.codice)
        righe.append({
            'codice': a.codice, 'descrizione': descrizioni.get(a.codice, ''),
            'unita_misura': a.unita_misura or '',
            'giacenza_attuale': (g.quantita if g else 0) or 0,
            'mai_contato': g is None,
            'ultimo_aggiornamento': g.aggiornato_il.strftime('%d/%m/%Y %H:%M') if g and g.aggiornato_il else None,
            'sottogruppo_id': a.sottogruppo_id,
        })
    return jsonify(righe)


@magazzino_bp.route('/api/inventario/salva', methods=['POST'])
def api_inventario_salva():
    """
    Salva un giro di conteggio: per ogni codice ricevuto, calcola la
    differenza tra il contato ORA e quanto risultava prima, e la registra
    come movimento di rettifica — stesso meccanismo (_registra_movimento_
    giacenza) usato per ogni altro carico/scarico, quindi tracciato allo
    stesso modo nello storico. Un codice mai toccato prima (nessuna riga
    GiacenzaWood) parte da 0: il primo conteggio lo crea.
    """
    d = request.get_json(force=True)
    conteggi = d.get('conteggi') or {}
    gruppo_kanban_id = d.get('gruppo_kanban_id')
    # Un gruppo Kanban si puo' dichiarare "contato" anche senza nessuna
    # differenza (tutto torna): in quel caso non c'e' nessun conteggio da
    # registrare, ma la data dell'ultimo inventario va comunque aggiornata.
    if not conteggi and not gruppo_kanban_id:
        return jsonify(ok=False, error='Nessun conteggio da salvare'), 400
    aggiornati = 0
    for codice, valore in conteggi.items():
        try:
            qta_contata = float(valore)
        except (TypeError, ValueError):
            continue
        g = GiacenzaWood.query.get(codice)
        qta_precedente = (g.quantita if g else 0) or 0
        if _registra_rettifica(codice, qta_contata, 'rettifica_inventario', 'Inventario fisico'):
            aggiornati += 1
    # Se il conteggio arriva da un gruppo Kanban di Angelo, registra QUI
    # la data dell'ultimo inventario di quel gruppo — usata per calcolare
    # se e' "scaduto" (vedi api_inventario_kanban_gruppi). BUG REALE
    # (23/10/2026): questo aggiornamento mancava del tutto — il commento
    # era rimasto a meta' — quindi ultimo_inventario_il restava sempre
    # vuoto e il gruppo risultava per sempre "DA CONTARE".
    if gruppo_kanban_id:
        try:
            gruppo = GruppoInventarioWood.query.get(int(gruppo_kanban_id))
        except (TypeError, ValueError):
            gruppo = None
        if gruppo:
            gruppo.ultimo_inventario_il = datetime.utcnow()
    db.session.commit()
    return jsonify(ok=True, aggiornati=aggiornati)


# ══════════════════════════════════════════════════════════════════════════════
#  INVENTARIO CODICE PADRE — richiesta Mauri, 05/10/2026: a differenza
#  dell'Inventario Magazzino sopra (per gruppo merceologico, fatto una
#  volta al mese), qui il perimetro è UN codice padre e TUTTA la sua
#  distinta base a cascata — comodo per riallineare il magazzino prima di
#  lanciare una commessa su quel codice (eventuali avanzi da produzioni
#  precedenti) o subito dopo averla chiusa, senza aspettare il giro
#  mensile. Per i codici con Ciclo di Lavoro a più fasi, l'inventario è
#  ANCHE per fase/centro di costo (stesso meccanismo di WIP Station —
#  vedi WipFaseWood, _wip_fase_per_codice), non solo sul totale: chi va
#  a contare in reparto deve poter scrivere "12 pezzi fermi dopo la
#  Segatrice" e "8 pezzi già oltre i Trapani" separatamente.
# ══════════════════════════════════════════════════════════════════════════════
def _esplodi_codici_per_inventario(codice_padre):
    """
    Esplode la distinta base di 'codice_padre' A CASCATA (tutti i livelli,
    via _esplodi_bom_wood) e ritorna un elenco PIATTO, una riga per codice
    univoco incontrato (il codice padre compreso, in testa), con le info
    utili all'inventario mirato: descrizione, U.M., giacenza attuale (solo
    per il modulo di inserimento — il foglio STAMPATO non la mostra mai,
    per non "suggerire" il conteggio a chi va fisicamente a contare), ed
    eventuale suddivisione per fase per i codici con 2+ fasi nel Ciclo di
    Lavoro (stessa soglia di _codici_multi_fase in produzione_pp/routes.py).
    Un codice riusato in più punti dell'albero compare una SOLA volta.
    """
    codice_padre = (codice_padre or '').strip().upper()
    componenti = _esplodi_bom_wood(codice_padre)

    ordine = [codice_padre]

    def _ordina(nodi):
        for c in nodi:
            ordine.append(c['codice'])
            _ordina(c.get('figli', []))

    _ordina(componenti)
    codici_ordinati = []
    gia_visti = set()
    for c in ordine:
        if c not in gia_visti:
            gia_visti.add(c)
            codici_ordinati.append(c)

    descrizioni = {d.codice: d.descrizione for d in
                   DescrizioneCodiceWood.query.filter(DescrizioneCodiceWood.codice.in_(codici_ordinati)).all()}
    unita = {a.codice: a.unita_misura for a in
             ArticoloApprovvigionamento.query.filter(ArticoloApprovvigionamento.codice.in_(codici_ordinati)).all()}
    giacenze = {g.codice: g.quantita for g in
                GiacenzaWood.query.filter(GiacenzaWood.codice.in_(codici_ordinati)).all()}
    cicli_per_codice = {}
    for f in (CicloLavoroWood.query.filter(CicloLavoroWood.codice.in_(codici_ordinati))
              .order_by(CicloLavoroWood.codice, CicloLavoroWood.sequenza).all()):
        cicli_per_codice.setdefault(f.codice, []).append(f)
    wip_per_codice = _wip_fase_per_codice(codici_ordinati)

    righe = []
    for codice in codici_ordinati:
        fasi = cicli_per_codice.get(codice, [])
        fasi_out = []
        if len(fasi) >= 2:
            wip_righe = wip_per_codice.get(codice, {})
            for f in fasi:
                fasi_out.append({
                    'centro_costo_id': f.centro_costo_id,
                    'centro_nome': f.centro_costo.nome if f.centro_costo else '?',
                    'sequenza': f.sequenza,
                    'quantita_wip_attuale': wip_righe.get(f.centro_costo_id, 0),
                })
        righe.append({
            'codice': codice,
            'descrizione': descrizioni.get(codice, ''),
            'unita_misura': unita.get(codice, '') or '',
            'giacenza_attuale': giacenze.get(codice, 0) or 0,
            'multi_fase': len(fasi_out) > 0,
            'fasi': fasi_out,
        })
    return righe


@magazzino_bp.route('/api/inventario-codice-padre/ricerca')
def api_inventario_codice_padre_ricerca():
    """
    Widget di ricerca intelligente per il campo "codice padre" (richiesta
    Mauri, 05/10/2026): cerca in TUTTO il catalogo (codice o descrizione),
    come il widget già usato per il Kanban Inventario, ma segnala per primi
    i codici che hanno DAVVERO una distinta base sotto (i candidati più
    sensati da usare come "codice padre" qui) — gli altri restano comunque
    cercabili ed esplodibili (un codice senza figli mostra solo se stesso).
    """
    q = (request.args.get('q') or '').strip()
    if len(q) < 2:
        return jsonify([])
    like = f'%{q}%'
    righe = (DescrizioneCodiceWood.query
             .filter(db.or_(DescrizioneCodiceWood.codice.ilike(like), DescrizioneCodiceWood.descrizione.ilike(like)))
             .order_by(DescrizioneCodiceWood.codice).limit(50).all())
    codici = [r.codice for r in righe]
    padri_con_distinta = {r[0] for r in db.session.query(DistintaBaseWood.codice_padre)
                           .filter(DistintaBaseWood.codice_padre.in_(codici)).distinct().all()} if codici else set()
    risultati = [{'codice': r.codice, 'descrizione': r.descrizione or '', 'ha_distinta': r.codice in padri_con_distinta}
                 for r in righe]
    risultati.sort(key=lambda r: not r['ha_distinta'])
    return jsonify(risultati[:30])


@magazzino_bp.route('/inventario-codice-padre')
def pagina_inventario_codice_padre():
    """
    "Inventario Codice Padre" (richiesta Mauri, 05/10/2026): si digita un
    codice padre, si vede a cascata tutta la sua distinta base (e, per i
    codici multi-fase, anche la suddivisione per fase), si stampa il foglio
    VUOTO per andare a contare in reparto/magazzino, e poi si rientrano qui
    le quantità rilevate per aggiornare giacenza e WIP Station in un colpo
    solo.
    """
    return render_template('magazzino/inventario_codice_padre.html', active='inventario_codice_padre')


def _aggiungi_impegnato_disponibile(righe):
    # Impegnato / Disponibile (Mauri, 14/10/2026): colonne SEPARATE accanto ad
    # 'Attuale' (a schermo e sul foglio stampato) — mai dentro 'Attuale', che
    # resta il fisico da confrontare col conteggio. Stesso calcolo di 'Impegnato' in
    # Magazzino e Lista Fabbisogni (impegni_op_per_codice: commesse aperte in
    # ordine di priorita', anche di ALTRI codici padre che usano lo stesso
    # semilavorato, sostituzioni materiale comprese).
    try:
        impegni = {k.upper(): v for k, v in impegni_op_per_codice().items()}
    except Exception:
        db.session.rollback()
        impegni = None
    for r in righe:
        if impegni is None:
            r['impegnato'] = r['disponibile'] = None
            r['impegni'] = []
            continue
        lista = impegni.get((r.get('codice') or '').upper(), [])
        imp = round(sum(i['fabbisogno'] for i in lista), 3)
        r['impegnato'] = imp
        r['disponibile'] = round((r.get('giacenza_attuale') or 0) - imp, 3)
        r['impegni'] = [{'commessa': i['commessa'] or i['op_code'], 'op_code': i['op_code'],
                         'codice_articolo': i['codice_articolo'], 'quantita': round(i['fabbisogno'], 3)}
                        for i in lista]
    return righe


@magazzino_bp.route('/api/inventario-codice-padre/<codice_padre>')
def api_inventario_codice_padre(codice_padre):
    codice_padre = codice_padre.strip().upper()
    if not _righe_bom_attive_wood(codice_padre) and not GiacenzaWood.query.get(codice_padre) \
            and not DescrizioneCodiceWood.query.get(codice_padre):
        return jsonify({'trovato': False, 'codice_padre': codice_padre, 'righe': []})
    righe = _esplodi_codici_per_inventario(codice_padre)
    _aggiungi_impegnato_disponibile(righe)
    return jsonify({'trovato': True, 'codice_padre': codice_padre, 'righe': righe})


@magazzino_bp.route('/inventario-codice-padre-stampa/<codice_padre>')
def pagina_inventario_codice_padre_stampa(codice_padre):
    """
    Foglio stampabile e VUOTO (richiesta esplicita di Mauri) per fare
    l'inventario a cascata di un codice padre: un rigo per ogni codice
    della sua distinta base con una colonna bianca per la quantità
    contata, e — per i codici con Ciclo di Lavoro a più fasi — un rigo
    IN PIÙ per ciascuna fase/centro di costo (WIP), così chi va in
    officina con questo foglio può scrivere separatamente "fermi dopo la
    Segatrice" e "già oltre i Trapani" invece di un unico totale ambiguo.
    """
    codice_padre = codice_padre.strip().upper()
    righe = _aggiungi_impegnato_disponibile(_esplodi_codici_per_inventario(codice_padre))
    return render_template('magazzino/inventario_codice_padre_stampa.html',
        codice_padre=codice_padre, righe=righe)


@magazzino_bp.route('/api/inventario-codice-padre/salva', methods=['POST'])
def api_inventario_codice_padre_salva():
    """
    Salva un giro di conteggio mirato a un codice padre.

    Giacenze piane ('conteggi': {codice: quantita}) — stesso meccanismo
    audit-trail dell'Inventario Magazzino mensile: calcola il delta col
    valore precedente e lo registra come movimento di rettifica
    (_registra_movimento_giacenza, tipo 'rettifica_inventario'), MAI una
    sovrascrittura cieca.

    Suddivisione per fase ('conteggi_fasi': {codice: {centro_costo_id:
    quantita}}) — per i codici multi-fase: il foglio stampato elenca
    SEMPRE tutte le fasi di un codice multi-fase, quindi un conteggio
    inviato per quel codice è per definizione completo. Aggiorna (o crea)
    la riga WipFaseWood di ogni fase ricevuta con quantità > 0, rivalorizzata
    con lo stesso costo standard congelato usato da WIP Station
    (_valore_wip_a_fase); una fase ricevuta a 0 cancella la riga esistente
    (nessuna giacenza WIP = nessuna riga, stessa convenzione di
    _wip_fase_per_codice). Le fasi NON incluse nel payload restano
    invariate.
    """
    d = request.get_json(force=True)
    conteggi = d.get('conteggi') or {}
    conteggi_fasi = d.get('conteggi_fasi') or {}
    if not conteggi and not conteggi_fasi:
        return jsonify(ok=False, error='Nessun conteggio da salvare'), 400

    aggiornati = 0
    for codice, valore in conteggi.items():
        try:
            qta_contata = float(valore)
        except (TypeError, ValueError):
            continue
        codice = (codice or '').strip().upper()
        if not codice:
            continue
        g = GiacenzaWood.query.get(codice)
        qta_precedente = (g.quantita if g else 0) or 0
        if _registra_rettifica(codice, qta_contata, 'rettifica_inventario', 'Inventario Codice Padre'):
            aggiornati += 1

    fasi_aggiornate = 0
    for codice, fasi in conteggi_fasi.items():
        if not isinstance(fasi, dict) or not fasi:
            continue
        codice = (codice or '').strip().upper()
        fasi_valide = {c.centro_costo_id for c in CicloLavoroWood.query.filter_by(codice=codice).all()}
        if not fasi_valide:
            continue
        esistenti = {w.centro_costo_id: w for w in WipFaseWood.query.filter_by(codice=codice).all()}
        for centro_id_str, quantita in fasi.items():
            try:
                centro_id = int(centro_id_str)
                quantita = float(quantita or 0)
            except (TypeError, ValueError):
                continue
            if centro_id not in fasi_valide:
                continue
            w = esistenti.get(centro_id)
            if quantita <= 0:
                if w:
                    db.session.delete(w)
                    fasi_aggiornate += 1
                continue
            if w and w.quantita == quantita:
                continue  # nessuna variazione: non rivalorizzare inutilmente
            valore_unitario, versione_costo_id = _valore_wip_a_fase(codice, centro_id)
            if w:
                w.quantita = quantita
                w.valore_unitario = valore_unitario
                w.versione_costo_id = versione_costo_id
            else:
                db.session.add(WipFaseWood(codice=codice, centro_costo_id=centro_id, quantita=quantita,
                                            valore_unitario=valore_unitario, versione_costo_id=versione_costo_id))
            fasi_aggiornate += 1
    db.session.commit()
    log(f'Inventario Codice Padre: {aggiornati} giacenze rettificate, {fasi_aggiornate} righe WIP aggiornate')
    return jsonify(ok=True, aggiornati=aggiornati, fasi_aggiornate=fasi_aggiornate)


# ══════════════════════════════════════════════════════════════════════════════
#  KANBAN INVENTARIO — gruppi ARBITRARI decisi liberamente da Angelo, in
#  aggiunta (non in sostituzione) alle categorie fisse sopra. Un codice
#  qualunque tipo di approvvigionamento sia può finire nello stesso gruppo
#  Kanban di un altro con tipo diverso — l'unico criterio è quello che
#  Angelo decide caso per caso. Ogni gruppo ha una frequenza di conteggio
#  opzionale (ogni quanti giorni va ricontato) e può essere spezzato in
#  sottogruppi trascinando i codici dentro.
# ══════════════════════════════════════════════════════════════════════════════
@magazzino_bp.route('/inventario/kanban')
def pagina_inventario_kanban_gruppi():
    return render_template('magazzino/inventario_kanban_gruppi.html', active='inventario')


@magazzino_bp.route('/api/inventario/kanban-gruppi')
def api_inventario_kanban_gruppi():
    """Elenco dei gruppi Kanban di Angelo, con conteggio codici e stato
    scaduto/da fare in base alla frequenza impostata."""
    gruppi = GruppoInventarioWood.query.order_by(GruppoInventarioWood.sort_order, GruppoInventarioWood.id).all()
    conteggi = dict(db.session.query(CodiceInventarioWood.gruppo_id, db.func.count(CodiceInventarioWood.id))
                    .group_by(CodiceInventarioWood.gruppo_id).all())
    ora = datetime.utcnow()
    risultato = []
    for g in gruppi:
        giorni_da_ultimo = (ora - g.ultimo_inventario_il).days if g.ultimo_inventario_il else None
        scaduto = bool(g.frequenza_giorni and (giorni_da_ultimo is None or giorni_da_ultimo >= g.frequenza_giorni))
        risultato.append({
            'id': g.id, 'nome': g.nome, 'frequenza_giorni': g.frequenza_giorni,
            'n_codici': conteggi.get(g.id, 0),
            'ultimo_inventario_il': g.ultimo_inventario_il.strftime('%d/%m/%Y') if g.ultimo_inventario_il else None,
            'giorni_da_ultimo': giorni_da_ultimo, 'scaduto': scaduto,
        })
    return jsonify(risultato)


@magazzino_bp.route('/api/inventario/kanban-gruppi', methods=['POST'])
def api_inventario_kanban_crea_gruppo():
    d = request.get_json(force=True)
    nome = (d.get('nome') or '').strip()
    if not nome:
        return jsonify(ok=False, error='Il nome del gruppo è obbligatorio'), 400
    try:
        frequenza = int(d['frequenza_giorni']) if d.get('frequenza_giorni') not in (None, '') else None
    except (TypeError, ValueError):
        return jsonify(ok=False, error='Frequenza non valida'), 400
    if frequenza is not None and frequenza <= 0:
        return jsonify(ok=False, error='La frequenza deve essere maggiore di zero giorni'), 400
    max_ordine = db.session.query(db.func.max(GruppoInventarioWood.sort_order)).scalar() or 0
    g = GruppoInventarioWood(nome=nome, frequenza_giorni=frequenza, sort_order=max_ordine + 1)
    db.session.add(g)
    db.session.commit()
    return jsonify(ok=True, id=g.id)


@magazzino_bp.route('/api/inventario/kanban-gruppi/<int:gid>', methods=['PUT'])
def api_inventario_kanban_aggiorna_gruppo(gid):
    g = GruppoInventarioWood.query.get_or_404(gid)
    d = request.get_json(force=True)
    if 'nome' in d:
        nome = (d.get('nome') or '').strip()
        if not nome:
            return jsonify(ok=False, error='Il nome del gruppo è obbligatorio'), 400
        g.nome = nome
    if 'frequenza_giorni' in d:
        try:
            frequenza = int(d['frequenza_giorni']) if d.get('frequenza_giorni') not in (None, '') else None
        except (TypeError, ValueError):
            return jsonify(ok=False, error='Frequenza non valida'), 400
        if frequenza is not None and frequenza <= 0:
            return jsonify(ok=False, error='La frequenza deve essere maggiore di zero giorni'), 400
        g.frequenza_giorni = frequenza
    db.session.commit()
    return jsonify(ok=True)


@magazzino_bp.route('/api/inventario/kanban-gruppi/<int:gid>', methods=['DELETE'])
def api_inventario_kanban_elimina_gruppo(gid):
    """Elimina il gruppo (e i suoi sottogruppi/assegnazioni, a cascata) —
    NON tocca la giacenza o i codici stessi: solo lo smette di raggrupparli."""
    g = GruppoInventarioWood.query.get_or_404(gid)
    db.session.delete(g)
    db.session.commit()
    return jsonify(ok=True)


@magazzino_bp.route('/api/inventario/kanban-gruppi/<int:gid>/dettaglio')
def api_inventario_kanban_dettaglio_gruppo(gid):
    """Sottogruppi + codici assegnati (con descrizione/giacenza) — per la
    schermata di gestione (trascina i codici nei sottogruppi)."""
    g = GruppoInventarioWood.query.get_or_404(gid)
    sottogruppi = SottogruppoInventarioWood.query.filter_by(gruppo_id=gid).order_by(SottogruppoInventarioWood.sort_order).all()
    assegnazioni = (CodiceInventarioWood.query.filter_by(gruppo_id=gid)
                    .order_by(CodiceInventarioWood.sort_order).all())
    codici = [a.codice for a in assegnazioni]
    descrizioni = {d.codice: d.descrizione for d in DescrizioneCodiceWood.query.filter(DescrizioneCodiceWood.codice.in_(codici)).all()} if codici else {}
    return jsonify({
        'id': g.id, 'nome': g.nome, 'frequenza_giorni': g.frequenza_giorni,
        'sottogruppi': [{'id': s.id, 'nome': s.nome} for s in sottogruppi],
        'codici': [{'codice': a.codice, 'descrizione': descrizioni.get(a.codice, ''),
                    'sottogruppo_id': a.sottogruppo_id} for a in assegnazioni],
    })


@magazzino_bp.route('/api/inventario/kanban-gruppi/<int:gid>/sottogruppi', methods=['POST'])
def api_inventario_kanban_crea_sottogruppo(gid):
    GruppoInventarioWood.query.get_or_404(gid)
    d = request.get_json(force=True)
    nome = (d.get('nome') or '').strip()
    if not nome:
        return jsonify(ok=False, error='Il nome del sottogruppo è obbligatorio'), 400
    max_ordine = (db.session.query(db.func.max(SottogruppoInventarioWood.sort_order))
                  .filter_by(gruppo_id=gid).scalar()) or 0
    s = SottogruppoInventarioWood(gruppo_id=gid, nome=nome, sort_order=max_ordine + 1)
    db.session.add(s)
    db.session.commit()
    return jsonify(ok=True, id=s.id)


@magazzino_bp.route('/api/inventario/kanban-sottogruppi/<int:sid>', methods=['DELETE'])
def api_inventario_kanban_elimina_sottogruppo(sid):
    """Elimina il sottogruppo — i codici che c'erano dentro RESTANO nel
    gruppo padre, solo senza più un sottogruppo (sottogruppo_id -> NULL,
    già garantito da ondelete='SET NULL')."""
    s = SottogruppoInventarioWood.query.get_or_404(sid)
    db.session.delete(s)
    db.session.commit()
    return jsonify(ok=True)


@magazzino_bp.route('/api/inventario/kanban-ricerca-codici')
def api_inventario_kanban_ricerca_codici():
    """Widget di ricerca intelligente per aggiungere un codice a un gruppo
    Kanban — cerca in TUTTO il catalogo (Materiali/Parametri di
    Lavorazione), non solo tra i codici già assegnati a qualche gruppo.
    Segnala se il codice è già in un altro gruppo Kanban, per evitare di
    spostarlo per sbaglio credendo di aggiungerlo ex novo."""
    q = (request.args.get('q') or '').strip()
    if len(q) < 2:
        return jsonify([])
    like = f'%{q}%'
    righe = (DescrizioneCodiceWood.query
             .filter(db.or_(DescrizioneCodiceWood.codice.ilike(like), DescrizioneCodiceWood.descrizione.ilike(like)))
             .order_by(DescrizioneCodiceWood.codice).limit(30).all())
    codici = [r.codice for r in righe]
    gia_assegnati = {a.codice: a.gruppo for a in
                     CodiceInventarioWood.query.filter(CodiceInventarioWood.codice.in_(codici)).all()} if codici else {}
    return jsonify([{
        'codice': r.codice, 'descrizione': r.descrizione or '',
        'gia_in_gruppo': gia_assegnati[r.codice].nome if r.codice in gia_assegnati else None,
    } for r in righe])


@magazzino_bp.route('/api/inventario/kanban-assegna', methods=['POST'])
def api_inventario_kanban_assegna_codice():
    """Assegna un codice a un gruppo (e facoltativamente un sottogruppo) —
    se il codice era già in un ALTRO gruppo Kanban, lo sposta (un codice
    sta in un gruppo alla volta, non lo duplica)."""
    d = request.get_json(force=True)
    codice = (d.get('codice') or '').strip()
    gruppo_id = d.get('gruppo_id')
    sottogruppo_id = d.get('sottogruppo_id')
    if not codice or not gruppo_id:
        return jsonify(ok=False, error='Codice e gruppo sono obbligatori'), 400
    GruppoInventarioWood.query.get_or_404(gruppo_id)
    if sottogruppo_id:
        sg = SottogruppoInventarioWood.query.get_or_404(sottogruppo_id)
        if sg.gruppo_id != gruppo_id:
            return jsonify(ok=False, error='Il sottogruppo non appartiene a questo gruppo'), 400
    riga = CodiceInventarioWood.query.filter_by(codice=codice).first()
    max_ordine = (db.session.query(db.func.max(CodiceInventarioWood.sort_order))
                  .filter_by(gruppo_id=gruppo_id).scalar()) or 0
    if riga:
        riga.gruppo_id = gruppo_id
        riga.sottogruppo_id = sottogruppo_id
        riga.sort_order = max_ordine + 1
    else:
        db.session.add(CodiceInventarioWood(codice=codice, gruppo_id=gruppo_id,
                        sottogruppo_id=sottogruppo_id, sort_order=max_ordine + 1))
    db.session.commit()
    return jsonify(ok=True)


PIN_DIREZIONE_MAGAZZINO = os.environ.get('PIN_DIREZIONE', '1234')  # stesso PIN, stessa env var di Dichiarazione Produzione


@magazzino_bp.route('/api/inventario/<tipo>/nuovo-codice', methods=['POST'])
def api_inventario_nuovo_codice(tipo):
    """
    Aggiunge un codice nuovo a un gruppo — SOLO codice, descrizione e
    unità di misura: la quantità si stabilisce con l'inventario, non qui
    (stessa filosofia dell'import iniziale dal file Excel — mai un numero
    inserito 'a occhio' che poi nessuno controlla più davvero).
    """
    if tipo not in LABEL_TIPO_APPROVVIGIONAMENTO:
        return jsonify(ok=False, error='Categoria non valida'), 404
    d = request.get_json(force=True)
    codice = (d.get('codice') or '').strip()
    descrizione = (d.get('descrizione') or '').strip()
    unita_misura = (d.get('unita_misura') or '').strip()
    if not codice:
        return jsonify(ok=False, error='Il codice è obbligatorio'), 400
    if ArticoloApprovvigionamento.query.filter_by(codice=codice).first():
        return jsonify(ok=False, error=f'Il codice "{codice}" esiste già'), 409
    db.session.add(ArticoloApprovvigionamento(codice=codice, tipo_approvvigionamento=tipo, unita_misura=unita_misura))
    if descrizione and not DescrizioneCodiceWood.query.get(codice):
        db.session.add(DescrizioneCodiceWood(codice=codice, descrizione=descrizione))
    db.session.commit()
    return jsonify(ok=True)



@magazzino_bp.route('/api/inventario/kanban-riordina', methods=['POST'])
def api_inventario_kanban_riordina():
    """
    Salva il trascinamento di uno o più codici in un sottogruppo diverso
    (o fuori da ogni sottogruppo) dentro lo STESSO gruppo — stesso
    meccanismo drag & drop (Pointer Events) già usato per il Kanban
    Prodotti e per Avanzamento Commesse. Riceve la lista COMPLETA dei
    codici del gruppo, ciascuno col suo sottogruppo_id (None se fuori da
    ogni sottogruppo) e la posizione — riscrive sort_order in sequenza.
    """
    d = request.get_json(force=True)
    righe = d.get('righe') or []
    if not righe:
        return jsonify(ok=False, error='Nessuna riga da salvare'), 400
    for posizione, riga in enumerate(righe):
        codice = (riga.get('codice') or '').strip()
        assegnazione = CodiceInventarioWood.query.filter_by(codice=codice).first()
        if assegnazione:
            assegnazione.sottogruppo_id = riga.get('sottogruppo_id')
            assegnazione.sort_order = posizione
    db.session.commit()
    return jsonify(ok=True)


@magazzino_bp.route('/api/inventario/elimina-codice', methods=['POST'])
def api_inventario_elimina_codice():
    """
    Elimina un codice dal magazzino — richiede il PIN di Direzione (stesso
    usato in Dichiarazione Produzione), un'eliminazione non è mai
    reversibile con un semplice annulla. Toglie la classificazione
    (ArticoloApprovvigionamento) — GiacenzaWood e lo storico movimenti
    restano intatti per traccia, semplicemente il codice non compare più
    in nessun gruppo dell'Inventario.
    """
    d = request.get_json(force=True)
    pin = str(d.get('pin') or '').strip()
    if pin != PIN_DIREZIONE_MAGAZZINO:
        return jsonify(ok=False, error='PIN errato'), 403
    codice = (d.get('codice') or '').strip()
    a = ArticoloApprovvigionamento.query.filter_by(codice=codice).first()
    if not a:
        return jsonify(ok=False, error='Codice non trovato'), 404
    db.session.delete(a)
    db.session.commit()
    return jsonify(ok=True)


@magazzino_bp.route('/api/inventario/kanban-rimuovi/<path:codice>', methods=['DELETE'])
def api_inventario_kanban_rimuovi_codice(codice):
    """Toglie il codice dal sistema di gruppi Kanban — non tocca la
    giacenza né il codice stesso, smette solo di raggrupparlo."""
    riga = CodiceInventarioWood.query.filter_by(codice=codice.strip()).first()
    if riga:
        db.session.delete(riga)
        db.session.commit()
    return jsonify(ok=True)


@magazzino_bp.route('/api/inventario/kanban-conteggio/<int:gid>')
def api_inventario_kanban_conteggio(gid):
    """Stesso identico formato di /api/inventario/<tipo> (usata dalla
    schermata di conteggio), ma per i codici di un gruppo Kanban invece che
    di una categoria fissa — la stessa pagina di conteggio funziona per
    entrambi senza saperne la differenza."""
    g = GruppoInventarioWood.query.get_or_404(gid)
    assegnazioni = (CodiceInventarioWood.query.filter_by(gruppo_id=gid)
                    .order_by(CodiceInventarioWood.sort_order).all())
    codici = [a.codice for a in assegnazioni]
    descrizioni = {d.codice: d.descrizione for d in DescrizioneCodiceWood.query.filter(DescrizioneCodiceWood.codice.in_(codici)).all()} if codici else {}
    unita = {a.codice: a.unita_misura for a in ArticoloApprovvigionamento.query.filter(ArticoloApprovvigionamento.codice.in_(codici)).all()} if codici else {}
    giacenze = {gi.codice: gi for gi in GiacenzaWood.query.filter(GiacenzaWood.codice.in_(codici)).all()} if codici else {}
    sottogruppi = {s.id: s.nome for s in SottogruppoInventarioWood.query.filter_by(gruppo_id=gid).all()}
    righe = []
    for a in assegnazioni:
        gi = giacenze.get(a.codice)
        righe.append({
            'codice': a.codice, 'descrizione': descrizioni.get(a.codice, ''),
            'unita_misura': unita.get(a.codice, ''),
            'sottogruppo': sottogruppi.get(a.sottogruppo_id, ''),
            'giacenza_attuale': (gi.quantita if gi else 0) or 0,
            'mai_contato': gi is None,
        })
    return jsonify({'nome': g.nome, 'righe': righe})


@magazzino_bp.route('/inventario/kanban-gruppi/<int:gid>/stampa')
def pagina_inventario_kanban_stampa(gid):
    """Foglio di carta per il conteggio fisico — un codice per riga,
    organizzati per sottogruppo, con una colonna vuota da riempire a mano
    durante il giro in magazzino."""
    g = GruppoInventarioWood.query.get_or_404(gid)
    sottogruppi = SottogruppoInventarioWood.query.filter_by(gruppo_id=gid).order_by(SottogruppoInventarioWood.sort_order).all()
    assegnazioni = (CodiceInventarioWood.query.filter_by(gruppo_id=gid)
                    .order_by(CodiceInventarioWood.sort_order).all())
    codici = [a.codice for a in assegnazioni]
    descrizioni = {d.codice: d.descrizione for d in DescrizioneCodiceWood.query.filter(DescrizioneCodiceWood.codice.in_(codici)).all()} if codici else {}
    unita = {a.codice: a.unita_misura for a in ArticoloApprovvigionamento.query.filter(ArticoloApprovvigionamento.codice.in_(codici)).all()} if codici else {}

    sezioni = []
    per_sottogruppo = {}
    senza_sottogruppo = []
    for a in assegnazioni:
        riga = {'codice': a.codice, 'descrizione': descrizioni.get(a.codice, ''), 'unita_misura': unita.get(a.codice, '')}
        if a.sottogruppo_id:
            per_sottogruppo.setdefault(a.sottogruppo_id, []).append(riga)
        else:
            senza_sottogruppo.append(riga)
    for s in sottogruppi:
        if s.id in per_sottogruppo:
            sezioni.append({'nome': s.nome, 'righe': per_sottogruppo[s.id]})
    if senza_sottogruppo:
        sezioni.append({'nome': None, 'righe': senza_sottogruppo})

    return render_template('magazzino/inventario_kanban_stampa.html',
        gruppo=g, sezioni=sezioni, data_stampa=datetime.utcnow().strftime('%d/%m/%Y'))


@magazzino_bp.route('/api/categorie-acquisto')
def api_categorie_acquisto():
    """Elenco delle categorie di acquisto con il loro centro di costo
    assegnato (se c'è) — per la mappatura categoria → centro di costo."""
    config = {c.tipo_approvvigionamento: c for c in CategoriaAcquistoConfig.query.all()}
    return jsonify([{
        'tipo': tipo, 'etichetta': label,
        'centro_costo_id': config[tipo].centro_costo_id if tipo in config else None,
        'centro_costo_nome': config[tipo].centro_costo.nome if tipo in config and config[tipo].centro_costo else None,
    } for tipo, label in LABEL_TIPO_APPROVVIGIONAMENTO.items()])


@magazzino_bp.route('/api/categorie-acquisto/<tipo>', methods=['PUT'])
def api_categoria_acquisto_aggiorna(tipo):
    """Assegna (o toglie, se centro_costo_id è null) il centro di costo di
    riferimento per questa categoria di acquisto."""
    if tipo not in LABEL_TIPO_APPROVVIGIONAMENTO:
        return jsonify(ok=False, error='Categoria non valida'), 404
    d = request.get_json(force=True)
    centro_id = d.get('centro_costo_id')
    if centro_id is not None and not CentroCostoWood.query.get(centro_id):
        return jsonify(ok=False, error='Centro di costo non trovato'), 404
    riga = CategoriaAcquistoConfig.query.get(tipo)
    if not riga:
        riga = CategoriaAcquistoConfig(tipo_approvvigionamento=tipo)
        db.session.add(riga)
    riga.centro_costo_id = centro_id
    db.session.commit()
    return jsonify(ok=True)


@magazzino_bp.route('/api/sottogruppi-inventario/<tipo>')
def api_sottogruppi_lista(tipo):
    """Sottogruppi ARBITRARI (definiti da Angelo) dentro questa categoria,
    con quanti codici ci sono in ognuno."""
    if tipo not in LABEL_TIPO_APPROVVIGIONAMENTO:
        return jsonify(ok=False, error='Categoria non valida'), 404
    sottogruppi = SottogruppoInventario.query.filter_by(tipo_approvvigionamento=tipo).order_by(SottogruppoInventario.nome).all()
    conteggi = dict(db.session.query(ArticoloApprovvigionamento.sottogruppo_id, db.func.count(ArticoloApprovvigionamento.id))
                     .filter(ArticoloApprovvigionamento.tipo_approvvigionamento == tipo,
                             ArticoloApprovvigionamento.sottogruppo_id.isnot(None))
                     .group_by(ArticoloApprovvigionamento.sottogruppo_id).all())
    return jsonify([{
        'id': s.id, 'nome': s.nome, 'icona': s.icona, 'frequenza_inventario': s.frequenza_inventario,
        'n_codici': conteggi.get(s.id, 0),
    } for s in sottogruppi])


@magazzino_bp.route('/api/sottogruppi-inventario', methods=['POST'])
def api_sottogruppo_crea():
    """Crea un nuovo sottogruppo arbitrario dentro una categoria — il
    criterio di omogeneità (che cosa ci va dentro) lo decide Angelo,
    niente di fisso qui."""
    d = request.get_json(force=True)
    tipo = (d.get('tipo_approvvigionamento') or '').strip()
    nome = (d.get('nome') or '').strip()
    if tipo not in LABEL_TIPO_APPROVVIGIONAMENTO:
        return jsonify(ok=False, error='Categoria non valida'), 400
    if not nome:
        return jsonify(ok=False, error='Serve un nome per il sottogruppo'), 400
    frequenza = d.get('frequenza_inventario') or None
    if frequenza and frequenza not in FREQUENZE_INVENTARIO:
        return jsonify(ok=False, error='Frequenza non valida'), 400
    s = SottogruppoInventario(tipo_approvvigionamento=tipo, nome=nome, icona=(d.get('icona') or '📦'),
                               frequenza_inventario=frequenza)
    db.session.add(s)
    db.session.commit()
    return jsonify(ok=True, id=s.id)


@magazzino_bp.route('/api/sottogruppi-inventario/<int:sid>', methods=['PUT'])
def api_sottogruppo_aggiorna(sid):
    """Rinomina il sottogruppo o cambia la sua frequenza di inventario."""
    s = SottogruppoInventario.query.get_or_404(sid)
    d = request.get_json(force=True)
    if 'nome' in d:
        nome = (d['nome'] or '').strip()
        if not nome:
            return jsonify(ok=False, error='Il nome non può essere vuoto'), 400
        s.nome = nome
    if 'icona' in d:
        s.icona = d['icona'] or '📦'
    if 'frequenza_inventario' in d:
        frequenza = d['frequenza_inventario'] or None
        if frequenza and frequenza not in FREQUENZE_INVENTARIO:
            return jsonify(ok=False, error='Frequenza non valida'), 400
        s.frequenza_inventario = frequenza
    db.session.commit()
    return jsonify(ok=True)


@magazzino_bp.route('/api/sottogruppi-inventario/<int:sid>', methods=['DELETE'])
def api_sottogruppo_elimina(sid):
    """Elimina il sottogruppo — i codici che c'erano dentro tornano
    semplicemente nell'elenco piatto del gruppo principale (sottogruppo_id
    torna NULL da solo, ON DELETE SET NULL), non vengono toccati."""
    s = SottogruppoInventario.query.get_or_404(sid)
    db.session.delete(s)
    db.session.commit()
    return jsonify(ok=True)


@magazzino_bp.route('/api/inventario/assegna-sottogruppo', methods=['POST'])
def api_assegna_sottogruppo():
    """Sposta un codice in un sottogruppo (o lo toglie da tutti, se
    sottogruppo_id è null) — usato dal trascina/rilascia dell'Inventario."""
    d = request.get_json(force=True)
    codice = (d.get('codice') or '').strip()
    sottogruppo_id = d.get('sottogruppo_id')
    a = ArticoloApprovvigionamento.query.filter_by(codice=codice).first()
    if not a:
        return jsonify(ok=False, error='Codice non trovato'), 404
    if sottogruppo_id is not None and not SottogruppoInventario.query.get(sottogruppo_id):
        return jsonify(ok=False, error='Sottogruppo non trovato'), 404
    a.sottogruppo_id = sottogruppo_id
    db.session.commit()
    return jsonify(ok=True)


@magazzino_bp.route('/inventario-stampa/<tipo>')
def pagina_inventario_stampa(tipo):
    """
    Foglio stampabile per fare l'inventario a mano — un gruppo (o un solo
    sottogruppo, con ?sottogruppo=<id>) per foglio: codice, descrizione,
    unità di misura, e una colonna vuota dove scrivere il conteggio reale
    trovato in magazzino/officina.
    """
    if tipo not in LABEL_TIPO_APPROVVIGIONAMENTO:
        return 'Categoria non valida', 404
    sottogruppo_id = request.args.get('sottogruppo', type=int)
    query = ArticoloApprovvigionamento.query.filter_by(tipo_approvvigionamento=tipo)
    sottogruppo = None
    if sottogruppo_id:
        sottogruppo = SottogruppoInventario.query.get_or_404(sottogruppo_id)
        query = query.filter_by(sottogruppo_id=sottogruppo_id)
    articoli = query.order_by(ArticoloApprovvigionamento.codice).all()
    codici = [a.codice for a in articoli]
    descrizioni = {d.codice: d.descrizione for d in DescrizioneCodiceWood.query.filter(DescrizioneCodiceWood.codice.in_(codici)).all()} if codici else {}
    righe = [{'codice': a.codice, 'descrizione': descrizioni.get(a.codice, ''), 'unita_misura': a.unita_misura or ''}
             for a in articoli]
    return render_template('magazzino/inventario_stampa.html',
        titolo=LABEL_TIPO_APPROVVIGIONAMENTO[tipo], sottogruppo=sottogruppo, righe=righe)


@magazzino_bp.route('/api/schede_lavorazione_wood/radici')
def api_radici_schede_lavorazione():
    """
    Codici 'di vertice': compaiono come codice_padre in Distinta Base ma MAI
    come codice_figlio di nessun altro — usati per il prev/next della
    pagina (ogni 'Codice padre generale' è una di queste radici).
    """
    tutti_padri = {r[0] for r in db.session.query(DistintaBaseWood.codice_padre).distinct().all()}
    tutti_figli = {r[0] for r in db.session.query(DistintaBaseWood.codice_figlio).distinct().all()}
    return jsonify(sorted(tutti_padri - tutti_figli))


@magazzino_bp.route('/api/schede_lavorazione_wood/albero/<codice_radice>')
def api_albero_schede_lavorazione(codice_radice):
    """
    Tabella UNICA (non tre separate) per un 'Codice padre generale': ogni
    riga è una coppia padre/figlio della Distinta Base sotto quella radice,
    con tutte le specifiche macchina già compilate (o vuote se non ancora
    inserite) — esattamente come la tabella dello screenshot di riferimento.
    """
    codice_radice = codice_radice.strip().upper()
    coppie = _flatten_albero_lavorazione(codice_radice)
    viste, coppie_uniche = set(), []
    for p in coppie:
        if p not in viste:
            viste.add(p); coppie_uniche.append(p)
    if not coppie_uniche:
        return jsonify({'trovato': False, 'righe': []})

    schede = {(s.codice_padre, s.codice_figlio): s for s in
              SchedaLavorazioneWood.query.filter(
                  SchedaLavorazioneWood.codice_padre.in_({p for p, _ in coppie_uniche})).all()}

    # Quante fasi di Ciclo di Lavoro esistono per ogni codice_padre di questo albero — una sola query,
    # non una per riga: alimenta la nuova colonna "Ciclo di Lavoro" e il riepilogo sopra la tabella.
    # Padre e figlio sono entrambi articoli lavorabili/classificabili.
    codici_padre = {p for p, _ in coppie_uniche}
    codici_albero = codici_padre | {f for _, f in coppie_uniche}
    conteggio_fasi = dict(
        db.session.query(CicloLavoroWood.codice, db.func.count(CicloLavoroWood.id))
        .filter(CicloLavoroWood.codice.in_(codici_albero))
        .group_by(CicloLavoroWood.codice).all()
    )

    approvvigionamenti = {a.codice: a for a in ArticoloApprovvigionamento.query.filter(ArticoloApprovvigionamento.codice.in_(codici_albero)).all()}
    mappe_masterwork = {m.codice_ironproduction: m.codice_masterwork for m in
                         MappaCodiceMasterWork.query.filter(MappaCodiceMasterWork.codice_ironproduction.in_(codici_albero)).all()}
    righe = []
    for padre, figlio in sorted(coppie_uniche, key=lambda x: x[0]):
        s = schede.get((padre, figlio))
        righe.append({
            'id': s.id if s else None, 'codice_padre': padre, 'codice_figlio': figlio,
            'n_fasi_ciclo_lavoro_padre': conteggio_fasi.get(padre, 0),
            'n_fasi_ciclo_lavoro_figlio': conteggio_fasi.get(figlio, 0),
            'codice_masterwork_figlio': mappe_masterwork.get(figlio, ''),
            # I parametri articolo sono indipendenti: sia il padre sia il figlio
            # possono essere materia prima, laserato, acquisto ecc. e avere U.M./ciclo propri.
            'approvvigionamento_padre': {'tipo_approvvigionamento': approvvigionamenti.get(padre).tipo_approvvigionamento if approvvigionamenti.get(padre) else 'DA_CLASSIFICARE', 'unita_misura': approvvigionamenti.get(padre).unita_misura if approvvigionamenti.get(padre) else ''},
            'approvvigionamento_figlio': {'tipo_approvvigionamento': approvvigionamenti.get(figlio).tipo_approvvigionamento if approvvigionamenti.get(figlio) else 'DA_CLASSIFICARE', 'unita_misura': approvvigionamenti.get(figlio).unita_misura if approvvigionamenti.get(figlio) else ''},
            'lunghezza_barra_mm': s.lunghezza_barra_mm if s else None,
            'spessore_mm': s.spessore_mm if s else None,
            'pezzi_per_barra': s.pezzi_per_barra if s else None,
            'sviluppo': s.sviluppo if s else '',
            'matrice_id': s.matrice_id if s else None,
            'matrice_codice': (s.matrice.codice if s and s.matrice else None),
            'punto_zero': s.punto_zero if s else '',
            'indice_assorbimento': s.indice_assorbimento if s else '',
            'rullo_id': s.rullo_id if s else None,
            'rullo_codice': (s.rullo.codice if s and s.rullo else None),
            'contromatrice_id': s.contromatrice_id if s else None,
            'contromatrice_codice': (s.contromatrice.codice if s and s.contromatrice else None),
            'impostazione_satinatrice': s.impostazione_satinatrice if s else '',
            'note': s.note if s else '',
        })
    return jsonify({'trovato': True, 'righe': righe})


@magazzino_bp.route('/api/schede_lavorazione_wood/da-trasferire')
def api_schede_da_trasferire():
    """
    DIAGNOSTICA — trova righe di SchedaLavorazioneWood con parametri già
    compilati ma il cui FIGLIO non ha nessun Ciclo di Lavoro proprio (quindi
    ora inibite dalla nuova tabella) — quasi sempre perché i parametri
    furono inseriti quando la distinta non era ancora scomposta fino in
    fondo, e in realtà appartengono a un figlio più a valle di QUEL codice
    (es. dati su C12→C12-F, ma C12-F è a sua volta padre di C121 che ha il
    ciclo vero). Per ogni riga così, propone come possibili destinazioni i
    FIGLI DIRETTI del codice orfano che HANNO un ciclo di lavoro proprio —
    non trasferisce niente da solo: Angelo sceglie dove, o elimina se il
    dato è ormai duplicato/obsoleto.
    """
    CAMPI_PARAMETRO = ['lunghezza_barra_mm', 'spessore_mm', 'pezzi_per_barra', 'sviluppo',
                        'matrice_id', 'punto_zero', 'indice_assorbimento', 'rullo_id',
                        'contromatrice_id', 'impostazione_satinatrice']

    tutte = SchedaLavorazioneWood.query.all()
    if not tutte:
        return jsonify([])

    codici_figlio = {s.codice_figlio for s in tutte}
    conteggio_fasi = dict(
        db.session.query(CicloLavoroWood.codice, db.func.count(CicloLavoroWood.id))
        .filter(CicloLavoroWood.codice.in_(codici_figlio))
        .group_by(CicloLavoroWood.codice).all()
    )

    orfane = [s for s in tutte
              if conteggio_fasi.get(s.codice_figlio, 0) == 0
              and any(getattr(s, c) not in (None, '') for c in CAMPI_PARAMETRO)]
    if not orfane:
        return jsonify([])

    # Figli diretti (in Distinta Base) di ogni codice orfano, per proporre
    # dove andrebbero spostati i suoi parametri — solo quelli che hanno
    # DAVVERO un ciclo di lavoro proprio, altrimenti la proposta non
    # risolverebbe nulla.
    codici_orfani = {s.codice_figlio for s in orfane}
    figli_diretti = {}
    for dbw in DistintaBaseWood.query.filter(DistintaBaseWood.codice_padre.in_(codici_orfani)).all():
        if conteggio_fasi.get(dbw.codice_figlio) or CicloLavoroWood.query.filter_by(codice=dbw.codice_figlio).first():
            figli_diretti.setdefault(dbw.codice_padre, []).append(dbw.codice_figlio)

    return jsonify([{
        'id': s.id, 'codice_padre': s.codice_padre, 'codice_figlio': s.codice_figlio,
        'lunghezza_barra_mm': s.lunghezza_barra_mm, 'spessore_mm': s.spessore_mm,
        'pezzi_per_barra': s.pezzi_per_barra, 'sviluppo': s.sviluppo,
        'punto_zero': s.punto_zero, 'indice_assorbimento': s.indice_assorbimento,
        'impostazione_satinatrice': s.impostazione_satinatrice, 'note': s.note,
        'candidati': figli_diretti.get(s.codice_figlio, []),
    } for s in orfane])


@magazzino_bp.route('/api/schede_lavorazione_wood/<int:sid>/trasferisci', methods=['POST'])
def api_scheda_trasferisci(sid):
    """
    Sposta i parametri macchina di una riga orfana (id=sid, codice_padre/
    codice_figlio) sulla coppia (codice_figlio, destinazione) — dove
    'destinazione' è UN FIGLIO VERO che ha un ciclo di lavoro proprio.
    Se la destinazione ha già una sua riga con dati, questi NON vengono
    sovrascritti — solo i campi ancora vuoti là vengono riempiti con
    quelli della riga orfana, per non perdere lavoro già fatto sul figlio
    giusto. La riga orfana viene poi eliminata (i dati non restano duplicati
    in due posti).
    """
    d = request.get_json(force=True)
    destinazione = (d.get('destinazione') or '').strip().upper()
    if not destinazione:
        return jsonify({'errore': True, 'messaggio': 'Indica il codice figlio di destinazione'}), 400
    orfana = SchedaLavorazioneWood.query.get_or_404(sid)

    CAMPI = ['lunghezza_barra_mm', 'spessore_mm', 'pezzi_per_barra', 'sviluppo', 'matrice_id',
             'punto_zero', 'indice_assorbimento', 'rullo_id', 'contromatrice_id',
             'impostazione_satinatrice', 'note']
    target = SchedaLavorazioneWood.query.filter_by(codice_padre=orfana.codice_figlio, codice_figlio=destinazione).first()
    if not target:
        target = SchedaLavorazioneWood(codice_padre=orfana.codice_figlio, codice_figlio=destinazione)
        db.session.add(target)
    for campo in CAMPI:
        valore_target = getattr(target, campo)
        if valore_target in (None, ''):
            setattr(target, campo, getattr(orfana, campo))
    db.session.delete(orfana)
    db.session.commit()
    return jsonify({'ok': True})


@magazzino_bp.route('/api/mappa-codici-masterwork/ricerca')
def api_ricerca_mappa_codici_masterwork():
    """
    Menù a ricerca intelligente per il campo 'Codice MasterWork' della
    Tabella di Lavorazione — cerca tra le corrispondenze GIÀ INSERITE
    (codice_masterwork o codice_ironproduction), per riconoscimento rapido
    se una convenzione di nome simile è già stata usata altrove (es. digiti
    'S-14' e vedi che S-14-A, S-14-B, S-14-C sono già stati assegnati ad
    altri codici) — evita typo e duplicati di nomenclatura. Suggerisce, non
    obbliga: il campo resta testo libero, un codice MasterWork nuovo mai
    visto prima si può sempre digitare per intero.
    """
    q = (request.args.get('q') or '').strip()
    if len(q) < 2:
        return jsonify([])
    like = f'%{q}%'
    righe = (MappaCodiceMasterWork.query
             .filter(db.or_(MappaCodiceMasterWork.codice_masterwork.ilike(like),
                             MappaCodiceMasterWork.codice_ironproduction.ilike(like)))
             .order_by(MappaCodiceMasterWork.codice_masterwork).limit(30).all())
    q_lower = q.lower()
    lista = [{'codice_masterwork': m.codice_masterwork, 'codice_ironproduction': m.codice_ironproduction,
              'fase_masterwork': m.fase_masterwork} for m in righe]
    lista.sort(key=lambda r: (0 if r['codice_masterwork'].lower().startswith(q_lower) else 1, r['codice_masterwork']))
    return jsonify(lista)


@magazzino_bp.route('/api/mappa-codici-masterwork/per-codice-ironproduction', methods=['PUT'])
def api_mappa_codice_masterwork_upsert():
    """
    Salvataggio INLINE della corrispondenza MasterWork, una per riga della
    Tabella di Lavorazione (accanto al codice figlio, non in una sezione
    separata) — Angelo la compila lì dove serve, mentre guarda il codice
    a cui si riferisce. Aggiorna se esiste già una corrispondenza per
    questo codice_ironproduction, la crea se non c'è, la cancella se il
    valore mandato è vuoto (campo svuotato in tabella = nessuna
    corrispondenza necessaria).

    'fase_masterwork' FACOLTATIVA — da valorizzare quando lo STESSO
    codice_masterwork (es. 'PINX110') serve a PIU' righe diverse di questa
    tabella (PINX110-A, PINX110-B, PINX110 stesso...), ciascuna una fase
    diversa dello stesso pezzo fisico su MasterWork: senza distinguerle,
    ogni dichiarazione di quel codice — qualunque fase fosse davvero —
    finiva tradotta sempre nello stesso componente IronProduction.
    """
    d = request.get_json(force=True)
    codice_ip = (d.get('codice_ironproduction') or '').strip()
    codice_mw = (d.get('codice_masterwork') or '').strip()
    fase_mw = (d.get('fase_masterwork') or '').strip() or None
    if not codice_ip:
        return jsonify({'errore': True, 'messaggio': 'Codice IronProduction mancante'}), 400

    if codice_mw:
        # BUG REALE TROVATO E CORRETTO (segnalato: la Ripartizione Produzione
        # su S-20 non divideva mai la produzione tra M17-SRF e M17-SRI —
        # 'li tiene solo su 1', campi vuoti sull'altro): la Ripartizione si
        # attiva SOLO quando la dichiarazione atterra sul codice PADRE che
        # ha il flag attivo (qui S-20) — se invece una mappatura MasterWork
        # punta DIRETTAMENTE a uno dei due figli (es. 'fase B' → M17-SRF),
        # la dichiarazione atterra già lì, bypassando del tutto il padre e
        # la sua ripartizione: l'altro figlio (M17-SRI) non riceve mai
        # nulla, esattamente il sintomo segnalato. Ora, prima di salvare,
        # controlla se il codice scelto è figlio di un padre con
        # ripartizione_produzione attiva — se sì, blocca e spiega di
        # mappare il PADRE invece del figlio specifico, lasciando che sia
        # la ripartizione a dividere in automatico.
        riga_padre = DistintaBaseWood.query.filter_by(codice_figlio=codice_ip).first()
        if riga_padre:
            padre = ParametriLavorazioneWood.query.get(riga_padre.codice_padre)
            if padre and padre.ripartizione_produzione:
                return jsonify({'errore': True, 'messaggio':
                    f'"{codice_ip}" è un componente di "{riga_padre.codice_padre}", che ha la Ripartizione Produzione '
                    f'attiva — le dichiarazioni MasterWork per questo lavoro vanno mappate sul codice PADRE '
                    f'"{riga_padre.codice_padre}" (non su "{codice_ip}" direttamente): è la ripartizione a dividere '
                    f'automaticamente la quantità tra tutti i suoi componenti. Mappando qui, questo componente '
                    f'riceverebbe tutto, e gli altri (es. i suoi "fratelli" nella stessa distinta) resterebbero a zero.'
                }), 409

    esistente = MappaCodiceMasterWork.query.filter_by(codice_ironproduction=codice_ip).first()

    if not codice_mw:
        if esistente:
            db.session.delete(esistente)
            db.session.commit()
        return jsonify({'ok': True, 'cancellato': True})

    conflitto = MappaCodiceMasterWork.query.filter(
        MappaCodiceMasterWork.codice_masterwork == codice_mw,
        MappaCodiceMasterWork.fase_masterwork == fase_mw,
        MappaCodiceMasterWork.codice_ironproduction != codice_ip).first()
    if conflitto:
        # NUOVO (richiesto: 'S-20 fase B' deve avanzare CONTEMPORANEAMENTE
        # sia S-20 che M17-SFS — MasterWork non li distingue, la stessa
        # fase fisica serve entrambi i codici): il conflitto è permesso, non
        # bloccato, SOLO quando i due codici sono già collegati come
        # padre/figlio in distinta base (DistintaBaseWood, in un verso o
        # nell'altro) — mai tra codici scollegati, altrimenti la regola
        # perderebbe senso e diventerebbe un modo per aggirare la
        # validazione su accoppiamenti arbitrari. Vedi _bersagli_masterwork
        # in blueprints/produzione_pp/routes.py per come viene poi usato
        # in fase di consuntivo (ciascun bersaglio avanza per la propria
        # quota, presa dal coefficiente di distinta base — MAI diviso tra
        # loro).
        collegati = (
            DistintaBaseWood.query.filter_by(codice_padre=codice_ip, codice_figlio=conflitto.codice_ironproduction).first() or
            DistintaBaseWood.query.filter_by(codice_padre=conflitto.codice_ironproduction, codice_figlio=codice_ip).first()
        )
        if not collegati:
            # BUG REALE TROVATO E CORRETTO (segnalato: 'S-20 fase A' deve
            # dividersi 0,5/0,5 fra M17-SRF e M17-SRI, entrambi figli di
            # S-20 — ma il salvataggio del secondo dei due veniva bloccato
            # come conflitto): il controllo sopra riconosce SOLO un legame
            # padre/figlio DIRETTO fra i due codici in conflitto. M17-SRF e
            # M17-SRI però non sono padre/figlio fra loro — sono FRATELLI,
            # entrambi figli di S-20 — esattamente il caso per cui esiste
            # la Ripartizione Produzione (dividere una dichiarazione fra i
            # figli di uno stesso padre). Il controllo diretto da solo non
            # lo contemplava mai. Ora, se non c'è un legame diretto, si
            # controlla anche se i due codici sono fratelli sotto lo stesso
            # padre in distinta base.
            #
            # CORREZIONE: il primo tentativo richiedeva ANCHE che il padre
            # avesse il flag 'Ripartizione Produzione' attivo — requisito
            # che NON era nel commento/design originale qui sopra (parla
            # solo di 'collegati come padre/figlio', senza menzionare quel
            # flag) e che nella pratica ha continuato a bloccare il caso
            # reale: il flag era spuntato sui FIGLI (M17-SRF/M17-SRI, per
            # la LORO propria ripartizione verso i rispettivi sotto-livelli
            # M17RF*/M17RI*), non sul padre comune S-20. Essere fratelli
            # sotto lo stesso padre in distinta base è di per sé un legame
            # sufficientemente esplicito e controllato (mai fra codici
            # scollegati) — non serve anche quel flag, che è un meccanismo
            # a parte (dividere una dichiarazione che atterra DIRETTAMENTE
            # sul padre, non collegato al caso qui di due mappature
            # separate sulla stessa fase).
            #
            # BUG REALE TROVATO E CORRETTO (segnalato: bloccava ANCORA
            # M17-SRF/M17-SRI nonostante siano davvero entrambi figli di
            # S-20): usava .first() per trovare 'il' padre di ciascun
            # codice, ma un codice componente può comparire come figlio in
            # PIÙ punti della distinta base (lo stesso pezzo riusato in
            # assiemi diversi — normalissimo in una BOM) — .first() poteva
            # quindi pescare un padre diverso da S-20 per uno dei due
            # codici, e il confronto falliva anche quando esisteva
            # comunque un padre comune. Ora si guardano TUTTI i padri
            # possibili di entrambi i codici e si cerca un'intersezione.
            padri_ip = {r.codice_padre for r in DistintaBaseWood.query.filter_by(codice_figlio=codice_ip).all()}
            padri_conflitto = {r.codice_padre for r in DistintaBaseWood.query.filter_by(codice_figlio=conflitto.codice_ironproduction).all()}
            if padri_ip & padri_conflitto:
                collegati = True
        if not collegati:
            # Messaggio reso più chiaro (era 'X è già associato a X' quando il
            # conflitto era con la mappatura generica del codice padre stesso —
            # confuso, sembrava un errore invece di spiegare cosa fare): dice
            # ESPLICITAMENTE su quale altra riga si trova già l'abbinamento, e
            # cosa fare per procedere comunque (usare una fase diversa).
            if fase_mw:
                messaggio = (f'"{codice_mw}" (fase "{fase_mw}") è già assegnato alla riga "{conflitto.codice_ironproduction}". '
                             f'Se questa riga è una fase diversa dello stesso pezzo, usa una fase diversa da "{fase_mw}" '
                             f'(es. "{fase_mw}2"); se invece questa stessa fase deve avanzare più codici insieme, '
                             f'"{codice_ip}" e "{conflitto.codice_ironproduction}" devono prima essere collegati come '
                             f'padre/figlio in distinta base; altrimenti rimuovi prima l\'abbinamento sulla riga '
                             f'"{conflitto.codice_ironproduction}".')
            else:
                messaggio = (f'"{codice_mw}" (senza fase) è già assegnato alla riga "{conflitto.codice_ironproduction}". '
                             f'Se questo codice MasterWork ha più fasi diverse per componenti diversi, inserisci anche la '
                             f'fase qui sotto (scegliendola dal menu) invece di lasciarla vuota.')
            return jsonify({'errore': True, 'messaggio': messaggio}), 409

    if esistente:
        esistente.codice_masterwork = codice_mw
        esistente.fase_masterwork = fase_mw
    else:
        db.session.add(MappaCodiceMasterWork(codice_ironproduction=codice_ip, codice_masterwork=codice_mw, fase_masterwork=fase_mw))
    try:
        db.session.commit()
    except IntegrityError:
        # BUG REALE TROVATO E CORRETTO (segnalato con uno screenshot: 'Il
        # server ha risposto in modo inatteso (codice 500)'): riprodotto
        # esattamente con due richieste quasi simultanee (fili separati,
        # non solo in sequenza) — il controllo di conflitto applicativo qui
        # sopra esclude SEMPRE la riga corrente (codice_ironproduction !=
        # codice_ip), quindi non protegge da un doppio inserimento quasi
        # contemporaneo della STESSA riga con lo STESSO valore (es. tabula
        # rapidamente dal campo Codice al campo Fase): la seconda richiesta
        # arrivava fino al commit, rompeva il vincolo di unicità del
        # database (codice_masterwork + fase_masterwork) e usciva come
        # eccezione mai catturata.
        #
        # Non basta però un 'ok' generico qui: nella finestra di corsa più
        # stretta possibile, potrebbe essere arrivata prima una riga
        # DIVERSA (altro codice_ironproduction) con lo stesso valore — un
        # conflitto VERO, non un doppio invio innocuo della stessa riga.
        # Dopo il rollback, si rilegge chi ha davvero vinto: se è la
        # riga corrente, il valore voluto è comunque salvato (nessun
        # errore da mostrare); se è una riga diversa, è lo stesso
        # conflitto già gestito sopra — mai nascosto in silenzio.
        db.session.rollback()
        vincitore = MappaCodiceMasterWork.query.filter_by(
            codice_masterwork=codice_mw, fase_masterwork=fase_mw).first()
        if vincitore and vincitore.codice_ironproduction != codice_ip:
            messaggio = (f'"{codice_mw}"' + (f' (fase "{fase_mw}")' if fase_mw else ' (senza fase)') +
                         f' è stato appena assegnato alla riga "{vincitore.codice_ironproduction}" da un altro invio quasi simultaneo. Riprova.')
            return jsonify({'errore': True, 'messaggio': messaggio}), 409
        return jsonify({'ok': True, 'nota': 'Valore già salvato da un invio quasi simultaneo — nessuna modifica necessaria.'})
    return jsonify({'ok': True})


@magazzino_bp.route('/api/parametri_lavorazione_wood/ripartizione', methods=['PUT'])
def api_toggle_ripartizione_produzione():
    """
    Attiva/disattiva inline il flag 'ripartizione_produzione' per un codice
    — stesso pattern del toggle inline della Corrispondenza MasterWork,
    compilabile da Angelo direttamente sulla riga della Tabella di
    Lavorazione senza aprire un form a parte. Crea la riga in
    parametri_lavorazione_wood se il codice non ne aveva ancora una (un
    codice può avere questo flag senza avere nessun altro parametro
    macchina impostato).

    Uso previsto: codici come M17-SRI/M17-SRF (Fronte/Retro di un
    cavalletto) dove MasterWork dichiara SEMPRE con lo stesso codice
    padre e la STESSA fase per entrambi i componenti — nessun modo di
    sapere quale dei due sia stato davvero lavorato. Con il flag attivo,
    _esplodi_fino_a_semilavorati_dichiarabili divide la quantità dichiarata
    in parti (quasi) uguali tra i figli di primo livello invece di
    applicarla per intero a ciascuno.
    """
    d = request.get_json(force=True)
    codice = (d.get('codice') or '').strip().upper()
    attivo = bool(d.get('ripartizione_produzione'))
    if not codice:
        return jsonify({'errore': True, 'messaggio': 'Codice obbligatorio'}), 400

    esistente = ParametriLavorazioneWood.query.get(codice)
    if esistente:
        esistente.ripartizione_produzione = attivo
    else:
        db.session.add(ParametriLavorazioneWood(codice=codice, ripartizione_produzione=attivo))
    db.session.commit()
    return jsonify({'ok': True, 'codice': codice, 'ripartizione_produzione': attivo})


@magazzino_bp.route('/api/schede_lavorazione_wood', methods=['POST'])
def api_upsert_scheda_lavorazione():
    d = request.get_json(force=True)
    padre = (d.get('codice_padre') or '').strip().upper()
    figlio = (d.get('codice_figlio') or '').strip().upper()
    if not padre or not figlio:
        return jsonify({'errore': True, 'messaggio': 'Codice padre e figlio sono obbligatori'}), 400
    try:
        lunghezza_barra_mm = float(d['lunghezza_barra_mm']) if d.get('lunghezza_barra_mm') not in (None, '') else None
        spessore_mm = float(d['spessore_mm']) if d.get('spessore_mm') not in (None, '') else None
        pezzi_per_barra = float(d['pezzi_per_barra']) if d.get('pezzi_per_barra') not in (None, '') else None
        matrice_id = int(d['matrice_id']) if d.get('matrice_id') not in (None, '') else None
        rullo_id = int(d['rullo_id']) if d.get('rullo_id') not in (None, '') else None
        contromatrice_id = int(d['contromatrice_id']) if d.get('contromatrice_id') not in (None, '') else None
    except (TypeError, ValueError):
        return jsonify({'errore': True, 'messaggio': 'Valori numerici non validi'}), 400
    if matrice_id and not MatriceWood.query.get(matrice_id):
        return jsonify({'errore': True, 'messaggio': 'Matrice non trovata'}), 404
    if rullo_id and not RulloWood.query.get(rullo_id):
        return jsonify({'errore': True, 'messaggio': 'Rullo non trovato'}), 404
    if contromatrice_id and not ContromatriceWood.query.get(contromatrice_id):
        return jsonify({'errore': True, 'messaggio': 'Contromatrice non trovata'}), 404

    valori = dict(
        lunghezza_barra_mm=lunghezza_barra_mm, spessore_mm=spessore_mm, pezzi_per_barra=pezzi_per_barra,
        sviluppo=(d.get('sviluppo') or '').strip(), matrice_id=matrice_id,
        punto_zero=(d.get('punto_zero') or '').strip(),
        indice_assorbimento=(d.get('indice_assorbimento') or '').strip(),
        rullo_id=rullo_id, contromatrice_id=contromatrice_id,
        impostazione_satinatrice=(d.get('impostazione_satinatrice') or '').strip(),
        note=(d.get('note') or '').strip(),
    )
    esistente = SchedaLavorazioneWood.query.filter_by(codice_padre=padre, codice_figlio=figlio).first()
    if esistente:
        for k, v in valori.items():
            setattr(esistente, k, v)
        rid = esistente.id
    else:
        r = SchedaLavorazioneWood(codice_padre=padre, codice_figlio=figlio, **valori)
        db.session.add(r); db.session.flush()
        rid = r.id
    db.session.commit()
    return jsonify({'ok': True, 'id': rid})


@magazzino_bp.route('/api/schede_lavorazione_wood/<int:rid>', methods=['DELETE'])
def api_elimina_scheda_lavorazione(rid):
    r = SchedaLavorazioneWood.query.get_or_404(rid)
    db.session.delete(r); db.session.commit()
    return jsonify({'ok': True})


# ══════════════════════════════════════════════════════════════════════════════
#  INTEGRAZIONE MASTERLEDGER (Iron Segnaletica) — carico magazzino per i
#  materiali "da officina interna" (ferro per lavorazioni, filo di saldatura,
#  DPI/consumabili...) quando MasterLedger registra un'Entrata Merci per un
#  articolo classificato come tale (non destinato a MasterLogistic-WMS).
#  Endpoint SEPARATI da quelli usati dall'interfaccia di questa app (che
#  restano aperti, uso interno): qui serve sempre il token
#  MASTERLEDGER_API_TOKEN, stesso schema Bearer già usato per l'integrazione
#  PP (vedi blueprints/produzione_pp/routes.py::_api_auth) ma con una chiave
#  indipendente — così le due integrazioni si possono revocare separatamente.
#  Riusa _registra_movimento_giacenza già definita sopra in questo file:
#  stesso magazzino (GiacenzaWood), stesso storico movimenti
#  (MovimentoGiacenzaWood), nessuna tabella nuova.
# ══════════════════════════════════════════════════════════════════════════════
def _auth_masterledger():
    token = current_app.config.get('MASTERLEDGER_API_TOKEN', '')
    if not token:
        return jsonify(ok=False, error="API MasterLedger disabilitata: configurare MASTERLEDGER_API_TOKEN"), 503
    bearer = request.headers.get('Authorization', '')
    got = bearer[7:].strip() if bearer.lower().startswith('bearer ') else request.headers.get('X-MasterLedger-Token', '')
    if got != token:
        return jsonify(ok=False, error="non autorizzato"), 401


@magazzino_bp.route('/api/masterledger/carico_magazzino_produzione', methods=['POST'])
def api_masterledger_carico():
    """
    Notifica di arrivo merce da un'Entrata Merci di MasterLedger. Applica un
    carico (quantita positiva) alla giacenza del codice indicato — stesso
    motore di _registra_movimento_giacenza usato dalla rettifica manuale,
    ma con tipo movimento distinto ('carico_masterledger') per restare
    tracciabile nello storico come arrivato dall'integrazione, non da un
    click umano. Non crea l'articolo in ArticoloApprovvigionamento se manca:
    la classificazione (tipo/unità di misura) resta responsabilità di questa
    app, MasterLedger manda solo il movimento fisico.
    """
    auth = _auth_masterledger()
    if auth:
        return auth
    d = request.get_json(force=True) or {}
    sku = (d.get('sku') or '').strip()
    if not sku:
        return jsonify(ok=False, error='sku obbligatorio'), 400
    try:
        quantita = float(d.get('quantita'))
    except (TypeError, ValueError):
        return jsonify(ok=False, error='quantita non valida'), 400
    if quantita <= 0:
        return jsonify(ok=False, error='quantita deve essere positiva (questo endpoint carica soltanto, non scarica)'), 400

    riferimento = (d.get('doc_riferimento') or '').strip()
    note = (d.get('note') or '').strip()
    _registra_movimento_giacenza(sku, quantita, 'carico_masterledger', riferimento=riferimento, note=note)
    db.session.commit()
    g = GiacenzaWood.query.get(sku)
    return jsonify(ok=True, sku=sku, quantita_totale=g.quantita if g else quantita)


@magazzino_bp.route('/api/masterledger/giacenza', methods=['GET'])
def api_masterledger_giacenza():
    """
    Lettura giacenza attuale, stesso formato semplice {sku: {stock,
    scorta_minima, unita_misura}} già usato da MasterLogistic-WMS
    (get_magazzino_wms) — così il client MasterLedger può riusare la stessa
    forma di parsing per entrambe le integrazioni.
    """
    auth = _auth_masterledger()
    if auth:
        return auth
    scorte_minime = {s.codice: s.scorta_minima for s in ScortaMinimaWood.query.all()}
    approvvigionamenti = {a.codice: a.unita_misura for a in ArticoloApprovvigionamento.query.all()}
    return jsonify({
        g.codice: {
            'stock': g.quantita or 0,
            'scorta_minima': scorte_minime.get(g.codice, 0),
            'unita_misura': approvvigionamenti.get(g.codice, ''),
        } for g in GiacenzaWood.query.all()
    })

