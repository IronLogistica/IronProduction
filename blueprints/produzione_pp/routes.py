import os
import re
import uuid
import requests
from datetime import datetime, date, timedelta
from flask import Blueprint, current_app, jsonify, render_template, request, Response
from sqlalchemy.exc import IntegrityError
from models import (_ordine_impegno, chiave_rilascio, db, log, SostituzioneMaterialeOP, AggiuntaMaterialeOP, OrdineProduzione, EventoConsuntivoPP, AuditPP,
                    STATI_ORDINE_PP, ASA_MASTERWORK, prossimo_codice_ordine_pp,
                    prossimo_numero_commessa, GiacenzaWood, MovimentoGiacenzaWood, CicloLavoroWood,
                    CentroCostoWood, VarianzaProduzioneWood, ArticoloApprovvigionamento,
                    CostoStandardVersioneWood, LegameCostoStandardOrdineWood, DistintaBaseWood,
                    CostoStandardVersioneDettaglioWood, OrdineAcquistoWood, RigaOrdineAcquistoWood,
                    CostoStandardVersioneFaseWood, ManodoperaRealeWood,
                    SogliaAllarmeVarianzaWood, ContoContabileMappaWood, MovimentoContabileWood,
                    VOCI_CONTABILI_WOOD, assicura_conti_contabili_wood, SchedaLavorazioneWood,
                    NumeroListaLavoroWood, AvvisoScostamentoWood, ArticoloML, DescrizioneCodiceWood,
                    FotoArticolo, KanbanProdotto, kanban_per_codice, storico_aggiungi_auto, ModuloNonConformita8D,
                    MatriceWood, ContromatriceWood, MappaCodiceMasterWork, RettificaGrezzoIW,
                    ParametriLavorazioneWood, OperatoreWood, CompetenzaOperatoreWood,
                    AssegnazioneOperatoreCentroWood, SequenzaMonitorMacchina, SequenzaAvanzamentoKPI,
                    SessioneLavoroMacchina, FotoLavorazioneMacchina, LavorazioneTerzista,
                    DDTCaricoWood, RigaDDTCaricoWood, WipFaseWood)
from blueprints.magazzino.routes import (_esplodi_bom_wood, _flatten_componenti,
                    _registra_movimento_giacenza, _giacenza_residua_dopo_impegni,
                    _netta_e_esplodi_wood, _calcola_costo_standard, _crea_versione_costo_standard,
                    _grezzo_iw_per_codici,
                    _overhead_pct, _esplodi_componenti_op, _righe_bom_attive_wood, sostituzioni_attive, sostituzioni_per_op, aggiunte_per_op,
                    _residuo_giacenza_progressivo, _carica_mappa_distinta_base_wood, STATI_CHE_IMPEGNANO,
                    _contestuale_attivo_per_op, _saldo_materiale_op, impegni_op_per_codice, calcola_alert_fabbisogno_codici_padre,
                    _wip_fase_per_codice, _gia_disponibile_per_fase, _valore_wip_a_fase, _consuma_wip_multi_fase)
from blueprints.produzione_pp.varianze_calc import (varianza_quantita_materiale, varianza_prezzo_materiale,
                    varianza_efficienza_tempo, varianza_tariffa)
from blueprints.produzione_pp.piano_taglio import applica_piano_al_gruppo
from blueprints.produzione_pp.badge_totem import operatore_dichiarazione
from blueprints.produzione_pp.avanzamento import (calcola_avanzamento_commesse,
                    _capacita_giornaliera_ore, DEFAULT_ORE_GIORNO)
from masterlogistic_client import assegna_ubicazione_wip, rimuovi_ubicazione_wip, segnala_semilavorato_da_allocare, MasterLogisticError

pp_bp = Blueprint("produzione_pp", __name__)

def _date(value):
    if not value: return None
    return datetime.strptime(str(value), "%Y-%m-%d").date()

def _integer(value, name, minimum=0):
    try: value = int(value)
    except (TypeError, ValueError): raise ValueError(f"{name} non valido")
    if value < minimum: raise ValueError(f"{name} non può essere negativo")
    return value

CLIENTE_A_SCORTA = 'A SCORTA'


def _bool(v):
    if isinstance(v, str): return v.strip().lower() in ('1', 'true', 'on', 'si', 'sì', 'yes')
    return bool(v)


def _situazione_scorta_codice(codice, escludi_op_id=None):
    """
    Quadro del codice al momento di lanciare un OP A SCORTA: quanto c'e' gia'
    a magazzino, quanto ne chiedono gli altri OP aperti (impegnato come
    componente), quanto e' gia' in produzione su altri OP (per cliente e a
    scorta) e la copertura risultante. Serve per l'avviso "stai producendo
    per magazzino: ne hai gia' X". Non solleva mai eccezioni.
    """
    try:
        giacenza = float(getattr(GiacenzaWood.query.filter_by(codice=codice).first(), 'quantita', 0) or 0)
        impegnato = sum(r['fabbisogno'] for r in impegni_op_per_codice().get(codice, []))
        in_prod_cliente = in_prod_scorta = 0.0
        op_scorta_aperti = []
        for op in OrdineProduzione.query.filter(OrdineProduzione.codice_articolo == codice,
                                                OrdineProduzione.stato.in_(('Creato',) + tuple(STATI_CHE_IMPEGNANO))).all():
            if escludi_op_id and op.id == escludi_op_id: continue
            residuo = max((op.qta_pianificata or 0) - (op.qta_buona or 0), 0)
            if op.a_scorta:
                in_prod_scorta += residuo
                op_scorta_aperti.append({'op_code': op.codice, 'commessa': op.commessa, 'residuo': residuo, 'stato': op.stato})
            else:
                in_prod_cliente += residuo
        libero = giacenza - impegnato
        return {'codice': codice, 'giacenza': round(giacenza, 3), 'impegnato': round(impegnato, 3),
                'libero': round(libero, 3), 'in_produzione_cliente': round(in_prod_cliente, 3),
                'in_produzione_scorta': round(in_prod_scorta, 3), 'op_scorta_aperti': op_scorta_aperti,
                'copertura_futura': round(libero + in_prod_cliente + in_prod_scorta, 3)}
    except Exception:
        log.exception('situazione scorta %s', codice)
        return None


def _ordine(o):
    return {"id": o.id, "op_code": o.codice, "codice": o.codice,
      "codice_articolo": o.codice_articolo, "descrizione": o.descrizione,
      "cliente": o.cliente, "commessa": o.commessa,
      "cliente_commessa_esterna": o.cliente_commessa_esterna,
      "qta_pianificata": o.qta_pianificata, "qta_buona": o.qta_buona,
      "qta_scarto": o.qta_scarto, "tempo_consuntivo_minuti": o.tempo_consuntivo_minuti,
      "stato": o.stato, "asa": o.asa, "priorita": o.priorita,
      "a_scorta": bool(getattr(o, 'a_scorta', False)),
      "data_inizio": o.data_inizio.isoformat() if o.data_inizio else None,
      "data_prevista": o.data_prevista.isoformat() if o.data_prevista else None,
      "avanzamento_pct": round(100 * o.qta_buona / o.qta_pianificata, 1) if o.qta_pianificata else 0}

def _api_auth():
    token = current_app.config.get("PP_API_TOKEN", "")
    if not token: return jsonify(ok=False, error="API PP disabilitata: configurare PP_API_TOKEN"), 503
    bearer = request.headers.get("Authorization", "")
    got = bearer[7:].strip() if bearer.lower().startswith("bearer ") else request.headers.get("X-PP-Token", "")
    if got != token: return jsonify(ok=False, error="non autorizzato"), 401

def _is_carpenteria(asa): return (asa or "").strip().casefold() == ASA_MASTERWORK.casefold()


@pp_bp.route('/ordini-produzione/<codice>/cartellino')
def pagina_cartellino_op(codice):
    """
    Cartellino di lavoro stampabile per un OP — il ciclo di lavoro completo
    (sequenza di reparti/monitor) con spazio firma, pensato per accompagnare
    fisicamente il lotto in produzione. Nessuna dipendenza da base.html
    (pagina standalone, stessa logica del cartellino Schede Trattamento).
    """
    o = OrdineProduzione.query.filter_by(codice=codice).first()
    if not o:
        return jsonify(ok=False, error='Ordine di produzione non trovato'), 404
    fasi = (CicloLavoroWood.query.filter_by(codice=o.codice_articolo)
            .order_by(CicloLavoroWood.sequenza).all())
    return render_template('produzione_pp/cartellino_stampa.html', o=o, fasi=fasi)


def _audit(o, action, detail="", event_id=""):
    db.session.add(AuditPP(op_code=o.codice, event_id=event_id, azione=action, dettaglio=detail))


def _fase_masterwork_corrisponde(fase_configurata, fase_incoming):
    """
    Confronto DEDICATO per MappaCodiceMasterWork.fase_masterwork — apposta
    diverso da _fasi_corrispondono (quello risolve un problema diverso:
    far combaciare una fase LUNGA e discorsiva con il nome di un centro di
    costo). Qui la fase configurata è tipicamente un codice BREVE (es.
    'A', 'B', 'Fronte') scelto apposta per distinguere componenti diversi
    dello stesso codice_masterwork.

    BUG REALE TROVATO E CORRETTO (segnalato: dichiarata 'S-20 fase A', ma
    caricato il prodotto padre invece del componente giusto): usare
    _fasi_corrispondono qui (confronto per CONTENIMENTO, 'a in b') su un
    codice fase così corto è quasi sempre vero per puro caso — la lettera
    'A' è contenuta in QUALSIASI testo che contenga quella lettera, es.
    'Saldatura' la contiene due volte. Verificato riproducendo esattamente
    lo scenario: con fase configurata 'A' e fase arrivata 'Saldatura
    Frontale' (un testo realistico, diverso dalla fase B pure configurata),
    il vecchio confronto tornava comunque un match sulla fase A per puro
    accidente testuale.

    Corrispondenza SEMPRE esatta (dopo trim/minuscolo) per codici brevi —
    il contenimento resta permesso SOLO quando la stringa più corta è già
    abbastanza lunga (5+ caratteri) da escludere coincidenze casuali come
    quella appena descritta.
    """
    a = (fase_configurata or '').strip().lower()
    b = (fase_incoming or '').strip().lower()
    if not a or not b:
        return False
    if a == b:
        return True
    più_corta = min(a, b, key=len)
    return len(più_corta) >= 5 and (a in b or b in a)


def _traduci_componente_masterwork(componente_raw, fase):
    """
    Traduce un 'componente' arrivato da MasterWork nel codice IronProduction
    corrispondente, usando MappaCodiceMasterWork — condivisa tra
    /api/pp/events e /api/pp/events/correggi (mai due implementazioni
    separate che potrebbero disallinearsi, stesso principio già applicato
    più volte in questo programma).

    BUG REALE CORRETTO: lo stesso codice_masterwork (es. 'PINX110') può
    avere più fasi diverse in MasterWork — ciascuna corrisponde a un
    componente DIVERSO della distinta base qui (PINX110-A, PINX110-B,
    PINX110) — cercare solo per codice_masterwork, ignorando la fase,
    traduceva OGNI dichiarazione (qualunque fase fosse) sempre nello
    stesso componente: le tre fasi finivano per caricare tutte insieme
    lo stesso pezzo, invece di far avanzare ciascuna il proprio.

    Prova PRIMA una mappa specifica per QUESTA fase (_fase_masterwork_
    corrisponde — confronto dedicato, MAI _fasi_corrispondono: quello
    userebbe un contenimento troppo largo per codici fase brevi come 'A'/
    'B', causando falsi abbinamenti — vedi il suo commento); se non la
    trova, usa la mappa 'generica' (fase_masterwork NULL) per
    compatibilità con i codici a fase unica già mappati prima di questa
    correzione.
    """
    if not componente_raw:
        return componente_raw
    candidate = MappaCodiceMasterWork.query.filter_by(codice_masterwork=componente_raw).all()
    if not candidate:
        return componente_raw
    for m in candidate:
        if m.fase_masterwork and fase and _fase_masterwork_corrisponde(m.fase_masterwork, fase):
            return m.codice_ironproduction
    generica = next((m for m in candidate if not m.fase_masterwork), None)
    return generica.codice_ironproduction if generica else componente_raw


def _bersagli_masterwork(componente_raw, fase):
    """
    Come _traduci_componente_masterwork, ma ritorna TUTTI i bersagli
    mappati su questa combinazione (codice_masterwork, fase) — normalmente
    uno solo (comportamento di sempre, coefficiente 1.0).

    NUOVO (richiesto: 'S-20 fase B' deve avanzare CONTEMPORANEAMENTE sia
    S-20 stesso che M17-SFS, mentre 'S-20 fase A' avanza M17-SRF e M17-SRI
    insieme, ciascuno per la propria quota — MasterWork non distingue questi
    pezzi con codici diversi, la stessa fase fisica serve più codici): la
    validazione in blueprints/magazzino/routes.py (api_salva_mappa_codice_
    masterwork) ora permette PIÙ righe MappaCodiceMasterWork sulla stessa
    (codice_masterwork, fase_masterwork) SOLO quando i codici_ironproduction
    coinvolti sono già collegati come padre/figlio in DistintaBaseWood — mai
    tra codici scollegati, per restare un caso esplicito e controllato.

    Ogni bersaglio riceve la quantità dichiarata moltiplicata per il proprio
    coefficiente, in modo INDIPENDENTE dagli altri (mai diviso/sommato tra
    loro, comportamento diverso da 'Ripartizione Produzione' che invece
    spezza equamente un'unica quantità tra i figli): il coefficiente è 1.0
    per il bersaglio che fa da 'radice' del gruppo (non è figlio di nessun
    altro bersaglio dello stesso gruppo — es. S-20), altrimenti la quantità
    di distinta base (DistintaBaseWood.quantita) tra quella radice e il
    bersaglio — stessa logica già usata per i figli 'contestuali'.
    """
    if not componente_raw:
        return [(componente_raw, 1.0)]
    candidate = MappaCodiceMasterWork.query.filter_by(codice_masterwork=componente_raw).all()
    if not candidate:
        return [(componente_raw, 1.0)]
    specifiche = [m for m in candidate if m.fase_masterwork and fase and _fase_masterwork_corrisponde(m.fase_masterwork, fase)]
    gruppo = specifiche if specifiche else [m for m in candidate if not m.fase_masterwork]
    if not gruppo:
        return [(componente_raw, 1.0)]
    codici = [m.codice_ironproduction for m in gruppo]
    padri_per_codice = {cod: {r.codice_padre: r.quantita for r in DistintaBaseWood.query.filter_by(codice_figlio=cod).all()} for cod in codici}
    # BUG REALE TROVATO E CORRETTO (segnalato: 'S-20 fase A' doveva dare
    # 0,5 a M17-SRF e 0,5 a M17-SRI, ma entrambi ricevevano 1.0 — la
    # produzione veniva contata doppia): il calcolo cercava un legame
    # padre/figlio SOLO fra i membri del gruppo stesso ('altro' nel loop
    # sotto era sempre un altro bersaglio) — per due FRATELLI (M17-SRF e
    # M17-SRI, nessuno dei due è padre dell'altro: sono entrambi figli di
    # S-20, che non è nemmeno nel gruppo per la fase A) questo controllo
    # non trovava mai nulla, e il coefficiente restava 1.0 di default per
    # entrambi. Ora si cerca il VERO padre di ciascun bersaglio in
    # distinta base (un codice può comparire come figlio in più punti,
    # quindi avere più padri possibili — si preferisce quello condiviso
    # con un altro bersaglio dello stesso gruppo, il contesto di questa
    # famiglia produttiva, es. S-20); un bersaglio senza alcun padre è la
    # radice del gruppo e riceve la quota intera (1.0), come prima.
    #
    # BUG REALE TROVATO E CORRETTO 2 (segnalato: dichiarati 8 pezzi 'S-14
    # fase RETRO', risolti nei due bersagli giusti M16-SRF/M16-SRI — ma
    # entrambi accreditati per 8, non divisi 4+4): il coefficiente sopra
    # usa la QUANTITÀ DI DISTINTA BASE fra bersaglio e padre comune — giusto
    # per un consumo di componente (es. S-20→M17-SFS, 1 S-20 richiede 1
    # M17-SFS: entrambi devono ricevere la stessa quantità intera, non
    # dividersi), ma SBAGLIATO per una vera ripartizione (es. S-14→{M16-SRF,
    # M16-SRI}, 'i 2 retro': la produzione dichiarata va divisa in parti
    # uguali fra loro, non replicata). Il flag Ripartizione Produzione (già
    # usato altrove per segnare l'appartenenza di un figlio al gruppo di
    # spartizione del padre) è esattamente il segnale per distinguere i due
    # casi: se il bersaglio ha il flag attivo SU SÉ STESSO, il suo
    # coefficiente è 1 diviso il numero di bersagli-fratelli (stesso padre)
    # anche loro flaggati — mai la quantità di distinta base in quel caso.
    flag_per_codice = {}
    for cod in codici:
        p = ParametriLavorazioneWood.query.get(cod)
        flag_per_codice[cod] = bool(p and p.ripartizione_produzione)
    risultato = []
    for cod in codici:
        padri_cod = padri_per_codice[cod]
        if flag_per_codice[cod] and padri_cod:
            n_fratelli_flaggati = sum(
                1 for altro in codici
                if flag_per_codice[altro] and (set(padri_per_codice[altro]) & set(padri_cod))
            )
            coeff = 1.0 / max(n_fratelli_flaggati, 1)
        elif not padri_cod:
            coeff = 1.0  # radice del gruppo: nessun genitore, quota intera
        else:
            padri_altri = {p for altro in codici if altro != cod for p in padri_per_codice[altro]}
            padre_scelto = next((p for p in padri_cod if p in padri_altri), next(iter(padri_cod)))
            coeff = padri_cod[padre_scelto] or 1.0
        risultato.append((cod, coeff))
    return risultato


@pp_bp.get('/ordini-produzione')
def pagina(): return render_template('produzione_pp/index.html', active='produzione_pp', stati=STATI_ORDINE_PP)

@pp_bp.get('/ordini-produzione/avanzamento')
def avanzamento(): return render_template('produzione_pp/avanzamento.html', active='produzione_pp')

@pp_bp.get('/api/ordini-produzione')
def lista_ui():
    return jsonify([_ordine(x) for x in OrdineProduzione.query.order_by(OrdineProduzione.creato_il.desc()).all()])

@pp_bp.post('/api/ordini-produzione')
def crea():
    d = request.get_json(silent=True) or {}
    article = str(d.get('codice_articolo', '')).strip()
    if not article: return jsonify(ok=False, error='Codice articolo obbligatorio'), 400
    try:
        qty = _integer(d.get('qta_pianificata', 0), 'Quantità pianificata')
        priority = _integer(d.get('priorita', 5), 'Priorità', 1)
        if priority > 9: raise ValueError('Priorità deve essere fra 1 e 9')
        client = str(d.get('cliente','')).strip()
        a_scorta = _bool(d.get('a_scorta'))
        if a_scorta and not client: client = CLIENTE_A_SCORTA
        job = prossimo_numero_commessa()  # generato in automatico, ignora eventuale valore inviato dal client
        legacy = str(d.get('cliente_commessa_esterna','')).strip() or ' / '.join(x for x in (client, job) if x)
        o = OrdineProduzione(codice=prossimo_codice_ordine_pp(), codice_articolo=article,
            descrizione=str(d.get('descrizione','')).strip(), cliente=client, commessa=job,
            cliente_commessa_esterna=legacy, qta_pianificata=qty, asa=str(d.get('asa','')).strip(),
            priorita=priority, data_inizio=_date(d.get('data_inizio')), data_prevista=_date(d.get('data_prevista')),
            a_scorta=a_scorta)
        db.session.add(o)
        _audit(o, 'CREATO', 'Creato da pagina Ordini Produzione' + (' — OP A SCORTA (produzione per magazzino, nessun ordine cliente)' if a_scorta else ''))
        db.session.commit()

        # Controllo scorta: giacenza/impegnato/disponibile/mancante per questo OP
        # appena creato, rispetto agli OP già aperti (l'OP appena creato è in
        # stato "Creato", quindi NON impegna ancora nulla — è solo un'anteprima).
        controllo_scorta = _calcola_controllo_scorta(article, qty)

        return jsonify(ok=True, ordine=_ordine(o), controllo_scorta=controllo_scorta,
                       situazione_scorta=_situazione_scorta_codice(article, escludi_op_id=o.id) if a_scorta else None), 201
    except (ValueError, IntegrityError) as exc:
        db.session.rollback(); return jsonify(ok=False, error=str(exc)), 400


@pp_bp.route('/admin/crea-dati-test-gantt', methods=['GET', 'POST'])
def admin_crea_dati_test_gantt():
    """
    ENDPOINT TEMPORANEO — da usare UNA volta, poi da eliminare dal codice.
    Crea 4 Ordini di Produzione FINTI, marcati chiaramente con commessa
    'TEST-DEMO' e codici articolo 'TEST-DEMO-1'...'TEST-DEMO-4' — pensati
    per riempire OGNI centro di costo reale del programma con del carico,
    prima di costruire il Gantt per-centro (serve un esempio visibile su
    ogni macchina per progettarlo). Distribuisce i centri di costo REALI
    (letti in questo momento dal database, non inventati) sulle 4 commesse
    a rotazione, così ognuna ne copre una parte e insieme le 4 coprono
    tutti i centri esistenti.

    Idempotente: rilanciandolo ripulisce prima i propri dati precedenti,
    non li duplica. Non richiede login (nessun endpoint di
    amministrazione lo richiede in questo programma) — proprio per
    questo va tolto dal codice non appena non serve più, non lasciato
    raggiungibile a tempo indeterminato.
    """
    if request.method == 'GET':
        return ('<h3>Crea 4 Ordini di Produzione di TEST (commessa TEST-DEMO)</h3>'
                '<p>Riempie ogni centro di costo reale con del carico finto, per progettare il Gantt.</p>'
                '<form method="POST"><button type="submit" style="padding:10px 20px;font-size:15px">'
                'Crea i 4 OP di test</button></form>')

    centri = CentroCostoWood.query.order_by(CentroCostoWood.id).all()
    if not centri:
        return jsonify(ok=False, error='Nessun centro di costo configurato — niente su cui distribuire il carico.'), 400

    # Pulizia di un run precedente PRIMA di ricreare — senza questo, ogni
    # rilancio aggiungeva altri 4 OP invece di sostituire i 4 di prima.
    OrdineProduzione.query.filter_by(commessa='TEST-DEMO').delete()
    db.session.flush()

    materiale_finto = 'TEST-DEMO-MATERIALE'
    if not GiacenzaWood.query.get(materiale_finto):
        db.session.add(GiacenzaWood(codice=materiale_finto, quantita=1000000))
    if not ArticoloApprovvigionamento.query.filter_by(codice=materiale_finto).first():
        db.session.add(ArticoloApprovvigionamento(codice=materiale_finto, tipo_approvvigionamento='MATERIA_PRIMA_FORNITORE', unita_misura='PZ'))
    db.session.flush()

    n_gruppi = 4
    creati = []
    for i in range(n_gruppi):
        codice_finto = f'TEST-DEMO-{i + 1}'
        centri_di_questo = centri[i::n_gruppi]  # rotazione: insieme le 4 commesse coprono TUTTI i centri
        if not centri_di_questo:
            continue
        # Pulizia dei dati di un run precedente per lo STESSO codice finto,
        # prima di ricrearli — idempotente, mai duplicati.
        CicloLavoroWood.query.filter_by(codice=codice_finto).delete()
        DistintaBaseWood.query.filter_by(codice_padre=codice_finto).delete()
        db.session.flush()
        for seq, centro in enumerate(centri_di_questo, start=1):
            # 20 pezzi/ora — con 5000 pianificati fa ~250 ore, circa 31
            # giorni lavorativi a 8h/giorno con 1 sola risorsa: un esempio
            # di carico multi-giorno realistico, non 0 (senza tempo
            # standard configurato la simulazione darebbe 0 ore/0 giorni,
            # inutile per vedere un esempio di Gantt).
            db.session.add(CicloLavoroWood(codice=codice_finto, sequenza=seq, centro_costo_id=centro.id,
                                            produttivita_oraria=20))
        db.session.add(DistintaBaseWood(codice_padre=codice_finto, codice_figlio=materiale_finto, quantita=1))
        if not DescrizioneCodiceWood.query.get(codice_finto):
            db.session.add(DescrizioneCodiceWood(codice=codice_finto,
                            descrizione=f'PRODOTTO DI TEST — {len(centri_di_questo)} centri di costo'))
        job = prossimo_numero_commessa()
        o = OrdineProduzione(codice=prossimo_codice_ordine_pp(), codice_articolo=codice_finto,
            descrizione=f'ORDINE DI TEST — carico macchine ({len(centri_di_questo)} centri: '
                        f'{", ".join(c.nome for c in centri_di_questo)})',
            commessa='TEST-DEMO', qta_pianificata=5000, qta_buona=0,
            asa='Carpenteria Propria', priorita=5, stato='In esecuzione', creato_il=datetime.utcnow())
        db.session.add(o)
        creati.append({'op': o.codice, 'codice_articolo': codice_finto,
                        'n_centri': len(centri_di_questo), 'centri': [c.nome for c in centri_di_questo]})
    db.session.commit()
    return jsonify(ok=True, creati=creati,
                    messaggio=f'{len(creati)} OP di test creati (commessa TEST-DEMO, 5000 pezzi ciascuno). '
                              f'Rimuovili con /admin/elimina-dati-test-gantt quando hai finito.')


@pp_bp.route('/admin/elimina-dati-test-gantt', methods=['GET', 'POST'])
def admin_elimina_dati_test_gantt():
    """Rimuove TUTTO quello creato da admin_crea_dati_test_gantt (OP, cicli,
    distinta, materiale finto) — identificato dalla commessa 'TEST-DEMO' e
    dal prefisso 'TEST-DEMO-'. Da togliere insieme all'altro endpoint una
    volta finita la sperimentazione sul Gantt."""
    if request.method == 'GET':
        return ('<h3>Elimina TUTTI i dati di test TEST-DEMO</h3>'
                '<form method="POST"><button type="submit" style="padding:10px 20px;font-size:15px;'
                'background:#c0392b;color:#fff;border:none;border-radius:6px">Elimina</button></form>')
    n_op = OrdineProduzione.query.filter_by(commessa='TEST-DEMO').delete()
    codici_finti = [f'TEST-DEMO-{i + 1}' for i in range(4)]
    CicloLavoroWood.query.filter(CicloLavoroWood.codice.in_(codici_finti)).delete(synchronize_session=False)
    DistintaBaseWood.query.filter(DistintaBaseWood.codice_padre.in_(codici_finti)).delete(synchronize_session=False)
    DescrizioneCodiceWood.query.filter(DescrizioneCodiceWood.codice.in_(codici_finti)).delete(synchronize_session=False)
    GiacenzaWood.query.filter_by(codice='TEST-DEMO-MATERIALE').delete()
    ArticoloApprovvigionamento.query.filter_by(codice='TEST-DEMO-MATERIALE').delete()
    db.session.commit()
    return jsonify(ok=True, op_eliminati=n_op, messaggio='Dati di test TEST-DEMO rimossi completamente.')


    db.session.commit()
    return jsonify(ok=True, op_eliminati=n_op, messaggio='Dati di test TEST-DEMO rimossi completamente.')


# ══════════════════════════════════════════════════════════════════════════════
#  MANUTENZIONI DI SISTEMA — vedere ogni Ordine di Produzione con le sue
#  dichiarazioni/movimenti, ed eliminare in sicurezza le commesse FITTIZIE
#  create per testare il sistema (mescolate a OP veri nello stesso database).
#  Eliminare un OP non basta cancellarlo: bisogna anche INVERTIRE l'effetto
#  che le sue dichiarazioni hanno avuto sulla giacenza, non solo cancellare
#  lo storico — altrimenti il magazzino resta sballato anche dopo.
# ══════════════════════════════════════════════════════════════════════════════

# Tabelle che referenziano un OP tramite op_code — cancellate INSIEME
# all'OP. Il Kanban Prodotti (Grezzi IW, In Produzione, In Verniciatura)
# NON compare qui apposta: si ricalcola da solo dai dati correnti ogni
# volta che la board si apre, non serve/non va toccato a mano.
_TABELLE_COLLEGATE_A_OP = [
    (EventoConsuntivoPP, 'op_code'),
    (VarianzaProduzioneWood, 'op_code'),
    (MovimentoContabileWood, 'op_code'),
    (AvvisoScostamentoWood, 'op_code'),
    (NumeroListaLavoroWood, 'op_code'),
    (AuditPP, 'op_code'),
    (ModuloNonConformita8D, 'op_code'),
]

# BUG REALE TROVATO E CORRETTO: queste 5 tabelle referenziano l'OP con
# una VERA foreign key sull'id numerico (ordine_produzione_id), non con
# la stringa op_code come le tabelle sopra — la ricerca che aveva
# individuato le tabelle 'collegate a un OP' cercava solo colonne
# op_code, saltando queste 5 del tutto. La cancellazione falliva con un
# errore di vincolo di integrità (ForeignKeyViolation) non appena l'OP
# aveva anche solo una riga in una di queste — es. una posizione
# manuale impostata sui KPI (SequenzaAvanzamentoKPI).
_TABELLE_COLLEGATE_A_OP_PER_ID = [
    (SequenzaMonitorMacchina, 'ordine_produzione_id'),
    (SequenzaAvanzamentoKPI, 'ordine_produzione_id'),
    (SessioneLavoroMacchina, 'ordine_produzione_id'),
    (FotoLavorazioneMacchina, 'ordine_produzione_id'),
    (ManodoperaRealeWood, 'ordine_produzione_id'),
]


def _calcola_impatto_eliminazione_op(o):
    """
    Calcola COSA verrebbe cancellato e COME cambierebbe la giacenza se si
    eliminasse questo OP — usata sia per l'anteprima (sola lettura) sia
    per l'eliminazione vera (stessa funzione, non due calcoli separati
    che potrebbero disallinearsi — stesso principio già applicato più
    volte in questo programma). Riceve l'OGGETTO OrdineProduzione intero
    (non solo il codice): serve sia o.codice (tabelle collegate per
    op_code) sia o.id (tabelle collegate per vera foreign key).

    Ritorna {'righe_per_tabella': {nome_tabella: n_righe}, 'movimenti_giacenza':
    [{'codice', 'giacenza_attuale', 'delta_totale_da_invertire',
    'giacenza_dopo'}, ...]} — il delta è la SOMMA di tutti i movimenti di
    giacenza con riferimento=op_code: invertirlo significa sottrarlo dalla
    giacenza attuale (un carico di +50 diventa -50 alla cancellazione, uno
    scarico di -30 diventa +30).
    """
    righe_per_tabella = {}
    for modello, campo in _TABELLE_COLLEGATE_A_OP:
        righe_per_tabella[modello.__tablename__] = modello.query.filter(
            getattr(modello, campo) == o.codice).count()
    for modello, campo in _TABELLE_COLLEGATE_A_OP_PER_ID:
        righe_per_tabella[modello.__tablename__] = modello.query.filter(
            getattr(modello, campo) == o.id).count()

    movimenti = (MovimentoGiacenzaWood.query.filter_by(riferimento=o.codice).all())
    delta_per_codice = {}
    for m in movimenti:
        delta_per_codice[m.codice] = delta_per_codice.get(m.codice, 0) + m.quantita
    righe_per_tabella[MovimentoGiacenzaWood.__tablename__] = len(movimenti)

    giacenze_correnti = {g.codice: g.quantita for g in
                         GiacenzaWood.query.filter(GiacenzaWood.codice.in_(delta_per_codice.keys())).all()} \
                         if delta_per_codice else {}
    movimenti_giacenza = []
    for codice, delta_totale in sorted(delta_per_codice.items()):
        giacenza_attuale = giacenze_correnti.get(codice, 0) or 0
        movimenti_giacenza.append({
            'codice': codice,
            'giacenza_attuale': giacenza_attuale,
            'delta_totale_da_invertire': delta_totale,
            'giacenza_dopo': giacenza_attuale - delta_totale,
        })

    return {'righe_per_tabella': righe_per_tabella, 'movimenti_giacenza': movimenti_giacenza}


def _raccogli_diagnostica_op(op_code):
    """
    Raccoglie tutti i dati della Diagnostica Eventi OP per un codice OP —
    condivisa tra la pagina (rendering HTML) e l'esportazione testuale
    (per non ricalcolare la stessa cosa due volte in due posti diversi
    che potrebbero disallinearsi). Nessuna scrittura, sola lettura.
    """
    o = None
    eventi_annotati = []
    somma_per_componente = {}
    somma_dovrebbe_avanzare = 0
    audit_log = []
    if op_code:
        o = OrdineProduzione.query.filter_by(codice=op_code).first()
        if o:
            eventi = (EventoConsuntivoPP.query.filter_by(op_code=op_code)
                      .order_by(EventoConsuntivoPP.timestamp_evento).all())
            for e in eventi:
                componente_finale = e.componente is None
                codice_lavorato = o.codice_articolo if componente_finale else e.componente
                avrebbe_avanzato = componente_finale and _e_ultima_fase_del_ciclo(codice_lavorato, e.fase)
                if e.approvato_direzione:
                    chiave = e.componente or o.codice_articolo
                    somma_per_componente[chiave] = somma_per_componente.get(chiave, 0) + (e.pezzi_buoni or 0)
                    if avrebbe_avanzato:
                        somma_dovrebbe_avanzare += (e.pezzi_buoni or 0)
                eventi_annotati.append({
                    'id': e.id, 'componente': e.componente or '(prodotto finito)', 'fase': e.fase,
                    'pezzi_buoni': e.pezzi_buoni, 'pezzi_scarto': e.pezzi_scarto,
                    'approvato': e.approvato_direzione, 'operatore': e.operatore or '',
                    'timestamp': e.timestamp_evento.strftime('%d/%m/%Y %H:%M') if e.timestamp_evento else '',
                    'avrebbe_avanzato': avrebbe_avanzato,
                })
            audit_rows = (AuditPP.query.filter_by(op_code=op_code)
                          .order_by(AuditPP.creato_il).all())
            audit_log = [{
                'quando': a.creato_il.strftime('%d/%m/%Y %H:%M') if a.creato_il else '',
                'azione': a.azione, 'dettaglio': a.dettaglio, 'event_id': a.event_id,
            } for a in audit_rows]
    return o, eventi_annotati, somma_per_componente, somma_dovrebbe_avanzare, audit_log


@pp_bp.route('/diagnostica-eventi-op')
def pagina_diagnostica_eventi_op():
    """
    Strumento diagnostico di SOLA LETTURA — mostra, per un Ordine di
    Produzione, ogni singolo evento consuntivo registrato (componente,
    fase, pezzi, se approvato, quando) affiancato a cosa succederebbe
    RIVALUTANDOLO ORA con il Ciclo di Lavoro attuale (avrebbe fatto
    avanzare qta_buona o no) — per capire event per event dove nasce
    un'eventuale differenza tra qta_buona dell'OP (letto dal Kanban) e
    quanto mostrato come 'Fatti' in Dichiarazione Produzione/Ordine di
    Lavoro per un singolo centro, invece di indovinare la causa.
    Nessuna scrittura: solo lettura e calcolo, zero modifiche ai dati.
    """
    op_code = (request.args.get('op') or '').strip()
    o, eventi_annotati, somma_per_componente, somma_dovrebbe_avanzare, audit_log = _raccogli_diagnostica_op(op_code)
    return render_template('produzione_pp/diagnostica_eventi_op.html', active='diagnostica_eventi_op',
                            op_code=op_code, o=o, eventi=eventi_annotati,
                            somma_per_componente=somma_per_componente, somma_dovrebbe_avanzare=somma_dovrebbe_avanzare,
                            audit_log=audit_log)


@pp_bp.route('/diagnostica-mappa-masterwork')
def pagina_diagnostica_mappa_masterwork():
    """
    Strumento diagnostico DI SOLA LETTURA per capire, dato un codice
    MasterWork (es. 'S-20'), esattamente quali mappature esistono verso
    IronProduction — una riga per ogni combinazione (codice_ironproduction,
    fase_masterwork) — e cosa risponderebbe _traduci_componente_masterwork
    per un paio di fasi di esempio, per vedere subito se una dichiarazione
    con quella fase atterra sul componente giusto o no, invece di doverlo
    dedurre da un test in produzione.
    """
    codice_mw = (request.args.get('codice') or '').strip()
    fase_test = (request.args.get('fase_test') or '').strip()
    mappature = []
    risultato_test = None
    if codice_mw:
        righe = MappaCodiceMasterWork.query.filter_by(codice_masterwork=codice_mw).order_by(MappaCodiceMasterWork.id).all()
        mappature = []
        for m in righe:
            # Segnala se questa mappatura punta DIRETTAMENTE a un figlio di un
            # padre con Ripartizione Produzione attiva — bypasserebbe la
            # ripartizione, lasciando gli altri figli a zero (la causa esatta
            # segnalata: 'flaggando la ripartizione i campi restano vuoti').
            avviso_bypass = None
            riga_padre = DistintaBaseWood.query.filter_by(codice_figlio=m.codice_ironproduction).first()
            if riga_padre:
                padre = ParametriLavorazioneWood.query.get(riga_padre.codice_padre)
                if padre and padre.ripartizione_produzione:
                    avviso_bypass = (f'⚠️ Bypassa la Ripartizione Produzione di "{riga_padre.codice_padre}" — '
                                      f'mappa il padre "{riga_padre.codice_padre}", non questo figlio.')
            mappature.append({'id': m.id, 'codice_ironproduction': m.codice_ironproduction,
                               'fase_masterwork': m.fase_masterwork or '(generica — nessuna fase)',
                               'avviso_bypass': avviso_bypass})
        if fase_test:
            risultato_test = _traduci_componente_masterwork(codice_mw, fase_test)
    return render_template('produzione_pp/diagnostica_mappa_masterwork.html', active='diagnostica_mappa_masterwork',
                            codice_mw=codice_mw, fase_test=fase_test, mappature=mappature, risultato_test=risultato_test)


@pp_bp.get('/api/diagnostica-eventi-op/esporta')
def api_diagnostica_esporta():
    """
    Stessa Diagnostica Eventi OP, in un file di testo semplice scaricabile
    — più comodo da leggere/incollare di uno screenshot lungo, e senza
    perdere righe per il taglio dello schermo. Stessa funzione di raccolta
    dati della pagina, nessun calcolo diverso: quello che vedi qui è
    identico a quello che vedresti aprendo la pagina.
    """
    op_code = (request.args.get('op') or '').strip()
    o, eventi_annotati, somma_per_componente, somma_dovrebbe_avanzare, audit_log = _raccogli_diagnostica_op(op_code)
    righe = [f"DIAGNOSTICA EVENTI OP — {op_code}", '=' * 60, '']
    if not o:
        righe.append(f'Nessun Ordine di Produzione trovato con codice "{op_code}".')
    else:
        righe += [
            f"Codice articolo: {o.codice_articolo}",
            f"qta_buona ATTUALE (Kanban): {o.qta_buona}",
            f"Somma eventi che AVREBBERO dovuto avanzare (rivalutati ora): {somma_dovrebbe_avanzare}",
            f"Differenza: {somma_dovrebbe_avanzare - o.qta_buona}",
            '',
            "Somma 'Fatti' per componente (solo eventi approvati):",
        ]
        for comp, tot in somma_per_componente.items():
            righe.append(f"  {comp}: {tot}")
        righe += ['', '-' * 60, 'EVENTI CONSUNTIVI (in ordine cronologico)', '-' * 60]
        for e in eventi_annotati:
            righe.append(
                f"{e['timestamp']} | {e['componente']:20} | {e['fase']:40} | "
                f"buoni={e['pezzi_buoni']:>5} scarto={e['pezzi_scarto']:>3} | "
                f"operatore={e['operatore'] or '—':15} | approvato={'sì' if e['approvato'] else 'STAND-BY'} | "
                f"avrebbe_avanzato_ora={'sì' if e['avrebbe_avanzato'] else 'no'}"
            )
        righe += ['', '-' * 60, 'TRACCIA AUDIT', '-' * 60]
        for a in audit_log:
            righe.append(f"{a['quando']} | {a['azione']:30} | {a['dettaglio']}")
    testo = '\n'.join(righe)
    nome_file = f"diagnostica_{op_code or 'op'}.txt".replace('/', '_')
    return Response(testo, mimetype='text/plain',
                     headers={'Content-Disposition': f'attachment; filename="{nome_file}"'})


@pp_bp.post('/api/diagnostica-eventi-op/correggi-qta-buona')
def api_diagnostica_correggi_qta_buona():
    """
    Correzione MANUALE di qta_buona — SOLO per allineare un OP dopo aver
    verificato con la Diagnostica Eventi OP che il numero salvato non
    corrisponde a quello che gli eventi approvati avrebbero davvero
    fatto avanzare (es. eventi corretti che restarono fantasma in
    stand-by per un bug oggi risolto — vedi api_evento_correggi).

    Tocca SOLO qta_buona — MAI magazzino, varianza o altro: quegli
    effetti, per ogni singolo evento storico coinvolto, potrebbero già
    essere stati applicati correttamente o no a seconda del caso
    specifico (dipende da COME quell'evento arrivò a esistere), e non
    c'è modo sicuro di ricostruirlo in automatico per l'intera storia di
    un OP — serve occhio umano caso per caso su quello, questa
    correzione risolve solo il numero che il Kanban legge.

    Richiede il PIN Direzione e un motivo scritto — mai un'azione
    silenziosa: lascia una voce di audit con il valore vecchio, il
    nuovo, e il motivo dato, così resta rintracciabile per sempre chi
    ha corretto cosa e perché.
    """
    d = request.get_json(force=True)
    if not _verifica_pin_direzione(d):
        return jsonify(ok=False, error='PIN Direzione non valido'), 403
    op_code = (d.get('op_code') or '').strip()
    motivo = (d.get('motivo') or '').strip()
    if not motivo:
        return jsonify(ok=False, error='Il motivo è obbligatorio — questa è una correzione manuale, deve restare tracciato il perché'), 400
    try:
        nuovo_valore = int(d.get('nuovo_valore'))
    except (TypeError, ValueError):
        return jsonify(ok=False, error='Nuovo valore non valido'), 400
    if nuovo_valore < 0:
        return jsonify(ok=False, error='Il valore non può essere negativo'), 400

    o = OrdineProduzione.query.filter_by(codice=op_code).with_for_update().first()
    if not o:
        return jsonify(ok=False, error='Ordine di produzione non trovato'), 404

    valore_precedente = o.qta_buona
    o.qta_buona = nuovo_valore
    db.session.add(AuditPP(op_code=op_code, azione='CORREZIONE_MANUALE_QTA_BUONA',
                            dettaglio=f'qta_buona corretta da {valore_precedente} a {nuovo_valore} — motivo: {motivo}'))
    db.session.commit()
    log(f"Correzione manuale qta_buona: OP {op_code} da {valore_precedente} a {nuovo_valore} — {motivo}")
    return jsonify(ok=True, valore_precedente=valore_precedente, nuovo_valore=nuovo_valore)


@pp_bp.route('/manutenzione-sistema')
def pagina_manutenzione_sistema():
    return render_template('produzione_pp/manutenzione_sistema.html', active='manutenzione_sistema')


@pp_bp.route('/api/analytics/cruscotto')
def api_analytics_cruscotto():
    """
    Indicatori operativi aggregati di IronProduction, pensati per essere
    letti da un sistema esterno (MasterAnalytics) che li combina con
    quelli di MasterWork e MasterLogistic-WMS in un cruscotto generale
    trasversale ai 3 programmi. Stesso principio dell'integrazione già
    esistente lato MasterWork (/api/analytics/*): un endpoint di sola
    lettura, nessuna scrittura, pensato per essere interrogato
    periodicamente (non per ogni apertura pagina di IronProduction
    stesso — questo endpoint non alimenta nessuna vista interna).

    Nessuna autenticazione qui di proposito (stesso schema già usato
    dagli endpoint /api/analytics/* di MasterWork) — se in futuro serve
    restringerlo, aggiungere lo stesso controllo token già in uso per le
    chiamate IN INGRESSO da MasterWork (_verifica_token_ironproduction),
    qui invertito.
    """
    oggi = date.today()

    # ── Ordini di Produzione ────────────────────────────────────────────
    op_aperti = OrdineProduzione.query.filter(OrdineProduzione.stato != 'Chiuso CO').all()
    per_stato = {}
    op_in_ritardo = 0
    for o in op_aperti:
        per_stato[o.stato] = per_stato.get(o.stato, 0) + 1
        if o.data_prevista and o.data_prevista < oggi and o.stato != 'Tecnicamente completato':
            op_in_ritardo += 1

    # Lead time medio (giorni) degli OP completati negli ultimi 90 giorni
    # con sia data_rilascio sia data_completamento valorizzate — solo su
    # quelli con un percorso pulito, per non sporcare la media con OP
    # rilasciati prima che questi due campi esistessero.
    limite_90gg = datetime.utcnow() - timedelta(days=90)
    op_completati_recenti = (OrdineProduzione.query
                              .filter(OrdineProduzione.data_completamento.isnot(None),
                                      OrdineProduzione.data_rilascio.isnot(None),
                                      OrdineProduzione.data_completamento >= limite_90gg).all())
    lead_time_medio_giorni = None
    if op_completati_recenti:
        durate = [(o.data_completamento - o.data_rilascio).total_seconds() / 86400 for o in op_completati_recenti]
        lead_time_medio_giorni = round(sum(durate) / len(durate), 1)

    # ── Alert Scorte Codici Padre ────────────────────────────────────────
    try:
        n_alert_scorte_padre = len(calcola_alert_fabbisogno_codici_padre())
    except Exception:
        n_alert_scorte_padre = None

    # ── Ordini Fornitore ─────────────────────────────────────────────────
    oa_aperti = OrdineAcquistoWood.query.filter(OrdineAcquistoWood.stato_label != 'ORDINE_RICEVUTO').all()
    oa_in_ritardo = sum(1 for o in oa_aperti if o.data_consegna and o.data_consegna < oggi)

    # ── DDT Terzisti (zincatura/verniciatura) ───────────────────────────
    # stato reale e' 'RIENTRATA' (non 'RIENTRATO'): prima contava anche le lavorazioni gia' chiuse
    lav_aperte = LavorazioneTerzista.query.filter(LavorazioneTerzista.stato.in_(('ATTESA_RIENTRO', 'IN_RITARDO', 'PARZIALE'))).all()
    ddt_terzisti_in_ritardo = 0
    for lav in lav_aperte:
        if not lav.data_rientro_prev:
            continue
        try:
            data_prevista = datetime.strptime(lav.data_rientro_prev.strip(), '%d/%m/%Y').date()
        except ValueError:
            continue
        if data_prevista < oggi:
            ddt_terzisti_in_ritardo += 1

    # ── Saturazione Centri di Costo (i più carichi, dal Gantt) ──────────
    centri_saturi = []
    try:
        risultati, segmenti_per_centro = calcola_avanzamento_commesse()
        for centro_id, segmenti in (segmenti_per_centro or {}).items():
            if not segmenti:
                continue
            centro = CentroCostoWood.query.get(centro_id)
            if not centro:
                continue
            giorni_di_carico = len({s.get('data') for s in segmenti if s.get('data')})
            centri_saturi.append({'nome': centro.nome, 'giorni_di_carico': giorni_di_carico})
        centri_saturi.sort(key=lambda c: -c['giorni_di_carico'])
        centri_saturi = centri_saturi[:5]
    except Exception:
        centri_saturi = []

    return jsonify({
        'aggiornato_il': datetime.utcnow().isoformat(),
        'ordini_produzione': {
            'totale_aperti': len(op_aperti),
            'in_ritardo': op_in_ritardo,
            'per_stato': per_stato,
            'lead_time_medio_giorni': lead_time_medio_giorni,
        },
        'alert_scorte_codici_padre': {
            'n_codici_in_allarme': n_alert_scorte_padre,
        },
        'ordini_fornitore': {
            'totale_aperti': len(oa_aperti),
            'in_ritardo': oa_in_ritardo,
        },
        'ddt_terzisti': {
            'totale_aperti': len(lav_aperte),
            'in_ritardo': ddt_terzisti_in_ritardo,
        },
        'centri_costo_piu_carichi': centri_saturi,
    })


@pp_bp.route('/api/manutenzione-sistema/ordini')
def api_manutenzione_sistema_ordini():
    """
    Ogni Ordine di Produzione APERTO oggi (non 'Chiuso CO'), con un
    riepilogo che aiuta a distinguere le commesse vere da quelle fittizie
    create per testare il sistema — quante dichiarazioni ha, se ha
    movimenti di giacenza, quando è stato creato.
    """
    ordini = (OrdineProduzione.query.filter(OrdineProduzione.stato != 'Chiuso CO')
              .order_by(OrdineProduzione.creato_il.desc()).all())
    op_codes = [o.codice for o in ordini]
    n_eventi_per_op = {}
    if op_codes:
        for op_code, tot in (db.session.query(EventoConsuntivoPP.op_code, db.func.count(EventoConsuntivoPP.id))
                             .filter(EventoConsuntivoPP.op_code.in_(op_codes))
                             .group_by(EventoConsuntivoPP.op_code).all()):
            n_eventi_per_op[op_code] = tot
    n_movimenti_per_op = {}
    if op_codes:
        for rif, tot in (db.session.query(MovimentoGiacenzaWood.riferimento, db.func.count(MovimentoGiacenzaWood.id))
                         .filter(MovimentoGiacenzaWood.riferimento.in_(op_codes))
                         .group_by(MovimentoGiacenzaWood.riferimento).all()):
            n_movimenti_per_op[rif] = tot

    parole_sospette = ('TEST', 'DEMO', 'PROVA', 'FINTO', 'FITTIZIO', 'FAKE')
    def _sospetto(o):
        campi = f"{o.codice} {o.codice_articolo} {o.cliente or ''} {o.commessa or ''} {o.descrizione or ''}".upper()
        return any(p in campi for p in parole_sospette)

    risultato = [{
        'codice': o.codice, 'codice_articolo': o.codice_articolo, 'descrizione': o.descrizione or '',
        'cliente': o.cliente or '', 'commessa': o.commessa or '', 'stato': o.stato,
        'qta_pianificata': o.qta_pianificata, 'qta_buona': o.qta_buona,
        'creato_il': o.creato_il.strftime('%d/%m/%Y %H:%M') if o.creato_il else '',
        'n_dichiarazioni': n_eventi_per_op.get(o.codice, 0),
        'n_movimenti_giacenza': n_movimenti_per_op.get(o.codice, 0),
        # Cerca TEST/DEMO/PROVA/ecc. in codice, cliente, commessa, descrizione —
        # solo un SUGGERIMENTO visivo per aiutare Angelo a riconoscerle a
        # colpo d'occhio, non una cancellazione automatica: la decisione
        # finale (e l'anteprima prima di eliminare) restano sempre sue.
        'sospetto_test': _sospetto(o),
    } for o in ordini]
    # Le sospette per prime — altrimenti si perdono in mezzo a decine di OP veri.
    risultato.sort(key=lambda r: not r['sospetto_test'])
    return jsonify(risultato)


@pp_bp.route('/api/manutenzione-sistema/ordini/<path:op_code>/anteprima')
def api_manutenzione_sistema_anteprima(op_code):
    """Sola lettura — mostra esattamente cosa verrebbe cancellato e come
    cambierebbe la giacenza, PRIMA di eliminare per davvero."""
    o = OrdineProduzione.query.filter_by(codice=op_code).first_or_404()
    return jsonify(_calcola_impatto_eliminazione_op(o))


@pp_bp.route('/api/manutenzione-sistema/ordini/<path:op_code>/elimina', methods=['POST'])
def api_manutenzione_sistema_elimina(op_code):
    """
    Elimina l'OP e TUTTO quello collegato, invertendo prima l'effetto sulla
    giacenza (non solo cancellando lo storico dei movimenti — la giacenza
    ATTUALE deve tornare a essere quella che sarebbe stata se questo OP
    non fosse mai esistito). Tutto in un'unica transazione: se qualcosa va
    storto, non resta nulla a metà.
    """
    o = OrdineProduzione.query.filter_by(codice=op_code).first_or_404()
    impatto = _calcola_impatto_eliminazione_op(o)

    try:
        # 1) Inverte la giacenza PRIMA di cancellare i movimenti che la
        # documentavano — l'ordine conta: dopo, non ci sarebbe più modo
        # di sapere quanto invertire.
        for riga in impatto['movimenti_giacenza']:
            g = GiacenzaWood.query.get(riga['codice'])
            if not g:
                g = GiacenzaWood(codice=riga['codice'], quantita=0)
                db.session.add(g)
            g.quantita = (g.quantita or 0) - riga['delta_totale_da_invertire']
            g.aggiornato_il = datetime.utcnow()

        # 2) Cancella i movimenti di giacenza di questo OP (lo storico
        # stesso, ora che il loro effetto è stato invertito).
        MovimentoGiacenzaWood.query.filter_by(riferimento=op_code).delete(synchronize_session=False)

        # 3) Cancella tutte le tabelle collegate via op_code...
        for modello, campo in _TABELLE_COLLEGATE_A_OP:
            modello.query.filter(getattr(modello, campo) == op_code).delete(synchronize_session=False)
        # ...e quelle collegate via vera foreign key sull'id (SequenzaAvanzamentoKPI,
        # SequenzaMonitorMacchina, SessioneLavoroMacchina, FotoLavorazioneMacchina,
        # ManodoperaRealeWood) — PRIMA di cancellare l'OP stesso, altrimenti il
        # database rifiuta la cancellazione per violazione del vincolo di
        # integrità (ForeignKeyViolation, il bug reale appena corretto qui).
        for modello, campo in _TABELLE_COLLEGATE_A_OP_PER_ID:
            modello.query.filter(getattr(modello, campo) == o.id).delete(synchronize_session=False)

        # 4) Infine l'OP stesso.
        db.session.delete(o)
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        return jsonify(ok=False, error=f'Eliminazione interrotta, nessuna modifica salvata: {e}'), 500

    return jsonify(ok=True, op_eliminato=op_code, impatto_applicato=impatto)


@pp_bp.route('/gantt-centri-costo')
def pagina_gantt_centri_costo():
    """
    Una pagina, un Gantt per centro di costo — carico giornaliero reale
    (ore necessarie / capacità del centro, che include già il numero di
    risorse equivalenti assegnate — vedi CentroCostoWood.n_risorse_
    equivalenti: raddoppiare le persone dimezza i giorni) per pianificare
    consegne, non solo una vista calendario. Riusa AL 100% la stessa
    simulazione già in produzione per 'Avanzamento Commesse' — nessun
    secondo motore di calcolo separato che rischi di disallinearsi.
    """
    return render_template('produzione_pp/gantt_centri_costo.html', active='gantt_centri_costo')


@pp_bp.route('/api/gantt/diagnostica')
def api_gantt_diagnostica():
    """
    ENDPOINT DIAGNOSTICO TEMPORANEO — il Gantt Centri di Costo risultava
    vuoto in produzione pur avendo creato i 4 OP di test; questo mostra,
    passo per passo, dove si ferma la catena (quanti OP aperti, quanti
    centri totali/esterni, e per ognuno dei TEST-DEMO cosa succede
    esplodendone la distinta) — da togliere una volta trovata la causa.
    """
    ordini = OrdineProduzione.query.filter(OrdineProduzione.stato.in_(STATI_CHE_IMPEGNANO)).all()
    centri_tutti = CentroCostoWood.query.all()
    centri = {c.id: c for c in centri_tutti}
    mappa_distinta = _carica_mappa_distinta_base_wood()

    dettaglio_test_demo = []
    for o in ordini:
        if not o.codice_articolo.startswith('TEST-DEMO'):
            continue
        saldo = (o.qta_pianificata or 0) - (o.qta_buona or 0)
        nodi = _esplodi_componenti_op(o, mappa_distinta=mappa_distinta)
        righe_nodi = []
        for n in nodi:
            cicli = CicloLavoroWood.query.filter_by(codice=n['codice']).order_by(CicloLavoroWood.sequenza).all()
            righe_nodi.append({
                'codice': n['codice'], 'moltiplicatore': n['moltiplicatore'],
                'n_cicli': len(cicli),
                'cicli': [{'centro_id': c.centro_costo_id,
                           'centro_nome': centri.get(c.centro_costo_id).nome if centri.get(c.centro_costo_id) else 'CENTRO INESISTENTE',
                           'centro_esterno': centri.get(c.centro_costo_id).esterno if centri.get(c.centro_costo_id) else None,
                           'produttivita_oraria': c.produttivita_oraria} for c in cicli],
            })
        dettaglio_test_demo.append({
            'op_codice': o.codice, 'codice_articolo': o.codice_articolo, 'stato': o.stato,
            'qta_pianificata': o.qta_pianificata, 'qta_buona': o.qta_buona, 'saldo': saldo,
            'n_nodi_esplosi': len(nodi), 'nodi': righe_nodi,
        })

    return jsonify({
        'n_ordini_aperti_totali': len(ordini),
        'n_ordini_test_demo_trovati': len(dettaglio_test_demo),
        'n_centri_totali': len(centri_tutti),
        'n_centri_esterni': sum(1 for c in centri_tutti if c.esterno),
        'centri_esterni_nomi': [c.nome for c in centri_tutti if c.esterno],
        'dettaglio_test_demo': dettaglio_test_demo,
    })


@pp_bp.route('/api/gantt/centro/<int:centro_id>/risorse', methods=['PUT'])
def api_gantt_centro_aggiorna_risorse(centro_id):
    """
    Aggiorna direttamente da questa pagina il numero di risorse equivalenti
    assegnate al centro (CentroCostoWood.n_risorse_equivalenti) — lo
    stesso identico campo già usato per il calcolo capacità/giorni di
    carico (raddoppiare le risorse dimezza i giorni): qui è solo esposto
    dove serve davvero, invece di dover andare su Centri di Costo per
    cambiarlo e tornare indietro a vedere l'effetto.
    """
    centro = CentroCostoWood.query.get_or_404(centro_id)
    d = request.get_json(force=True)
    try:
        n = float(d.get('n_risorse_equivalenti'))
    except (TypeError, ValueError):
        return jsonify(ok=False, error='Valore non valido'), 400
    if n <= 0:
        return jsonify(ok=False, error='Le risorse devono essere maggiori di zero'), 400
    centro.n_risorse_equivalenti = n
    db.session.commit()
    return jsonify(ok=True, n_risorse_equivalenti=n)


# ══════════════════════════════════════════════════════════════════════════════
#  MATRICE COMPETENZE — quali centri di costo ogni operatore è in grado di
#  coprire. Usata dal Gantt Centri di Costo per proporre, quando si assegna
#  gente a un centro, SOLO chi è davvero competente su quella macchina —
#  non un elenco generico di tutti gli operai.
# ══════════════════════════════════════════════════════════════════════════════
@pp_bp.route('/matrice-competenze')
def pagina_matrice_competenze():
    return render_template('produzione_pp/matrice_competenze.html', active='matrice_competenze')


@pp_bp.route('/api/operatori')
def api_operatori_lista():
    operatori = OperatoreWood.query.order_by(OperatoreWood.nome).all()
    return jsonify([{'id': o.id, 'nome': o.nome, 'attivo': o.attivo} for o in operatori])


@pp_bp.route('/api/operatori', methods=['POST'])
def api_operatori_crea():
    d = request.get_json(force=True)
    nome = (d.get('nome') or '').strip()
    if not nome:
        return jsonify(ok=False, error='Il nome è obbligatorio'), 400
    o = OperatoreWood(nome=nome, attivo=True)
    db.session.add(o)
    db.session.commit()
    return jsonify(ok=True, id=o.id)


@pp_bp.route('/api/operatori/<int:oid>', methods=['PUT'])
def api_operatori_aggiorna(oid):
    o = OperatoreWood.query.get_or_404(oid)
    d = request.get_json(force=True)
    if 'nome' in d:
        nome = (d.get('nome') or '').strip()
        if not nome:
            return jsonify(ok=False, error='Il nome è obbligatorio'), 400
        o.nome = nome
    if 'attivo' in d:
        o.attivo = bool(d.get('attivo'))
    db.session.commit()
    return jsonify(ok=True)


@pp_bp.route('/api/operatori/<int:oid>', methods=['DELETE'])
def api_operatori_elimina(oid):
    """Elimina l'operatore — a cascata anche le sue competenze e le sue
    assegnazioni correnti (ondelete='CASCADE' sui due modelli collegati).
    Se era assegnato a qualche centro, quel centro perde una risorsa
    contata: se vuoi solo che smetta di lavorare lì SENZA cancellarlo
    dall'anagrafica, usa 'Rimuovi dal centro' nel Gantt invece di
    eliminarlo del tutto qui."""
    o = OperatoreWood.query.get_or_404(oid)
    centri_da_ricalcolare = {a.centro_costo_id for a in AssegnazioneOperatoreCentroWood.query.filter_by(operatore_id=oid).all()}
    db.session.delete(o)
    db.session.flush()
    for centro_id in centri_da_ricalcolare:
        _ricalcola_risorse_da_assegnazioni(centro_id)
    db.session.commit()
    return jsonify(ok=True)


@pp_bp.route('/api/matrice-competenze')
def api_matrice_competenze():
    """Griglia completa: operatori × centri di costo, con quali coppie
    sono già segnate come competenti — per disegnare la matrice a
    caselle spuntabili."""
    operatori = OperatoreWood.query.filter_by(attivo=True).order_by(OperatoreWood.nome).all()
    centri = CentroCostoWood.query.order_by(CentroCostoWood.nome).all()
    competenze = {(c.operatore_id, c.centro_costo_id) for c in CompetenzaOperatoreWood.query.all()}
    return jsonify({
        'operatori': [{'id': o.id, 'nome': o.nome, 'dichiaratore': bool(o.dichiaratore),
                       'ha_badge': bool(o.codice_badge)} for o in operatori],
        'centri': [{'id': c.id, 'nome': c.nome} for c in centri],
        'competenze': [[op_id, centro_id] for op_id, centro_id in competenze],
    })


@pp_bp.route('/api/matrice-competenze/operai-da-registrare')
def api_matrice_competenze_operai_da_registrare():
    """
    Nomi di operai già visti lavorare (arrivati da MasterWork, sempre
    ASA Carpenteria Propria — l'unica ASA che l'integrazione gestisce,
    vedi ASA_MASTERWORK) O PIANIFICATI da Angelo per il turno successivo
    (Ghost Plan) che non hanno ANCORA nessuna competenza registrata
    nella Matrice — né come OperatoreWood mai creato, né come
    OperatoreWood creato ma con zero centri segnati. Usata per il
    promemoria automatico che compare ad Angelo finché non sono tutti a
    posto — nessun bisogno di 'pescare' nomi manualmente: arrivano già
    da soli, sia dalle dichiarazioni reali (EventoConsuntivoPP.operatore)
    sia dal piano che Angelo fa in MasterWork PRIMA ancora che l'operaio
    dichiari qualcosa.
    """
    nomi_da_masterwork = {r[0].strip() for r in db.session.query(EventoConsuntivoPP.operatore)
                           .filter(EventoConsuntivoPP.operatore.isnot(None),
                                   EventoConsuntivoPP.operatore != '').distinct().all()}
    # Oltre a chi ha GIA' dichiarato produzione, anche chi Angelo ha
    # PIANIFICATO in MasterWork (Ghost Plan, il piano delle 11:00/17:00
    # per il turno successivo) — senza questo, il promemoria arriverebbe
    # sempre DOPO la prima dichiarazione reale, troppo tardi rispetto a
    # quando Angelo pianifica davvero i turni. Non bloccante: se
    # MasterWork non è raggiungibile in questo momento, il promemoria
    # funziona comunque con i soli nomi già dichiarati (comportamento
    # precedente), non deve mai far sparire l'intero controllo.
    url = current_app.config.get('MASTERWORK_URL', '').rstrip('/')
    token = current_app.config.get('PP_API_TOKEN', '')
    if url and token:
        try:
            r = requests.get(f'{url}/api/operai-attivi', headers={'Authorization': f'Bearer {token}'}, timeout=5)
            r.raise_for_status()
            nomi_da_masterwork |= {n.strip() for n in r.json() if n and n.strip()}
        except requests.exceptions.RequestException:
            pass
    if not nomi_da_masterwork:
        return jsonify([])
    operatori_esistenti = {o.nome.strip().lower(): o.id for o in OperatoreWood.query.all()}
    ha_competenze = {c.operatore_id for c in CompetenzaOperatoreWood.query.all()}
    mancanti = sorted(nome for nome in nomi_da_masterwork
                       if operatori_esistenti.get(nome.strip().lower()) not in ha_competenze
                       or nome.strip().lower() not in operatori_esistenti)
    return jsonify(mancanti)


# ── Foto articolo da MasterWork (Mauri, 28/11/2026: il LIVE del Conto Lavoro deve mostrare le immagini
# dei lavori, che MasterWork tiene in anagrafica_articoli.foto_url) ─────────────────────────────────────
# Sta qui e non nel blueprint conto_lavoro perche' quel modulo per regola non chiama mai servizi esterni:
# la pagina LIVE si limita a puntare un <img> a questo indirizzo.
_FOTO_MW_CACHE = {}          # codice -> (istante, url o '')
_FOTO_MW_TTL = 3600          # foto trovata: 1 ora
_FOTO_MW_TTL_VUOTA = 120     # foto non trovata: si riprova dopo 2 minuti (MasterWork puo' essere aggiornato)


def _info_masterwork(codice):
    """Foto e CODICE INTERNO di un articolo, letti dal database di MasterWork (anagrafica_articoli).
    Il codice del Conto Lavoro (codice cliente) viene cercato come codice interno O esterno.
    Ritorna {'foto': url o '', 'codice_interno': 'FZ240' o ''}."""
    import time
    codice = (codice or '').strip().upper()
    if not codice:
        return {'foto': '', 'codice_interno': ''}
    ora = time.time()
    in_cache = _FOTO_MW_CACHE.get(codice)
    if in_cache and isinstance(in_cache[1], dict):
        trovato = in_cache[1]['foto'] or in_cache[1]['codice_interno']
        if ora - in_cache[0] < (_FOTO_MW_TTL if trovato else _FOTO_MW_TTL_VUOTA):
            return in_cache[1]
    url_mw = current_app.config.get('MASTERWORK_URL', '').rstrip('/')
    info = {'foto': '', 'codice_interno': ''}
    if url_mw:
        # il codice cliente puo' avere un nome diverso dentro MasterWork (mappa codici)
        candidati = [codice] + [m.codice_masterwork.strip().upper() for m in
                                MappaCodiceMasterWork.query.filter(
                                    db.func.upper(MappaCodiceMasterWork.codice_ironproduction) == codice).all()]
        for c in dict.fromkeys(candidati):
            # 1) codice interno O esterno — /api/foto_articolo di MasterWork
            try:
                r = requests.get(f'{url_mw}/api/foto_articolo', params={'codice': c}, timeout=4)
                j = (r.json() or {}) if r.ok else {}
            except (requests.exceptions.RequestException, ValueError):
                j = {}
            foto = j.get('foto_url') or ''
            interni = [a.get('codice_interno') for a in (j.get('articoli') or []) if a.get('codice_interno')]
            if foto and foto != 'None' and not info['foto']:
                info['foto'] = foto
            if interni and not info['codice_interno']:
                info['codice_interno'] = ', '.join(dict.fromkeys(i.strip() for i in interni))
            # 2) vecchio endpoint per solo codice interno, se MasterWork non e' aggiornato
            if not info['foto'] and not interni:
                try:
                    r = requests.get(f'{url_mw}/api/fasi_articolo/{requests.utils.quote(c, safe="")}', timeout=4)
                    j = (r.json() or {}) if r.ok else {}
                except (requests.exceptions.RequestException, ValueError):
                    j = {}
                foto = j.get('foto_url') or ''
                if foto and foto != 'None':
                    info['foto'] = foto
                if (j.get('fasi_disponibili') or j.get('fasi')) and not info['codice_interno']:
                    info['codice_interno'] = c
            if info['foto'] and info['codice_interno']:
                break
    _FOTO_MW_CACHE[codice] = (ora, info)
    return info


def _foto_masterwork(codice):
    return _info_masterwork(codice)['foto']


@pp_bp.route('/api/masterwork/codici-interni', methods=['POST'])
def api_masterwork_codici_interni():
    """{"codici": [...]} -> {codice: codice_interno MasterWork} per il LIVE Conto Lavoro."""
    from concurrent.futures import ThreadPoolExecutor
    codici = [str(c).strip() for c in ((request.get_json(silent=True) or {}).get('codici') or []) if str(c).strip()]
    codici = list(dict.fromkeys(codici))[:200]
    app = current_app._get_current_object()

    def uno(c):
        with app.app_context():
            return c, _info_masterwork(c)['codice_interno']
    with ThreadPoolExecutor(max_workers=8) as ex:
        return jsonify(dict(ex.map(uno, codici)))


_TEMPI_MW_CACHE = {'t': 0, 'dati': None}


def _fase_attiva(a):
    """Fase DISATTIVATA da Angelo in MasterWork (attivo = 0): es. A saldatura tolta perche' l'operaio fa la F
    (montaggio + saldatura). Non si mostra e non gonfia le ore di fabbisogno (Mauri, 16/12/2026)."""
    v = a.get('attivo', 1)
    return not (v is False or str(v).strip().lower() in ('0', 'false', 'no'))


def _solo_fasi_attive(dati):
    return [a for a in dati if isinstance(a, dict) and _fase_attiva(a)] if isinstance(dati, list) else dati


def _tempi_mw_dati():
    """Anagrafica articoli di MasterWork (tempo_stimato per fase), in cache 10 minuti. None se non risponde."""
    import time
    url_mw = current_app.config.get('MASTERWORK_URL', '').rstrip('/')
    if not url_mw:
        return None
    if time.time() - _TEMPI_MW_CACHE['t'] > 600 or _TEMPI_MW_CACHE['dati'] is None:
        try:
            r = requests.get(f'{url_mw}/api/analytics/articoli', timeout=15)
            dati = r.json() if r.ok else None
        except (requests.exceptions.RequestException, ValueError):
            dati = None
        if isinstance(dati, list):
            _TEMPI_MW_CACHE.update(t=time.time(), dati=_solo_fasi_attive(dati))
    return _TEMPI_MW_CACHE['dati']


@pp_bp.route('/api/masterwork/tempi-standard', methods=['POST'])
def api_masterwork_tempi_standard_codici():
    """{"codici": [codici cliente]} -> {"ok", "minuti": {codice: minuti/pezzo totali di tutte le fasi, o null se
    il codice non ha tempi in MasterWork}}. Per il totale ore/gg uomo per cliente del LIVE (Mauri, 05/12/2026)."""
    from concurrent.futures import ThreadPoolExecutor
    codici = [str(c).strip() for c in ((request.get_json(silent=True) or {}).get('codici') or []) if str(c).strip()]
    codici = list(dict.fromkeys(codici))[:300]
    if not current_app.config.get('MASTERWORK_URL'):
        return jsonify(ok=False, error='MASTERWORK_URL non impostato', minuti={})
    dati = _tempi_mw_dati()
    if dati is None:
        return jsonify(ok=False, error='MasterWork non risponde', minuti={})
    per_interno = {}
    for a in dati:
        k = (a.get('codice_interno') or '').strip().upper()
        try:
            per_interno[k] = per_interno.get(k, 0) + float(a.get('tempo_stimato') or 0)
        except (TypeError, ValueError):
            pass
    app = current_app._get_current_object()

    def uno(c):
        with app.app_context():
            return c, _info_masterwork(c)['codice_interno']
    with ThreadPoolExecutor(max_workers=8) as ex:
        interni = dict(ex.map(uno, codici))
    minuti = {}
    for c in codici:
        lista = [i.strip().upper() for i in (interni.get(c) or '').split(',') if i.strip()]
        tot = sum(per_interno.get(i, 0) for i in lista)
        minuti[c] = round(tot, 2) if tot > 0 else None
    return jsonify(ok=True, minuti=minuti)


@pp_bp.route('/api/masterwork/tempi-standard/<path:codice>')
def api_masterwork_tempi_standard(codice):
    """Tempi standard fase per fase (anagrafica_articoli.tempo_stimato, minuti/pezzo) di un
    codice del Conto Lavoro, letti da MasterWork (/api/analytics/articoli, gia' usato da
    MasterAnalytics). Il codice cliente viene tradotto nel codice interno MasterWork."""
    import time
    url_mw = current_app.config.get('MASTERWORK_URL', '').rstrip('/')
    if not url_mw:
        return jsonify(ok=False, error='MASTERWORK_URL non impostato', fasi=[])
    interni = [i.strip().upper() for i in (_info_masterwork(codice)['codice_interno'] or '').split(',') if i.strip()]
    if not interni:
        return jsonify(ok=True, codice_interno='', fasi=[], totale_minuti=0)
    if time.time() - _TEMPI_MW_CACHE['t'] > 600 or _TEMPI_MW_CACHE['dati'] is None:
        try:
            r = requests.get(f'{url_mw}/api/analytics/articoli', timeout=15)
            dati = r.json() if r.ok else None
        except (requests.exceptions.RequestException, ValueError):
            dati = None
        if isinstance(dati, list):
            _TEMPI_MW_CACHE.update(t=time.time(), dati=_solo_fasi_attive(dati))
        elif _TEMPI_MW_CACHE['dati'] is None:
            return jsonify(ok=False, error='MasterWork non risponde', fasi=[])
    fasi = []
    for a in _TEMPI_MW_CACHE['dati']:
        if (a.get('codice_interno') or '').strip().upper() in interni:
            try:
                minuti = float(a.get('tempo_stimato') or 0)
            except (TypeError, ValueError):
                minuti = 0
            fasi.append({'codice_interno': a.get('codice_interno'), 'fase': a.get('fase') or '',
                         'descrizione_fase': a.get('descrizione_fase') or '', 'minuti': round(minuti, 2)})
    fasi.sort(key=lambda f: (f['codice_interno'] or '', f['fase']))
    # TEMPO MEDIO REALE dalle produzioni di MasterWork, accanto allo standard (Mauri, 09/12/2026):
    # minuti lavorati / pezzi fatti dei lavori COMPLETATI di quel codice interno e fase.
    reali = _tempi_reali_mw(url_mw)
    for f in fasi:
        x = reali.get(((f['codice_interno'] or '').strip().upper(), (f['fase'] or '').strip().upper()))
        f['minuti_reali'] = round(x['minuti'] / x['pezzi'], 2) if x and x['pezzi'] > 0 else None
        f['n_lavori'] = x['n'] if x else 0
        f['pezzi_reali'] = x['pezzi'] if x else 0
    con_reale = [f for f in fasi if f['minuti_reali'] is not None]
    return jsonify(ok=True, codice_interno=', '.join(interni), fasi=fasi,
                   totale_minuti=round(sum(f['minuti'] for f in fasi), 2),
                   totale_reale=round(sum(f['minuti_reali'] for f in con_reale), 2) if con_reale else None,
                   totale_standard_con_reale=round(sum(f['minuti'] for f in con_reale), 2),
                   reale_parziale=bool(con_reale) and len(con_reale) < len(fasi),
                   reale_disponibile=reali is not _REALI_VUOTO)


_TEMPI_REALI_MW_CACHE = {'t': 0, 'dati': None}
_REALI_VUOTO = {}


def _tempi_reali_mw(url_mw):
    """{(CODICE_INTERNO, FASE): {"minuti", "pezzi", "n"}} dai lavori COMPLETATI di MasterWork
    (/api/analytics/lavori, gli ultimi 5000), in cache 10 minuti. _REALI_VUOTO se MasterWork non risponde."""
    import time
    if time.time() - _TEMPI_REALI_MW_CACHE['t'] > 600 or _TEMPI_REALI_MW_CACHE['dati'] is None:
        try:
            r = requests.get(f'{url_mw}/api/analytics/lavori', timeout=20)
            lavori = r.json() if r.ok else None
        except (requests.exceptions.RequestException, ValueError):
            lavori = None
        if isinstance(lavori, list):
            _TEMPI_REALI_MW_CACHE['lavori'] = lavori
            somme = {}
            for l in lavori:
                try:
                    minuti, pezzi = float(l.get('durata_minuti') or 0), float(l.get('pezzi_fatti') or 0)
                except (TypeError, ValueError):
                    continue
                if minuti <= 0 or pezzi <= 0:
                    continue
                k = ((l.get('codice_interno') or '').strip().upper(), (l.get('fase') or '').strip().upper())
                x = somme.setdefault(k, {'minuti': 0.0, 'pezzi': 0.0, 'n': 0})
                x['minuti'] += minuti; x['pezzi'] += pezzi; x['n'] += 1
            _TEMPI_REALI_MW_CACHE.update(t=time.time(), dati=somme)
        elif _TEMPI_REALI_MW_CACHE['dati'] is None:
            return _REALI_VUOTO
    return _TEMPI_REALI_MW_CACHE['dati']


_ANOMALIE_MW_CACHE = {'t': 0, 'dati': None}


@pp_bp.route('/api/masterwork/anomalie', methods=['POST'])
def api_masterwork_anomalie():
    """Anomalie segnalate dagli operai su MasterWork (tasto "Segnala anomalia" sul
    cellulare) che riguardano i codici del Conto Lavoro: {"codici": [codici cliente]}.
    Il codice cliente viene tradotto nel codice interno MasterWork (interno o esterno).
    Lo stato "risolta" lo tiene il Conto Lavoro (cl_anomalia_risolta)."""
    import time
    from concurrent.futures import ThreadPoolExecutor
    codici = [str(c).strip() for c in ((request.get_json(silent=True) or {}).get('codici') or []) if str(c).strip()]
    codici = list(dict.fromkeys(codici))[:300]
    url_mw = current_app.config.get('MASTERWORK_URL', '').rstrip('/')
    if not url_mw:
        return jsonify(ok=False, error='MASTERWORK_URL non impostato', anomalie=[])
    app = current_app._get_current_object()

    def uno(c):
        with app.app_context():
            return c, _info_masterwork(c)['codice_interno']
    with ThreadPoolExecutor(max_workers=8) as ex:
        interni = dict(ex.map(uno, codici))
    # codice interno MasterWork -> codici del Conto Lavoro
    per_interno = {}
    for c, i in interni.items():
        for pezzo in (i or '').split(','):
            if pezzo.strip():
                per_interno.setdefault(pezzo.strip().upper(), []).append(c)

    if time.time() - _ANOMALIE_MW_CACHE['t'] > 30 or _ANOMALIE_MW_CACHE['dati'] is None:
        try:
            r = requests.get(f'{url_mw}/api/analytics/correzioni_self_service',
                             params={'tutte': '1', 'giorni': '120'}, timeout=6)
            dati = r.json() if r.ok else None
        except (requests.exceptions.RequestException, ValueError):
            dati = None
        if not isinstance(dati, list):
            return jsonify(ok=False, error='MasterWork non risponde', anomalie=_ANOMALIE_MW_CACHE['dati'] or [])
        _ANOMALIE_MW_CACHE.update(t=time.time(), dati=dati)
    anomalie = []
    for a in _ANOMALIE_MW_CACHE['dati'] or []:
        legati = per_interno.get((a.get('codice_interno') or '').strip().upper())
        if legati:
            anomalie.append({**a, 'codici': legati})
    return jsonify(ok=True, anomalie=anomalie)


_ANOMALIE_TEMPI_MW_CACHE = {'t': 0, 'dati': None}


@pp_bp.route('/api/masterwork/anomalie-tempi', methods=['POST'])
def api_masterwork_anomalie_tempi():
    """Segnalazioni di TEMPO fatte dagli operai dal cellulare di MasterWork (tempo previsto contro tempo
    reale + motivo) per i codici del Conto Lavoro: {"codici": [codici cliente]}. Diverse dalle segnalazioni
    libere (/api/masterwork/anomalie), che restano solo su MasterWork."""
    import time
    from concurrent.futures import ThreadPoolExecutor
    codici = [str(c).strip() for c in ((request.get_json(silent=True) or {}).get('codici') or []) if str(c).strip()]
    codici = list(dict.fromkeys(codici))[:300]
    url_mw = current_app.config.get('MASTERWORK_URL', '').rstrip('/')
    if not url_mw:
        return jsonify(ok=False, error='MASTERWORK_URL non impostato', anomalie=[])
    app = current_app._get_current_object()

    def uno(c):
        with app.app_context():
            return c, _info_masterwork(c)['codice_interno']
    with ThreadPoolExecutor(max_workers=8) as ex:
        interni = dict(ex.map(uno, codici))
    per_interno = {}
    for c, i in interni.items():
        for pezzo in (i or '').split(','):
            if pezzo.strip():
                per_interno.setdefault(pezzo.strip().upper(), []).append(c)

    if time.time() - _ANOMALIE_TEMPI_MW_CACHE['t'] > 30 or _ANOMALIE_TEMPI_MW_CACHE['dati'] is None:
        try:
            r = requests.get(f'{url_mw}/api/analytics/anomalie_tempi', params={'tutte': '1', 'giorni': '120'}, timeout=6)
            dati = r.json() if r.ok else None
        except (requests.exceptions.RequestException, ValueError):
            dati = None
        if not isinstance(dati, list):
            # MasterWork non risponde o non ha ancora l'endpoint: nessuna anomalia di tempo, il LIVE funziona uguale
            return jsonify(ok=False, error='MasterWork non risponde', anomalie=[])
        _ANOMALIE_TEMPI_MW_CACHE.update(t=time.time(), dati=dati)
    anomalie = []
    for a in _ANOMALIE_TEMPI_MW_CACHE['dati'] or []:
        if a.get('letta'):
            continue
        legati = per_interno.get((a.get('codice_interno') or '').strip().upper())
        if legati:
            anomalie.append({**a, 'codici': legati})
    return jsonify(ok=True, anomalie=anomalie)


_PRODOTTO_MW_CACHE = {}   # chiave richiesta -> (istante, risposta)


@pp_bp.route('/api/masterwork/prodotto-ultima-fase', methods=['POST'])
def api_masterwork_prodotto_ultima_fase():
    """PRODOTTA del LIVE Conto Lavoro letta da MasterWork (Mauri, 02/12/2026): pezzi dichiarati dagli operai
    nell'ULTIMA fase dell'articolo (per i prodotti di saldatura, l'ultima fase di saldatura).
    Corpo: {"codici": {"<codice cliente>": "YYYY-MM-DD" (da quando contare) | null}}.
    Risposta: {"ok": true, "prodotto": {"<codice cliente>": {"pezzi": 120, "dettaglio": [{interno, fase, pezzi}]}}}.
    Un codice senza codice interno in MasterWork non compare: il LIVE usa allora la Prodotta degli OP."""
    import time
    from concurrent.futures import ThreadPoolExecutor
    grezzi = (request.get_json(silent=True) or {}).get('codici') or {}
    if isinstance(grezzi, list):
        grezzi = {c: None for c in grezzi}
    richiesta = {}
    for c, dal in list(grezzi.items())[:300]:
        c = str(c or '').strip()
        if c:
            richiesta[c] = str(dal or '').strip()[:10] or None
    url_mw = current_app.config.get('MASTERWORK_URL', '').rstrip('/')
    if not url_mw:
        return jsonify(ok=False, error='MASTERWORK_URL non impostato', prodotto={})
    if not richiesta:
        return jsonify(ok=True, prodotto={})
    chiave = repr(sorted(richiesta.items()))
    in_cache = _PRODOTTO_MW_CACHE.get(chiave)
    if in_cache and time.time() - in_cache[0] < 30:
        return jsonify(ok=True, prodotto=in_cache[1])
    app = current_app._get_current_object()

    def uno(c):
        with app.app_context():
            return c, _info_masterwork(c)['codice_interno']
    with ThreadPoolExecutor(max_workers=8) as ex:
        interni = dict(ex.map(uno, list(richiesta)))
    per_codice = {}      # codice cliente -> [interni]
    dal_interno = {}     # interno -> data piu' vecchia richiesta
    for c, i in interni.items():
        lista = [x.strip().upper() for x in (i or '').split(',') if x.strip()]
        if not lista:
            continue
        per_codice[c] = lista
        for x in lista:
            d = richiesta[c] or '1900-01-01'
            dal_interno[x] = min(dal_interno.get(x, d), d)
    prodotto = {}
    if dal_interno:
        try:
            r = requests.post(f'{url_mw}/api/analytics/prodotto_ultima_fase', json={'codici': dal_interno}, timeout=8)
            dati = r.json() if r.ok else None
        except (requests.exceptions.RequestException, ValueError):
            dati = None
        if not isinstance(dati, dict):
            # MasterWork non risponde o non ha ancora l'endpoint: il LIVE resta sulla Prodotta degli OP
            return jsonify(ok=False, error='MasterWork non risponde', prodotto={})
        for c, lista in per_codice.items():
            dettaglio = [{'interno': x, 'fase': (dati.get(x) or {}).get('descrizione_fase') or (dati.get(x) or {}).get('ultima_fase') or '',
                          'pezzi': int((dati.get(x) or {}).get('pezzi') or 0)} for x in lista if x in dati]
            if dettaglio:
                prodotto[c] = {'pezzi': sum(d['pezzi'] for d in dettaglio), 'dettaglio': dettaglio}
    _PRODOTTO_MW_CACHE.clear()
    _PRODOTTO_MW_CACHE[chiave] = (time.time(), prodotto)
    return jsonify(ok=True, prodotto=prodotto)


_IN_PRODUZIONE_MW_CACHE = {'t': 0, 'dati': None}


@pp_bp.route('/api/masterwork/in-produzione')
def api_masterwork_in_produzione():
    """Codici IN PRODUZIONE adesso in MasterWork (lavori IN CORSO), con chi li sta facendo — per mettere in cima
    e in evidenza la riga nel LIVE Conto Lavoro (Mauri, 07/12/2026). Legge /live_squadre/dati di MasterWork
    (la pagina LIVE SQUADRE), in cache 15 secondi.
    Risposta: {"ok", "lavori": [{"codice", "operaio", "fase", "descrizione", "dalle", "minuti"}]}."""
    import time
    url_mw = current_app.config.get('MASTERWORK_URL', '').rstrip('/')
    if not url_mw:
        return jsonify(ok=False, error='MASTERWORK_URL non impostato', lavori=[])
    if time.time() - _IN_PRODUZIONE_MW_CACHE['t'] > 15 or _IN_PRODUZIONE_MW_CACHE['dati'] is None:
        try:
            r = requests.get(f'{url_mw}/live_squadre/dati', timeout=8)
            dati = r.json() if r.ok else None
        except (requests.exceptions.RequestException, ValueError):
            dati = None
        if not isinstance(dati, dict):
            return jsonify(ok=False, error='MasterWork non risponde', lavori=[])
        lavori = []
        for g in dati.get('gruppi') or []:
            for c in g.get('cards') or []:
                for l in c.get('lavori') or []:
                    if str(l.get('codice') or '').strip():
                        lavori.append({'codice': str(l['codice']).strip().upper(), 'operaio': c.get('nome') or '',
                                       'fase': l.get('fase') or '', 'descrizione': l.get('descrizione') or '',
                                       'dalle': l.get('dalle') or '', 'minuti': l.get('minuti')})
        _IN_PRODUZIONE_MW_CACHE.update(t=time.time(), dati=lavori)
    return jsonify(ok=True, lavori=_IN_PRODUZIONE_MW_CACHE['dati'])


@pp_bp.route('/api/masterwork/dichiarazioni-ultima-fase', methods=['POST'])
def api_masterwork_dichiarazioni_ultima_fase():
    """CARICHI di produzione del popup Movimenti del LIVE Conto Lavoro (Mauri, 05/12/2026): le dichiarazioni
    dell'ULTIMA fase in MasterWork (le stesse che fanno la colonna Prodotta), con operaio, data e pezzi.
    Corpo: {"codice": "<codice cliente>"}. Risposta: {"ok", "codice_interno", "dichiarazioni": [{interno, fase,
    data, operaio, pezzi, durata_minuti}]}."""
    codice = str((request.get_json(silent=True) or {}).get('codice') or '').strip()
    url_mw = current_app.config.get('MASTERWORK_URL', '').rstrip('/')
    if not url_mw:
        return jsonify(ok=False, error='MASTERWORK_URL non impostato', dichiarazioni=[])
    interni = [x.strip().upper() for x in (_info_masterwork(codice)['codice_interno'] or '').split(',') if x.strip()]
    if not interni:
        return jsonify(ok=True, codice_interno='', dichiarazioni=[])
    try:
        r = requests.post(f'{url_mw}/api/analytics/dichiarazioni_ultima_fase', json={'codici': interni}, timeout=8)
        dati = r.json() if r.ok else None
    except (requests.exceptions.RequestException, ValueError):
        dati = None
    if not isinstance(dati, dict):
        return jsonify(ok=False, error='MasterWork non risponde (o non ha ancora l\'elenco dichiarazioni)', dichiarazioni=[])
    lista = []
    for x in interni:
        blocco = dati.get(x) or {}
        fase = blocco.get('descrizione_fase') or blocco.get('ultima_fase') or ''
        for d in blocco.get('dichiarazioni') or []:
            lista.append({'interno': x, 'fase': fase, 'data': d.get('data') or '', 'ora_inizio': d.get('ora_inizio') or '',
                          'operaio': d.get('operaio') or '', 'pezzi': int(d.get('pezzi') or 0),
                          'durata_minuti': int(d.get('durata_minuti') or 0)})
    lista.sort(key=lambda d: (d['data'], d['ora_inizio']), reverse=True)
    return jsonify(ok=True, codice_interno=', '.join(interni), dichiarazioni=lista)


@pp_bp.route('/api/masterwork/stato-articolo', methods=['POST'])
def api_masterwork_stato_articolo():
    """Porta su MasterWork lo stato deciso da Angelo per un codice del Conto lavoro (Mauri, 02/12/2026):
    {"codice": "<codice cliente>", "stato": "NUOVO" | "REVISIONE" | "SOSPESO" | ""}. MasterWork lo mostra sul cellulare
    (NUOVO: FASI DA VEDERE / FASI DA RIVEDERE) e con SOSPESO blocca l'avvio del lavoro."""
    d = request.get_json(silent=True) or {}
    codice = str(d.get('codice') or '').strip()
    stato = str(d.get('stato') or '').strip().upper()
    if stato not in ('', 'NUOVO', 'REVISIONE', 'SOSPESO') or not codice:
        return jsonify(ok=False, error='Dati non validi.'), 400
    url_mw = current_app.config.get('MASTERWORK_URL', '').rstrip('/')
    token = current_app.config.get('PP_API_TOKEN', '')
    if not url_mw or not token:
        return jsonify(ok=False, error='MASTERWORK_URL o PP_API_TOKEN non impostati: MasterWork non avvisato.')
    _FOTO_MW_CACHE.pop(codice.upper(), None)          # rilegge il codice interno, puo' essere appena stato creato
    interni = [x.strip() for x in (_info_masterwork(codice)['codice_interno'] or '').split(',') if x.strip()]
    if not interni:
        return jsonify(ok=False, non_in_masterwork=True,
                       error=f'{codice} non ha ancora un codice interno in MasterWork: sul cellulare lo stato comparirà '
                             'quando il codice sarà creato in anagrafica MasterWork (poi premi di nuovo).')
    try:
        r = requests.post(f'{url_mw}/api/ironproduction/stato_articolo', json={'codici': interni, 'stato': stato},
                          headers={'Authorization': f'Bearer {token}'}, timeout=8)
        j = r.json() if r.ok else {}
    except (requests.exceptions.RequestException, ValueError):
        j = {}
    if not j.get('ok'):
        return jsonify(ok=False, error='MasterWork non risponde o non ha ancora la funzione: riprova più tardi.')
    return jsonify(ok=True, interni=j.get('aggiornati') or [], non_trovati=j.get('non_trovati') or [])


@pp_bp.route('/api/masterwork/anomalie-tempi/segna-lette', methods=['POST'])
def api_masterwork_anomalie_tempi_segna_lette():
    """Dopo "E' stato risolto" nel Conto Lavoro: la segnalazione di tempo risulta letta anche su MasterWork."""
    ids = [int(i) for i in ((request.get_json(silent=True) or {}).get('ids') or []) if str(i).isdigit()]
    url_mw = current_app.config.get('MASTERWORK_URL', '').rstrip('/')
    if not ids or not url_mw:
        return jsonify(ok=False)
    try:
        r = requests.post(f'{url_mw}/api/analytics/anomalie_tempi/segna_lette', json={'ids': ids}, timeout=6)
        _ANOMALIE_TEMPI_MW_CACHE['t'] = 0
        return jsonify(ok=r.ok)
    except requests.exceptions.RequestException:
        return jsonify(ok=False)


@pp_bp.route('/api/masterwork/anomalie/segna-lette', methods=['POST'])
def api_masterwork_anomalie_segna_lette():
    """Dopo "È stato risolto" nel Conto Lavoro: l'anomalia sparisce anche dall'alert di Angelo su MasterWork."""
    ids = [int(i) for i in ((request.get_json(silent=True) or {}).get('ids') or []) if str(i).isdigit()]
    url_mw = current_app.config.get('MASTERWORK_URL', '').rstrip('/')
    if not ids or not url_mw:
        return jsonify(ok=False)
    try:
        r = requests.post(f'{url_mw}/api/analytics/correzioni_self_service/segna_lette', json={'ids': ids}, timeout=6)
        _ANOMALIE_MW_CACHE['t'] = 0
        return jsonify(ok=r.ok)
    except requests.exceptions.RequestException:
        return jsonify(ok=False)


@pp_bp.route('/api/masterwork/foto-diagnosi/<path:codice>')
def api_foto_masterwork_diagnosi(codice):
    """Perche' una foto non compare nel LIVE Conto Lavoro: codici provati e risposta di MasterWork."""
    url_mw = current_app.config.get('MASTERWORK_URL', '').rstrip('/')
    c0 = (codice or '').strip().upper()
    candidati = [c0] + [m.codice_masterwork.strip().upper() for m in MappaCodiceMasterWork.query.filter(
        db.func.upper(MappaCodiceMasterWork.codice_ironproduction) == c0).all()]
    prove = []
    for c in dict.fromkeys(candidati):
        if not url_mw:
            break
        for nome, indirizzo, parametri in (
                ('interno o esterno', f'{url_mw}/api/foto_articolo', {'codice': c}),
                ('solo interno', f'{url_mw}/api/fasi_articolo/{requests.utils.quote(c, safe="")}', None)):
            try:
                r = requests.get(indirizzo, params=parametri, timeout=6)
                j = r.json() if r.ok else {}
                prove.append({'codice': c, 'ricerca': nome, 'http': r.status_code,
                              'trovati': j.get('articoli', j.get('fasi', [])), 'foto_url': j.get('foto_url') or ''})
            except (requests.exceptions.RequestException, ValueError) as e:
                prove.append({'codice': c, 'ricerca': nome, 'errore': str(e)[:200]})
    return jsonify({'codice': c0, 'MASTERWORK_URL': url_mw or 'NON IMPOSTATO', 'prove': prove,
                    'in_cache': _FOTO_MW_CACHE.get(c0.upper(), (None, None))[1]})


@pp_bp.route('/api/masterwork/foto/<path:codice>')
def api_foto_masterwork(codice):
    """Reindirizza all'immagine dell'articolo in MasterWork (Supabase/Dropbox...), 404 se non c'e'."""
    from flask import redirect
    foto = _foto_masterwork(codice)
    if not foto:
        return ('', 404, {'Cache-Control': 'no-store'})
    return redirect(foto, code=302)


@pp_bp.route('/api/matrice-competenze/cerca-operatore-masterwork')
def api_matrice_competenze_cerca_operatore_masterwork():
    """
    Ricerca libera sull'INTERA anagrafica dipendenti di MasterWork
    (endpoint /api/dipendenti/ricerca lato MasterWork) — a differenza di
    operai-da-registrare qui sopra, che mostra solo chi ha GIA'
    dichiarato o è pianificato nel Ghost Plan, questa interroga TUTTI gli
    operai schedati in MasterWork, anche chi non ha mai lavorato su
    Carpenteria Propria (richiesta Mauri 20/10/2026: scrivendo 'BISC'
    deve suggerire 'BISCARO PARRINI'). Chiamata LIVE a ogni ricerca
    (nessuna cache, a differenza della lista sopra) perché l'anagrafica è
    troppo grande per scaricarla intera a ogni tasto — richiede almeno 2
    caratteri. Nessun errore bloccante se MasterWork non risponde: la
    lista "operai-da-registrare" resta comunque disponibile.
    """
    q = (request.args.get('q') or '').strip()
    if len(q) < 2:
        return jsonify([])
    url = current_app.config.get('MASTERWORK_URL', '').rstrip('/')
    token = current_app.config.get('PP_API_TOKEN', '')
    if not (url and token):
        return jsonify([])
    try:
        r = requests.get(f'{url}/api/dipendenti/ricerca', params={'q': q},
                          headers={'Authorization': f'Bearer {token}'}, timeout=5)
        r.raise_for_status()
        return jsonify(sorted({n.strip() for n in r.json() if n and n.strip()}))
    except requests.exceptions.RequestException:
        return jsonify([])


@pp_bp.route('/api/matrice-competenze/toggle', methods=['POST'])
def api_matrice_competenze_toggle():
    d = request.get_json(force=True)
    operatore_id = d.get('operatore_id')
    centro_costo_id = d.get('centro_costo_id')
    if not operatore_id or not centro_costo_id:
        return jsonify(ok=False, error='Operatore e centro sono obbligatori'), 400
    OperatoreWood.query.get_or_404(operatore_id)
    CentroCostoWood.query.get_or_404(centro_costo_id)
    riga = CompetenzaOperatoreWood.query.filter_by(operatore_id=operatore_id, centro_costo_id=centro_costo_id).first()
    if riga:
        db.session.delete(riga)
        attivo_ora = False
    else:
        db.session.add(CompetenzaOperatoreWood(operatore_id=operatore_id, centro_costo_id=centro_costo_id))
        attivo_ora = True
    db.session.commit()
    return jsonify(ok=True, competente=attivo_ora)


def _ricalcola_risorse_da_assegnazioni(centro_id):
    """
    n_risorse_equivalenti di un centro DERIVA dal numero di operatori
    davvero assegnati là (AssegnazioneOperatoreCentroWood), non più da un
    numero scritto a mano — contare le teste vere è più affidabile di un
    numero che può disallinearsi da chi è davvero lì. Se il centro non ha
    NESSUNA assegnazione tracciata (nessuno ha ancora usato il nuovo
    sistema per lui), non tocca il valore esistente — resta modificabile
    a mano come prima, per compatibilità con i centri non ancora
    migrati a persone nominative.
    """
    n_assegnati = AssegnazioneOperatoreCentroWood.query.filter_by(centro_costo_id=centro_id).count()
    if n_assegnati > 0:
        centro = CentroCostoWood.query.get(centro_id)
        if centro:
            centro.n_risorse_equivalenti = n_assegnati


@pp_bp.route('/api/gantt/centro/<int:centro_id>/operatori')
def api_gantt_centro_operatori(centro_id):
    """
    Per il Gantt di questo centro: chi è COMPETENTE (può essere scelto) e
    chi è ATTUALMENTE assegnato (conta già nel carico) — la selezione
    proposta è filtrata alla sola Matrice Competenze di questo centro,
    mai un elenco generico di tutti gli operai.
    """
    CentroCostoWood.query.get_or_404(centro_id)
    competenti_ids = {c.operatore_id for c in CompetenzaOperatoreWood.query.filter_by(centro_costo_id=centro_id).all()}
    assegnati_ids = {a.operatore_id for a in AssegnazioneOperatoreCentroWood.query.filter_by(centro_costo_id=centro_id).all()}
    operatori = OperatoreWood.query.filter(OperatoreWood.id.in_(competenti_ids | assegnati_ids)).order_by(OperatoreWood.nome).all()
    return jsonify([{'id': o.id, 'nome': o.nome, 'competente': o.id in competenti_ids, 'assegnato': o.id in assegnati_ids}
                     for o in operatori])


@pp_bp.route('/api/gantt/centro/<int:centro_id>/operatori/toggle', methods=['POST'])
def api_gantt_centro_operatori_toggle(centro_id):
    """
    Assegna/disassegna un operatore a questo centro — SOLO se è
    competente (la Matrice Competenze è un cancello, non un suggerimento:
    non si assegna per sbaglio chi non sa usare quella macchina). Ogni
    cambiamento ricalcola subito n_risorse_equivalenti del centro dal
    numero di persone davvero assegnate.
    """
    centro = CentroCostoWood.query.get_or_404(centro_id)
    d = request.get_json(force=True)
    operatore_id = d.get('operatore_id')
    if not operatore_id:
        return jsonify(ok=False, error='Operatore obbligatorio'), 400
    operatore = OperatoreWood.query.get_or_404(operatore_id)
    e_competente = CompetenzaOperatoreWood.query.filter_by(operatore_id=operatore_id, centro_costo_id=centro_id).first()
    if not e_competente:
        return jsonify(ok=False, error=f'{operatore.nome} non risulta competente su {centro.nome} — '
                                        f'aggiungilo prima nella Matrice Competenze.'), 400
    riga = AssegnazioneOperatoreCentroWood.query.filter_by(operatore_id=operatore_id, centro_costo_id=centro_id).first()
    if riga:
        db.session.delete(riga)
        assegnato_ora = False
    else:
        db.session.add(AssegnazioneOperatoreCentroWood(operatore_id=operatore_id, centro_costo_id=centro_id))
        assegnato_ora = True
    db.session.flush()
    _ricalcola_risorse_da_assegnazioni(centro_id)
    db.session.commit()
    return jsonify(ok=True, assegnato=assegnato_ora, n_risorse_equivalenti=centro.n_risorse_equivalenti)


@pp_bp.route('/gantt-operatore/<int:operatore_id>')
def pagina_gantt_operatore(operatore_id):
    """Gantt PERSONALE — su quali centri questo operatore è assegnato, e
    per ciascuno la sua coda di lavoro (stessa fonte del Gantt per
    centro, solo filtrata sui centri che riguardano lui)."""
    operatore = OperatoreWood.query.get_or_404(operatore_id)
    return render_template('produzione_pp/gantt_operatore.html', active='gantt_centri_costo', operatore=operatore)


@pp_bp.route('/api/gantt/operatore/<int:operatore_id>')
def api_gantt_operatore(operatore_id):
    operatore = OperatoreWood.query.get_or_404(operatore_id)
    centri_assegnato = (CentroCostoWood.query.join(AssegnazioneOperatoreCentroWood,
                        AssegnazioneOperatoreCentroWood.centro_costo_id == CentroCostoWood.id)
                        .filter(AssegnazioneOperatoreCentroWood.operatore_id == operatore_id).all())
    _risultati, segmenti_per_centro = calcola_avanzamento_commesse()
    centri_out = []
    for centro in centri_assegnato:
        cap = _capacita_giornaliera_ore(centro)
        centri_out.append({
            'id': centro.id, 'nome': centro.nome,
            'capacita_ore_giorno': cap or (DEFAULT_ORE_GIORNO * (centro.n_risorse_equivalenti or 1)),
            'segmenti': segmenti_per_centro.get(centro.id, []),
        })
    return jsonify({'operatore': {'id': operatore.id, 'nome': operatore.nome}, 'centri': centri_out})


@pp_bp.route('/api/gantt/centri')
def api_gantt_centri():
    """Elenco dei centri di costo con del carico in coda — giorni totali
    stimati (ore/capacità) per un colpo d'occhio su quali sono più carichi
    prima di aprirne uno."""
    _risultati, segmenti_per_centro = calcola_avanzamento_commesse()
    centri = {c.id: c for c in CentroCostoWood.query.all()}
    righe = []
    for centro_id, segmenti in segmenti_per_centro.items():
        centro = centri.get(centro_id)
        if not centro:
            continue
        ore_totali = sum(s['ore'] for s in segmenti)
        # Stesso fix di avanzamento.py: senza questo, il fallback ignorava
        # le risorse assegnate quando la capacità precisa non è
        # configurata — mettere più persone non cambiava la stima.
        cap = _capacita_giornaliera_ore(centro) or (DEFAULT_ORE_GIORNO * (centro.n_risorse_equivalenti or 1))
        righe.append({
            'id': centro_id, 'nome': centro.nome,
            'n_commesse': len({s['op_codice'] for s in segmenti}),
            'giorni_di_carico': round(ore_totali / cap, 1) if cap else None,
            'n_risorse_equivalenti': centro.n_risorse_equivalenti or 1,
        })
    righe.sort(key=lambda r: r['nome'])
    return jsonify(righe)


@pp_bp.route('/gantt-generale')
def pagina_gantt_generale():
    """
    Vista UNIFICATA — tutti i Gantt dei centri di costo impilati in
    un'unica pagina, sulla STESSA scala temporale, per riprogrammare
    l'intera produzione da un unico posto: trascinando una commessa in
    avanti su UN centro, l'intero programma (ogni altro centro che quella
    commessa e le altre attraversano) si ricalcola da capo — nessun passo
    manuale in più, la simulazione è sempre ricalcolata da zero a ogni
    richiesta, mai uno stato salvato che potrebbe disallinearsi.
    """
    return render_template('produzione_pp/gantt_generale.html', active='gantt_centri_costo')


@pp_bp.route('/api/gantt/tutti')
def api_gantt_tutti():
    """
    Tutti i centri con del carico, ciascuno con i propri segmenti — in
    UNA sola chiamata (la simulazione gira una volta sola, poi si
    riorganizza per centro) invece di una chiamata per centro dal
    frontend: per la vista unificata che li mostra tutti insieme, evita
    N chiamate di rete separate per N centri.
    """
    _risultati, segmenti_per_centro = calcola_avanzamento_commesse()
    centri = {c.id: c for c in CentroCostoWood.query.all()}
    risultato = []
    for centro_id, segmenti in segmenti_per_centro.items():
        centro = centri.get(centro_id)
        if not centro or not segmenti:
            continue
        cap = _capacita_giornaliera_ore(centro) or (DEFAULT_ORE_GIORNO * (centro.n_risorse_equivalenti or 1))
        risultato.append({
            'id': centro.id, 'nome': centro.nome,
            'capacita_ore_giorno': cap,
            'n_risorse_equivalenti': centro.n_risorse_equivalenti or 1,
            'segmenti': segmenti,
        })
    risultato.sort(key=lambda r: r['nome'])
    return jsonify(risultato)


@pp_bp.route('/api/gantt/centro/<int:centro_id>')
def api_gantt_centro(centro_id):
    """
    Segmenti di lavoro schedulati su QUESTO centro — stesso ordine di coda
    di Avanzamento Commesse (priorità, o posizione manuale se Angelo ha
    già trascinato qualcosa lì). Ogni segmento è già affiancato dal
    codice OP/commessa/cliente per etichettare la barra, e dalla bandiera
    di stato per colorarla per urgenza — mai per commessa: con centinaia
    di commesse un colore a testa diventerebbe indistinguibile, l'unico
    modo che scala è leggere il codice scritto sulla barra.
    """
    centro = CentroCostoWood.query.get_or_404(centro_id)
    _risultati, segmenti_per_centro = calcola_avanzamento_commesse()
    segmenti = segmenti_per_centro.get(centro_id, [])
    cap = _capacita_giornaliera_ore(centro)
    return jsonify({
        'centro': {'id': centro.id, 'nome': centro.nome,
                    'n_risorse_equivalenti': centro.n_risorse_equivalenti or 1,
                    'capacita_ore_giorno': cap or (DEFAULT_ORE_GIORNO * (centro.n_risorse_equivalenti or 1)),
                    'capacita_configurata': cap is not None},
        'segmenti': segmenti,
    })


def _calcola_controllo_scorta(codice_articolo, qta, escludi_op_id=None):
    """
    Giacenza/impegnato/disponibile/mancante per un codice+quantità, rispetto
    agli altri OP già aperti — usata sia alla creazione (escludi_op_id=None,
    l'OP non esiste ancora) sia alla modifica (escludi_op_id=l'OP stesso, per
    non farlo contare come "già impegnato" verso se stesso).
    Non solleva mai eccezioni: ritorna None se il calcolo fallisce, per non
    bloccare mai la creazione/modifica dell'OP.
    """
    try:
        giacenza_iniziale = {g.codice: g.quantita for g in GiacenzaWood.query.all()}
        giacenza_residua = _giacenza_residua_dopo_impegni(escludi_op_id=escludi_op_id)
        disponibile_prima = dict(giacenza_residua)
        righe_netting = {}
        _netta_e_esplodi_wood(codice_articolo, qta, giacenza_residua, righe_netting,
                              escludi_fabbisogno_per=codice_articolo,
                              op=(OrdineProduzione.query.get(escludi_op_id) if escludi_op_id else None))
        controllo_scorta = []
        for cod, r in righe_netting.items():
            giacenza_tot = giacenza_iniziale.get(cod, 0.0)
            disponibile = disponibile_prima.get(cod, 0.0)
            controllo_scorta.append({
                'codice': cod, 'giacenza': round(giacenza_tot, 3),
                'gia_impegnato': round(max(giacenza_tot - disponibile, 0), 3),
                'disponibile': round(max(disponibile, 0), 3),
                'fabbisogno_nuovo_op': round(r['fabbisogno'], 3),
                'mancante': round(r['mancante'], 3),
            })
        controllo_scorta.sort(key=lambda x: (-x['mancante'], x['codice']))
        return controllo_scorta
    except Exception:
        return None  # non deve mai bloccare la creazione/modifica dell'OP


@pp_bp.put('/api/ordini-produzione/<int:oid>')
def modifica(oid):
    o = OrdineProduzione.query.get_or_404(oid); d = request.get_json(silent=True) or {}
    if o.stato not in ('Creato', 'Rilasciato', 'In esecuzione', 'Tecnicamente completato'):
        return jsonify(ok=False, error='OP non modificabile nello stato corrente'), 409
    gia_avviato = o.stato in ('In esecuzione', 'Tecnicamente completato')
    try:
        # Il PRODOTTO (codice_articolo/asa) non si può più cambiare una
        # volta che la produzione è partita: materiale già scaricato,
        # consuntivi già registrati, tutto legato a QUEL codice — cambiarlo
        # ora corromperebbe la tracciabilità di cosa è stato davvero fatto.
        # La QUANTITÀ pianificata resta invece modificabile anche a
        # produzione avviata o già chiusa: un caso reale concreto — più
        # scarti del previsto ripareggiati producendo qualche pezzo in più
        # per non sprecare un residuo di barra (es. 240→241) — e va
        # riflesso sul pianificato originale, non lasciato come "241 su
        # 240" per sempre. Tutto il resto del programma (Necessari nella
        # Dichiarazione Produzione, Reintegro Scarti, saldi sul Totem Live,
        # avanzamento %, Analisi Costo) calcola SEMPRE dal vivo a partire
        # da questo numero — nessun valore duplicato o cache da
        # aggiornare a parte, cambia qui e cambia ovunque all'istante.
        campi_bloccati_se_avviato = {'codice_articolo', 'asa'}
        for k in ('codice_articolo', 'descrizione', 'cliente', 'asa'):
            if k in d:
                if gia_avviato and k in campi_bloccati_se_avviato:
                    continue  # ignorato silenziosamente, non un errore: il resto della modifica procede comunque
                setattr(o, k, str(d[k]).strip())
        if 'a_scorta' in d:
            nuovo = _bool(d['a_scorta'])
            if nuovo != bool(o.a_scorta):
                o.a_scorta = nuovo
                if nuovo and not (o.cliente or '').strip(): o.cliente = CLIENTE_A_SCORTA
                if not nuovo and (o.cliente or '').strip() == CLIENTE_A_SCORTA and 'cliente' not in d: o.cliente = ''
                _audit(o, 'A_SCORTA', 'Segnato come OP A SCORTA' if nuovo else 'Tolto il flag OP A SCORTA (ora per cliente)')
        if 'qta_pianificata' in d:
            o.qta_pianificata = _integer(d['qta_pianificata'], 'Quantità pianificata')
        if 'priorita' in d: o.priorita = _integer(d['priorita'], 'Priorità', 1)
        for k in ('data_inizio','data_prevista'):
            if k in d: setattr(o, k, _date(d[k]))
        o.cliente_commessa_esterna = ' / '.join(x for x in (o.cliente, o.commessa) if x)

        # Se il pianificato cambia con la produzione già avviata, lo stato
        # va ricalcolato da capo — stessa logica già usata per la
        # riapertura/storno: 'Tecnicamente completato' se il buono
        # raggiunge (di nuovo) il pianificato, altrimenti torna
        # 'In esecuzione' (es. pianificato alzato oltre quanto già fatto).
        if gia_avviato and 'qta_pianificata' in d:
            o.stato = 'Tecnicamente completato' if (o.qta_buona or 0) >= o.qta_pianificata else 'In esecuzione'

        _audit(o, 'MODIFICATO', 'Aggiornamento OP' + (' (a produzione avviata)' if gia_avviato else '')); db.session.commit()
        saldo = _saldo_materiale_op(o)
        controllo_scorta = _calcola_controllo_scorta(o.codice_articolo, saldo, escludi_op_id=o.id) if saldo > 0 else []
        return jsonify(ok=True, ordine=_ordine(o), controllo_scorta=controllo_scorta)
    except ValueError as exc: db.session.rollback(); return jsonify(ok=False, error=str(exc)), 400


@pp_bp.put('/api/ordini-produzione/codice/<codice>/bandiera-stato')
def api_bandiera_stato_op(codice):
    """
    Etichetta di stato manuale (Nuova Commessa/Urgente/Sospesa/In
    Lavorazione) sul Cruscotto KPI — modificabile SOLO da qui (la pagina
    principale /kpi di Angelo), mai dalla copia dello stesso Cruscotto
    mostrata nei monitor/totem dell'officina (kpi/embed.html), che la
    mostra ma non la può cambiare.
    """
    o = OrdineProduzione.query.filter_by(codice=codice.strip()).first_or_404()
    d = request.get_json(force=True)
    valore = d.get('bandiera_stato')
    if valore is not None and valore not in OrdineProduzione.BANDIERE_STATO_OP:
        return jsonify(ok=False, error=f'Valore non valido: {valore}'), 400
    o.bandiera_stato = valore or None
    _audit(o, 'BANDIERA_STATO', f'Impostata a: {valore or "(nessuna)"}')
    db.session.commit()
    return jsonify(ok=True, bandiera_stato=o.bandiera_stato)

@pp_bp.delete('/api/ordini-produzione/<int:oid>')
def elimina(oid):
    o = OrdineProduzione.query.get_or_404(oid)
    if o.stato not in ('Creato', 'Rilasciato'):
        return jsonify(ok=False, error='OP non eliminabile in questo stato (produzione già avviata/completata)'), 409
    if o.stato == 'Rilasciato' and (o.qta_buona or 0) > 0:
        return jsonify(ok=False, error='Impossibile eliminare: risultano già pezzi buoni consuntivati su questo OP'), 409
    codice = o.codice
    _audit(o, 'ELIMINATO', 'Eliminazione manuale da pagina Ordini Produzione')
    legame = LegameCostoStandardOrdineWood.query.get(codice)
    if legame:
        db.session.delete(legame)
    # Posizioni manuali (Avanzamento Commesse/KPI e code macchina): puntano all'OP con una chiave esterna.
    # Su Postgres bloccavano l'eliminazione con un 500 (Safari: "The string did not match the expected
    # pattern") per ogni commessa che Angelo aveva trascinato nel cruscotto KPI (26/10/2026, OP-2026-000090).
    SequenzaAvanzamentoKPI.query.filter_by(ordine_produzione_id=o.id).delete(synchronize_session=False)
    SequenzaMonitorMacchina.query.filter_by(ordine_produzione_id=o.id).delete(synchronize_session=False)
    db.session.delete(o)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return jsonify(ok=False, error='Impossibile eliminare: l\'ordine ha ancora sessioni di lavoro, foto o '
                                       'manodopera registrate. Usa «Chiudi forzato».'), 409
    return jsonify(ok=True, codice=codice)

@pp_bp.post('/api/ordini-produzione/<int:oid>/rilascia')
def rilascia(oid):
    o = OrdineProduzione.query.get_or_404(oid)
    if o.stato != 'Creato': return jsonify(ok=False, error='Solo un OP Creato può essere rilasciato'), 409
    o.stato, o.data_rilascio = 'Rilasciato', datetime.utcnow(); _audit(o, 'RILASCIATO', 'Rilascio manuale')

    # Aggancia l'OP alla versione di Costo Standard più recente disponibile per
    # il suo codice articolo — congelata da questo momento in poi: eventuali
    # ricalcoli successivi del costo standard NON la modificano più, per poter
    # calcolare le varianze rispetto a uno standard stabile. Se non esiste
    # ancora nessuna versione salvata, la calcola ora al volo (così ogni OP
    # rilasciato ha sempre un riferimento, anche se nessuno ha mai premuto
    # "Ricalcola e salva" a mano su quel prodotto).
    try:
        ultima = (CostoStandardVersioneWood.query.filter_by(codice=o.codice_articolo)
                  .order_by(CostoStandardVersioneWood.versione.desc()).first())
        if not ultima:
            _, ultima = _crea_versione_costo_standard(o.codice_articolo)
        legame = LegameCostoStandardOrdineWood.query.get(o.codice)
        if not legame:
            legame = LegameCostoStandardOrdineWood(op_code=o.codice)
            db.session.add(legame)
        legame.costo_standard_versione_id = ultima.id
        legame.agganciato_il = datetime.utcnow()
    except Exception:
        pass  # l'aggancio al costo standard non deve mai bloccare il rilascio dell'OP

    db.session.commit(); return jsonify(ok=True, ordine=_ordine(o))


@pp_bp.get('/ordini-produzione/situazione')
def pagina_ordini_situazione():
    return render_template('produzione_pp/situazione_cards.html', active='situazione_op')


def _riepilogo_ordini_lavoro_per_op(ordini, mappa_distinta):
    """
    Versione LEGGERA e a query BATCH di _lista_lavoro_op, usata SOLO per il
    riepilogo 'Ordini di Lavoro emessi' nelle card della pagina Situazione
    OP — serve solo totale_pz/pz_effettuati/residuo_pz per (OP, centro),
    senza il dettaglio riga-per-riga (parametri macchina, materiale,
    giacenza) che serve solo quando si apre/stampa la vera Lista di Lavoro
    (quello resta _lista_lavoro_op, chiamata lì UNA volta per OP+centro).

    BUG REALE TROVATO E CORRETTO: prima si chiamava _lista_lavoro_op() qui
    dentro un doppio ciclo (per ogni OP aperto, per ogni centro coinvolto)
    — e _lista_lavoro_op fa internamente una query per OGNI componente
    (verifica ciclo, distinta base, pezzi fatti...). Con 30 OP aperti e
    pochi componenti ciascuno si arriva già a ~700 query SQL per un solo
    caricamento pagina — su Postgres remoto (Railway, non SQLite locale)
    questo supera facilmente il timeout, e il browser lo vede identico a
    un errore di rete. Qui sotto le stesse informazioni si ottengono con
    un pugno di query totali, sempre lo stesso numero indipendentemente da
    quanti OP sono aperti.
    """
    risultato = {}
    componenti_per_op = {o.id: _esplodi_componenti_op(o, mappa_distinta=mappa_distinta) for o in ordini}
    tutti_i_codici = {n['codice'] for nodi in componenti_per_op.values() for n in nodi}

    fasi_per_codice = {}
    if tutti_i_codici:
        for c in CicloLavoroWood.query.filter(CicloLavoroWood.codice.in_(tutti_i_codici)).all():
            fasi_per_codice.setdefault(c.codice, set()).add(c.centro_costo_id)
    centri_per_id = {c.id: c for c in CentroCostoWood.query.all()}

    # BUG REALE TROVATO E CORRETTO: fatti_map raggruppava per fase ESATTA
    # (fase.strip().lower()), poi la si cercava con centro.nome.strip().lower()
    # — un'uguaglianza esatta, non il confronto TOLLERANTE
    # (_fasi_corrispondono) già usato per far avanzare qta_buona dell'OP.
    # MasterWork manda in 'fase' un testo discorsivo per articolo (es.
    # 'Saldatura Frontale c/Assemblaggio'), non il nome esatto del Centro
    # di Costo qui ('Saldatura') — quella dichiarazione avanzava
    # CORRETTAMENTE qta_buona, ma qui veniva ignorata dal conteggio
    # 'pz_effettuati': le card di Situazione OP e la pagina Liste di
    # Lavoro mostravano un residuo più alto del vero (i pezzi dichiarati
    # via MasterWork con una fase discorsiva sparivano dal conteggio).
    eventi_grezzi = {}   # (op_code, componente) -> [(fase, pezzi_buoni), ...]
    op_codes = [o.codice for o in ordini]
    if op_codes:
        # Solo eventi GIÀ APPROVATI — da quando esiste lo stand-by delle
        # dichiarazioni MasterWork (vedi _registra_evento_consuntivo), una
        # dichiarazione non ancora approvata non ha mosso nulla di
        # ufficiale: contarla qui gonfierebbe "pz_effettuati" oltre
        # qta_buona (l'unico dato realmente aggiornato dall'approvazione),
        # disallineando questa vista da quella basata su qta_buona (es. il
        # Kanban) — stesso identico bug appena trovato e corretto nella
        # Dichiarazione di Produzione.
        for op_code, fase, componente, tot in (db.session.query(
                EventoConsuntivoPP.op_code, EventoConsuntivoPP.fase, EventoConsuntivoPP.componente,
                db.func.sum(EventoConsuntivoPP.pezzi_buoni))
                .filter(EventoConsuntivoPP.op_code.in_(op_codes),
                        EventoConsuntivoPP.approvato_direzione == True)  # noqa: E712
                .group_by(EventoConsuntivoPP.op_code, EventoConsuntivoPP.fase, EventoConsuntivoPP.componente).all()):
            eventi_grezzi.setdefault((op_code, componente), []).append((fase, tot or 0))

    def _pezzi_fatti_tolleranti(op_code, componente, nome_centro):
        return sum(tot for fase, tot in eventi_grezzi.get((op_code, componente), [])
                   if _fasi_corrispondono(nome_centro, fase))

    # BUG REALE TROVATO E CORRETTO (stesso bug appena trovato in
    # _lista_lavoro_op — la stampa dell'Ordine di Lavoro — qui nella
    # sorella 'leggera' usata da Situazione OP/Liste di Lavoro): il
    # residuo non teneva conto di quanto di un componente (specialmente
    # un SEMILAVORATO) fosse già disponibile a magazzino. Esempio reale:
    # P60120SA pianificato 60, il suo semilavorato PP60120 ha già 60
    # pezzi in giacenza (tagliati in precedenza) — la card mostrava
    # ancora 60 da fare alla Segatrice, quando in realtà quella fase è
    # già coperta e non dovrebbe comparire.
    # _residuo_giacenza_progressivo(op_aperti=None) — NON i possibili
    # 'ordini' passati a questa funzione (a volte più ampi di
    # STATI_CHE_IMPEGNANO, es. include anche 'Creato' per le Liste di
    # Lavoro) — usa sempre la stessa definizione CANONICA di impegno già
    # in vigore ovunque nell'app, indipendente da cosa il chiamante
    # specifico sta iterando qui per la vista.
    residuo_per_op_id, residuo_finale = _residuo_giacenza_progressivo(mappa=mappa_distinta)
    # "WIP Station" (richiesta Mauri, 03/10/2026) — vedi stesso uso in
    # _lista_lavoro_op: nessun comportamento cambia per i codici senza
    # suddivisione per fase.
    wip_per_codice = _wip_fase_per_codice(tutti_i_codici)
    # Credito "da valle" e regola del prodotto finito: STESSO calcolo del Monitor Live
    # (_righe_macchina) e dell'Ordine di Lavoro stampato (_lista_lavoro_op). Senza, la lista
    # "Ordini di lavoro da stampare" teneva aperto un OP gia' evaso (pezzi avanzati a valle
    # o gia' coperti) che sul Monitor Live Segatrice non compariva piu' (segnalato da Mauri,
    # 26/10/2026, commessa 26100077 / OP-2026-000077 PINX110 / CUT/052).
    figli_a_padri = _figli_a_padri_da_mappa(mappa_distinta)
    fatti_totali_per_componente = _fatti_totali_per_componente(op_codes)
    giacenza_negativa = {g.codice for g in GiacenzaWood.query.filter(GiacenzaWood.codice.in_(tutti_i_codici)).all()
                         if (g.quantita or 0) < 0} if tutti_i_codici else set()

    for o in ordini:
        # Un OP che non impegna nulla (es. ancora 'Creato', non
        # rilasciato) non compare in residuo_per_op_id — per lui il
        # residuo coincide con quello finale (dopo aver servito tutti
        # quelli che impegnano davvero), come da contratto di
        # _residuo_giacenza_progressivo.
        residuo_giacenza_op = residuo_per_op_id.get(o.id, residuo_finale)
        per_centro = {}
        codici_di_questo_op = {n['codice'] for n in componenti_per_op[o.id]}
        moltiplicatori_op = {n['codice']: n['moltiplicatore'] for n in componenti_per_op[o.id]}
        for n in componenti_per_op[o.id]:
            codice_comp = n['codice']
            centro_ids = fasi_per_codice.get(codice_comp)
            if not centro_ids:
                continue
            nr_pz_da_fare = round((o.qta_pianificata or 0) * n['moltiplicatore'])
            componente_param = None if codice_comp == o.codice_articolo else codice_comp
            for centro_id in centro_ids:
                centro = centri_per_id.get(centro_id)
                if not centro:
                    continue
                pezzi_fatti = _pezzi_fatti_tolleranti(o.codice, componente_param, centro.nome)
                acc = per_centro.setdefault(centro_id, {
                    'centro_id': centro_id, 'centro_nome': centro.nome,
                    'totale_pz': 0, 'pz_effettuati': 0,
                })
                acc['totale_pz'] += nr_pz_da_fare
                # La giacenza già disponibile del componente vale come
                # 'già fatto' ai fini del residuo — non serve rifare un
                # lavoro il cui risultato è già pronto a magazzino.
                gia_disponibile = max(residuo_giacenza_op.get(codice_comp, 0), 0)
                # La giacenza del PRODOTTO FINITO dell'OP non scala mai quell'OP (regola 12/10/2026).
                if codice_comp == o.codice_articolo:
                    gia_disponibile = 0
                gia_disponibile = _gia_disponibile_per_fase(codice_comp, centro_id, gia_disponibile, wip_per_codice)
                credito_da_valle = _credito_da_valle(o, codice_comp, codici_di_questo_op, figli_a_padri,
                                                      fatti_totali_per_componente, moltiplicatori=moltiplicatori_op,
                                                      giacenza_disponibile=residuo_giacenza_op)
                if codice_comp in giacenza_negativa:      # decisione di Angelo 07/10/2026: la riga resta aperta
                    credito_da_valle = 0
                saldo_prima = max(nr_pz_da_fare - pezzi_fatti, 0)
                coperto = min(saldo_prima, round(max(gia_disponibile + credito_da_valle - pezzi_fatti, 0)))
                acc['pz_effettuati'] += nr_pz_da_fare - max(saldo_prima - coperto, 0)
        for v in per_centro.values():
            v['residuo_pz'] = max(v['totale_pz'] - v['pz_effettuati'], 0)
        risultato[o.id] = list(per_centro.values())
    return risultato


@pp_bp.route('/api/ordini-produzione/riepilogo_disponibilita')
def api_ordini_riepilogo_disponibilita():
    """
    Sintesi disponibilità materiali per OGNI Ordine di Produzione ancora
    aperto (tutti tranne 'Chiuso CO') — alimenta le card della pagina
    Ordini di Produzione: dice se è tutto disponibile o quanti componenti
    mancano, senza il dettaglio completo (quello è nel popup, vedi
    /api/ordini-produzione/<codice>/situazione_completa).
    Ogni ordine è valutato ESCLUDENDO se stesso dagli "impegni già presi",
    coerente con /api/fabbisogno_disponibilita.
    """
    ordini = (OrdineProduzione.query.filter(OrdineProduzione.stato != 'Chiuso CO')
              .order_by(*_ordine_impegno()).all())
    oggi = datetime.utcnow().date()
    # Un solo giro per sapere quali codici_articolo hanno ALMENO una fase di
    # Ciclo di Lavoro impostata — alimenta il flag diagnostico ha_ciclo_lavoro.
    codici_articolo_op = {o.codice_articolo for o in ordini}
    codici_con_ciclo = {c for c, in db.session.query(CicloLavoroWood.codice)
                         .filter(CicloLavoroWood.codice.in_(codici_articolo_op)).distinct().all()} if codici_articolo_op else set()
    risultato = []
    mancanti_per_ordine = []
    tutti_codici_mancanti = set()
    mappa_distinta = _carica_mappa_distinta_base_wood()
    residuo_per_op, residuo_finale = _residuo_giacenza_progressivo(mappa=mappa_distinta)
    for o in ordini:
        saldo = _saldo_materiale_op(o)
        righe = {}
        if saldo > 0:
            giacenza_residua = dict(residuo_per_op.get(o.id, residuo_finale))
            _netta_e_esplodi_wood(o.codice_articolo, saldo, giacenza_residua, righe, mappa=mappa_distinta,
                                  escludi_fabbisogno_per=o.codice_articolo, op=o)
        mancanti = [codice for codice, r in righe.items() if r['mancante'] > 0]
        mancanti_per_ordine.append(mancanti)
        tutti_codici_mancanti.update(mancanti)
        risultato.append({
            'id': o.id, 'codice': o.codice, 'codice_articolo': o.codice_articolo,
            'descrizione': o.descrizione, 'cliente': o.cliente, 'commessa': o.commessa,
            'stato': o.stato, 'priorita': o.priorita,
            'qta_pianificata': o.qta_pianificata, 'qta_buona': o.qta_buona, 'qta_scarto': o.qta_scarto,
            'asa': o.asa,
            'data_inizio': o.data_inizio.isoformat() if o.data_inizio else None,
            'data_prevista': o.data_prevista.isoformat() if o.data_prevista else None,
            'n_componenti_mancanti': len(mancanti),
            'n_componenti_totali': len(righe),
            'scaduto': bool(o.data_prevista and o.data_prevista < oggi and o.stato != 'Tecnicamente completato'),
            'ha_ciclo_lavoro': o.codice_articolo in codici_con_ciclo,
        })

    # Solo i codici REALMENTE acquistabili contano per lo stato materiale di
    # un OP — un semilavorato (o il prodotto finito stesso) non si "ordina"
    # a un fornitore, quindi non deve mai far scattare DA_ORDINARE anche se
    # tecnicamente "manca" (perché non ancora prodotto).
    tutti_i_codici_coinvolti = tutti_codici_mancanti | {o.codice_articolo for o in ordini}
    tipo_per_codice = {a.codice: a.tipo_approvvigionamento for a in
                        ArticoloApprovvigionamento.query.filter(ArticoloApprovvigionamento.codice.in_(tutti_i_codici_coinvolti)).all()
                        } if tutti_i_codici_coinvolti else {}
    TIPI_ACQUISTABILI = ('LASERATO', 'COMPONENTE_ACQUISTO', 'MATERIA_PRIMA_FORNITORE')

    # Stato di acquisto per ogni codice mancante — scala a 4 livelli (dal
    # peggiore al migliore): DA_ORDINARE (nessun ordine) → ORDINATO (ordine
    # aperto non confermato) → ORDINI_CONFERMATI (confermato dal fornitore,
    # ma non ancora imminente) → IN_ARRIVO (confermato E la consegna prevista
    # è entro 48 ore da adesso). Con più ordini aperti sullo stesso codice, si
    # prende il migliore raggiunto (semplificazione: non verifica che la
    # quantità confermata basti da sola a coprire tutto il mancante).
    stato_per_codice = {}
    if tutti_codici_mancanti:
        adesso = datetime.utcnow()
        righe_oa = (RigaOrdineAcquistoWood.query.join(OrdineAcquistoWood)
                    .filter(RigaOrdineAcquistoWood.codice.in_(tutti_codici_mancanti),
                            OrdineAcquistoWood.stato_label != 'ORDINE_RICEVUTO').all())
        SEVERITA = {'DA_ORDINARE': 4, 'ORDINATO': 3, 'ORDINI_CONFERMATI': 2, 'IN_ARRIVO': 1}
        for r_oa in righe_oa:
            if (r_oa.qta_originale or 0) <= (r_oa.qta_ricevuta or 0):
                continue
            ordine_oa = r_oa.ordine
            if not ordine_oa.confermato:
                stato_riga = 'ORDINATO'
            elif ordine_oa.data_consegna and (ordine_oa.data_consegna - adesso.date()).days <= 2:
                stato_riga = 'IN_ARRIVO'
            else:
                stato_riga = 'ORDINI_CONFERMATI'
            attuale = stato_per_codice.get(r_oa.codice)
            if attuale is None or SEVERITA[stato_riga] < SEVERITA[attuale]:
                stato_per_codice[r_oa.codice] = stato_riga

    SEVERITA = {'DA_ORDINARE': 4, 'ORDINATO': 3, 'ORDINI_CONFERMATI': 2, 'IN_ARRIVO': 1}
    for riga, mancanti in zip(risultato, mancanti_per_ordine):
        mancanti_acquistabili = [c for c in mancanti if tipo_per_codice.get(c) in TIPI_ACQUISTABILI]
        if not mancanti_acquistabili:
            riga['materiale_stato'] = 'PRODUCIBILE'
        else:
            peggiore = max((SEVERITA[stato_per_codice.get(c, 'DA_ORDINARE')] for c in mancanti_acquistabili), default=4)
            riga['materiale_stato'] = {v: k for k, v in SEVERITA.items()}[peggiore]
        riga['tutto_disponibile'] = (riga['materiale_stato'] == 'PRODUCIBILE')
        # "In esecuzione" è un flag INDIPENDENTE dal materiale: appena parte
        # anche un solo Ordine di Lavoro agli operai, resta vero a prescindere
        # da quanto ancora manca da ordinare — i due stati convivono in card.
        riga['in_esecuzione'] = riga['stato'] in ('In esecuzione', 'Tecnicamente completato')

    # Riepilogo Ordini di Lavoro emessi (per centro di costo) — avanzamento
    # pezzi e link diretto alla stampa, per la card principale. Non assegna
    # mai un numero di lista solo perché la card viene visualizzata: il
    # numero nasce solo quando l'Ordine di Lavoro viene davvero aperto/stampato.
    ordini_lavoro_per_op = _riepilogo_ordini_lavoro_per_op(ordini, mappa_distinta)
    for riga in risultato:
        riga['ordini_lavoro'] = ordini_lavoro_per_op.get(riga['id'], [])

    return jsonify(risultato)


@pp_bp.route('/api/ordini-produzione/<codice>/situazione_completa')
def api_ordine_situazione_completa(codice):
    """
    Dettaglio per il popup di una card: distinta base ESPLOSA multilivello
    (stessa gerarchia mostrata in Magazzino/Costo Standard) annotata con
    disponibilità (giacenza/impegnato/mancante) per ogni nodo, e — per ogni
    componente mancante — gli Ordini di Acquisto aperti che lo contengono
    (fornitore, numero ordine, data di consegna, quanto ne arriva).
    """
    o = OrdineProduzione.query.filter_by(codice=codice).first()
    if not o:
        return jsonify(ok=False, error='Ordine di produzione non trovato'), 404

    saldo = _saldo_materiale_op(o)
    righe_disponibilita = {}
    if saldo > 0:
        giacenza_residua = _giacenza_residua_dopo_impegni(escludi_op_id=o.id)
        _netta_e_esplodi_wood(o.codice_articolo, saldo, giacenza_residua, righe_disponibilita,
                              escludi_fabbisogno_per=o.codice_articolo, op=o)

    albero = _esplodi_bom_wood(o.codice_articolo, qta=saldo if saldo > 0 else 1.0)

    GRAVITA = {'DA_ORDINARE': 3, 'ORDINATO': 2, 'CONFERMATO': 1}   # più alto = più bloccante
    STATO_DA_GRAVITA = {3: 'DA_ORDINARE', 2: 'ORDINATO', 1: 'CONFERMATO'}

    def _stato_da_ordini_aperti(righe_oa_coprono):
        if not righe_oa_coprono:
            return 'DA_ORDINARE'
        if any(r_oa.ordine.confermato for r_oa in righe_oa_coprono):
            return 'CONFERMATO'
        return 'ORDINATO'

    def _annota_disponibilita(nodi):
        """Ritorna la gravità peggiore (0 = tutto ok) tra questi nodi e i loro discendenti, per farla risalire al nodo padre."""
        peggiore = 0
        for n in nodi:
            r = righe_disponibilita.get(n['codice'])
            if r:
                n['disponibile'] = round(max(r['fabbisogno'] - r['mancante'], 0), 3)
                n['mancante'] = round(r['mancante'], 3)
                n['fabbisogno'] = round(r['fabbisogno'], 3)
            else:
                n['disponibile'] = n['quantita_totale']; n['mancante'] = 0; n['fabbisogno'] = n['quantita_totale']

            approvv = ArticoloApprovvigionamento.query.filter_by(codice=n['codice']).first()
            tipo = approvv.tipo_approvvigionamento if approvv else 'DA_CLASSIFICARE'
            acquistabile = tipo in ('LASERATO', 'COMPONENTE_ACQUISTO', 'MATERIA_PRIMA_FORNITORE')

            n['ordini_acquisto'] = []
            righe_oa_coprono = []
            if n['mancante'] > 0:
                righe_oa = (RigaOrdineAcquistoWood.query.join(OrdineAcquistoWood)
                            .filter(RigaOrdineAcquistoWood.codice == n['codice'],
                                    OrdineAcquistoWood.stato_label != 'ORDINE_RICEVUTO').all())
                righe_oa_coprono = [r_oa for r_oa in righe_oa if (r_oa.qta_originale or 0) > (r_oa.qta_ricevuta or 0)]
                n['ordini_acquisto'] = [{
                    'ordine_n': r_oa.ordine.ordine_n, 'fornitore': r_oa.ordine.fornitore,
                    'stato_label': r_oa.ordine.stato_label, 'confermato': r_oa.ordine.confermato,
                    'data_consegna': r_oa.ordine.data_consegna.isoformat() if r_oa.ordine.data_consegna else None,
                    'qta_in_arrivo': round((r_oa.qta_originale or 0) - (r_oa.qta_ricevuta or 0), 3),
                } for r_oa in righe_oa_coprono]

            gravita_figli = _annota_disponibilita(n.get('figli', []))

            if acquistabile:
                # Materia prima / laserato / componente d'acquisto: la SUA
                # gravità è la propria (mai ereditata dai figli — non ne ha).
                n['stato'] = _stato_da_ordini_aperti(righe_oa_coprono) if n['mancante'] > 0 else 'DISPONIBILE'
                gravita_nodo = GRAVITA.get(n['stato'], 0)
            else:
                # Semilavorato: MAI "da ordinare" per se stesso — non si
                # acquista, si produce. Il suo stato dipende SOLO da cosa
                # manca ancora, in profondità, tra i materiali acquistabili
                # che lo compongono: se sono tutti pronti è "PRODUCIBILE"
                # (si può lavorare ADESSO), altrimenti eredita il blocco più
                # grave tra i suoi discendenti acquistabili.
                if n['mancante'] <= 0:
                    n['stato'] = 'DISPONIBILE'
                    gravita_nodo = 0
                elif gravita_figli == 0:
                    n['stato'] = 'PRODUCIBILE'
                    gravita_nodo = 0
                else:
                    n['stato'] = STATO_DA_GRAVITA[gravita_figli]
                    gravita_nodo = gravita_figli

            peggiore = max(peggiore, gravita_nodo)
        return peggiore
    gravita_massima = _annota_disponibilita(albero)

    return jsonify(ok=True, codice=o.codice, codice_articolo=o.codice_articolo, descrizione=o.descrizione,
                   cliente=o.cliente, commessa=o.commessa, stato=o.stato, priorita=o.priorita,
                   qta_pianificata=o.qta_pianificata, qta_buona=o.qta_buona, qta_scarto=o.qta_scarto,
                   tutto_disponibile=(gravita_massima == 0), componenti=albero)


@pp_bp.route('/api/ordini-produzione/<codice>/dettaglio_per_categoria')
def api_ordine_dettaglio_per_categoria(codice):
    """
    Spacca TUTTI i componenti di un OP (mancanti o già coperti a scorta) nelle
    4 categorie operative, col quadro completo di ognuno — non solo quelli
    mancanti: anche un componente pienamente disponibile va mostrato, con
    quanto serve/quanto c'è/quanto è impegnato da altri OP, non solo "manca 0".
    1) Ordini ai Reparti — semilavorati interni (non classificati come
       acquisto/materia prima/laserato), con il/i reparto/i del loro Ciclo
       di Lavoro, per le liste taglio/piega/ecc.
    2) Laserati
    3) Componenti di Acquisto — "componenti esterni" (rosette, minuteria...)
    4) Materie Prime — tubi, barre di ferro, ecc.
    Quantità già aggregate per codice (stesso codice in più punti della
    distinta conta una volta sola, sommato) — stessa base dati di
    situazione_completa, così i due popup restano sempre coerenti tra loro.
    """
    o = OrdineProduzione.query.filter_by(codice=codice).first()
    if not o:
        return jsonify(ok=False, error='Ordine di produzione non trovato'), 404

    saldo = _saldo_materiale_op(o)
    righe_disponibilita = {}
    if saldo > 0:
        giacenza_iniziale = {g.codice: g.quantita for g in GiacenzaWood.query.all()}
        giacenza_residua = _giacenza_residua_dopo_impegni(escludi_op_id=o.id)
        disponibile_prima = dict(giacenza_residua)
        _netta_e_esplodi_wood(o.codice_articolo, saldo, giacenza_residua, righe_disponibilita,
                              escludi_fabbisogno_per=o.codice_articolo, op=o)
    else:
        giacenza_iniziale, disponibile_prima = {}, {}

    reparti, laserati, acquisto, materie_prime = [], [], [], []
    for cod, r in righe_disponibilita.items():
        approvv = ArticoloApprovvigionamento.query.filter_by(codice=cod).first()
        tipo = approvv.tipo_approvvigionamento if approvv else 'DA_CLASSIFICARE'

        # Unità di misura: nessun campo dedicato nella distinta base — recupero
        # quella dell'ultimo Ordine di Acquisto registrato per questo codice
        # (se non è mai stato ordinato, resta sconosciuta: mai inventata).
        ultima_riga_oa_um = (RigaOrdineAcquistoWood.query.filter_by(codice=cod)
                             .join(OrdineAcquistoWood)
                             .order_by(OrdineAcquistoWood.caricato_il.desc()).first())
        unita_misura = (ultima_riga_oa_um.unita_misura or '') if ultima_riga_oa_um else ''

        righe_oa = (RigaOrdineAcquistoWood.query.join(OrdineAcquistoWood)
                    .filter(RigaOrdineAcquistoWood.codice == cod,
                            OrdineAcquistoWood.stato_label != 'ORDINE_RICEVUTO').all())
        ordini_acquisto = [{
            'ordine_n': r_oa.ordine.ordine_n, 'fornitore': r_oa.ordine.fornitore,
            'stato_label': r_oa.ordine.stato_label,
            'data_consegna': r_oa.ordine.data_consegna.isoformat() if r_oa.ordine.data_consegna else None,
            'qta_in_arrivo': round((r_oa.qta_originale or 0) - (r_oa.qta_ricevuta or 0), 3),
        } for r_oa in righe_oa if (r_oa.qta_originale or 0) > (r_oa.qta_ricevuta or 0)]

        giacenza_tot = giacenza_iniziale.get(cod, 0.0)
        disponibile = disponibile_prima.get(cod, 0.0)
        base = {
            'codice': cod, 'unita_misura': unita_misura, 'ordini_acquisto': ordini_acquisto,
            'giacenza': round(giacenza_tot, 3),
            'gia_impegnato': round(max(giacenza_tot - disponibile, 0), 3),
            'disponibile': round(max(disponibile, 0), 3),
            'fabbisogno': round(r['fabbisogno'], 3),
            'mancante': round(r['mancante'], 3),
        }

        if tipo == 'LASERATO':
            laserati.append(base)
        elif tipo == 'COMPONENTE_ACQUISTO':
            acquisto.append(base)
        elif tipo == 'MATERIA_PRIMA_FORNITORE':
            materie_prime.append(base)
        else:
            fasi = (CicloLavoroWood.query.filter_by(codice=cod)
                    .order_by(CicloLavoroWood.sequenza).all())
            base['reparti'] = [{'sequenza': f.sequenza, 'nome': f.centro_costo.nome}
                               for f in fasi if f.centro_costo]
            base['ciclo_configurato'] = len(base['reparti']) > 0
            # Questi codici sono semilavorati che PRODUCIAMO internamente,
            # mai comprati da un fornitore: 'ordini_acquisto' qui non ha
            # senso (resta sempre vuoto) e faceva apparire "Non ancora
            # ordinato" anche quando l'Ordine di Lavoro interno era già
            # stato emesso/avviato al centro di costo. Lo stato va invece
            # letto dagli Ordini di Lavoro interni (stessa fonte dati della
            # dashboard "ORDINI DI LAVORO"): un Numero di Lista assegnato
            # per OP+centro, o pezzi già dichiarati su questo componente,
            # significano "avviato in produzione interna".
            base['ordini_acquisto'] = []
            centri_ids = [f.centro_costo_id for f in fasi]
            base['lista_lavoro_emessa'] = bool(
                centri_ids and NumeroListaLavoroWood.query.filter(
                    NumeroListaLavoroWood.op_code == o.codice,
                    NumeroListaLavoroWood.centro_costo_id.in_(centri_ids)).first())
            componente_param = None if cod == o.codice_articolo else cod
            # Solo eventi APPROVATI — stessa correzione applicata ovunque
            # in questo file per lo stand-by delle dichiarazioni MasterWork.
            base['pezzi_fatti'] = int((db.session.query(db.func.sum(EventoConsuntivoPP.pezzi_buoni))
                                       .filter(EventoConsuntivoPP.op_code == o.codice,
                                               EventoConsuntivoPP.approvato_direzione == True,  # noqa: E712
                                               EventoConsuntivoPP.componente == componente_param if componente_param
                                               else EventoConsuntivoPP.componente.is_(None))
                                       .scalar()) or 0)
            base['avviato_produzione_interna'] = base['lista_lavoro_emessa'] or base['pezzi_fatti'] > 0
            reparti.append(base)

    for lista in (reparti, laserati, acquisto, materie_prime):
        lista.sort(key=lambda x: x['codice'])

    return jsonify(ok=True, codice=o.codice, ordini_reparti=reparti, laserati=laserati,
                   componenti_acquisto=acquisto, materie_prime=materie_prime)


@pp_bp.post('/api/ordini-produzione/<int:oid>/chiudi-co')
def chiudi_co(oid):
    o = OrdineProduzione.query.get_or_404(oid)
    if o.stato != 'Tecnicamente completato': return jsonify(ok=False, error='Chiusura CO possibile solo dopo completamento tecnico'), 409
    o.stato, o.data_chiusura_co = 'Chiuso CO', datetime.utcnow(); _audit(o, 'CHIUSO_CO', 'Chiusura CO manuale')
    db.session.commit(); return jsonify(ok=True, ordine=_ordine(o))

@pp_bp.post('/api/ordini-produzione/<int:oid>/chiudi-forzato')
def chiudi_forzato(oid):
    """
    Chiude un OP che non arriverà mai a completamento tecnico (qta_buona
    resterà sempre sotto qta_pianificata — es. 1496 di 1500, gli ultimi 4
    non verranno mai fatti) — quello che 'Chiudi CO' normale non permette,
    dato che richiede esplicitamente lo stato 'Tecnicamente completato'.
    Va bene sia per OP senza nessun movimento (l'alternativa più pulita
    resta comunque l'Eliminazione, che qui non tocchiamo) sia — soprattutto
    — per OP con dichiarazioni/movimenti già registrati, che quindi non
    sono più eliminabili: qui la storia resta intatta, cambia solo lo stato.

    Cosa succede al residuo (i 4 pezzi mai fatti) una volta chiuso:
    - L'OP esce da STATI_CHE_IMPEGNANO (Rilasciato/In esecuzione/Tecnicamente
      completato) appena passa a 'Chiuso CO': il fabbisogno lordo che
      teneva impegnata la materia prima per quei 4 pezzi (vedi Impegnato
      OP in Magazzino) si libera in automatico al prossimo ricalcolo —
      nessuna azione separata necessaria.
    - NON genera da sola nessuna Varianza Materiali: quella (Analisi Costo
      → Dettaglio varianza materiali) è già calcolata automaticamente dai
      movimenti di scarico REALMENTE avvenuti confrontati con lo standard
      per qta_buona — se la materia prima per quei 4 pezzi non è mai stata
      scaricata (solo impegnata, mai consumata), non c'è nessuna varianza
      da registrare: il materiale resta fisicamente a magazzino, libero.
      Se invece era già stata scaricata (es. tagliata e poi scartata), la
      varianza risulta GIÀ visibile in Analisi Costo prima ancora di
      chiudere qui — chiudere l'OP non cambia quel calcolo.
    """
    o = OrdineProduzione.query.get_or_404(oid)
    if o.stato not in ('Rilasciato', 'In esecuzione'):
        return jsonify(ok=False, error='Chiusura forzata possibile solo da Rilasciato o In esecuzione'), 409
    d = request.get_json(silent=True) or {}
    residuo = max((o.qta_pianificata or 0) - (o.qta_buona or 0), 0)
    nota = (d.get('nota') or '').strip()
    o.stato, o.data_chiusura_co = 'Chiuso CO', datetime.utcnow()
    _audit(o, 'CHIUSO_CO_FORZATO',
           f'Chiusura forzata: {o.qta_buona}/{o.qta_pianificata} realizzati, {residuo} pezzi mai completati.'
           + (f' Nota: {nota}' if nota else ''))
    db.session.commit()
    return jsonify(ok=True, ordine=_ordine(o), residuo_non_completato=residuo)

@pp_bp.post('/api/ordini-produzione/<int:oid>/riapri')
def riapri(oid):
    """
    Riapre un OP 'Chiuso CO' (sia da chiusura forzata che da chiusura
    normale dopo completamento tecnico) — reversibile in entrambi i casi,
    non solo per la forzata: una chiusura fatta per errore va sempre
    corretta allo stesso modo. Lo stato in cui torna non è fisso: viene
    ricalcolato da quanto è stato REALMENTE prodotto finora (qta_buona vs
    qta_pianificata), esattamente come se non fosse mai stato chiuso —
    'Tecnicamente completato' se la quantità pianificata è già raggiunta,
    altrimenti 'In esecuzione' (o 'Rilasciato' se non è ancora partita
    nessuna dichiarazione). Rientrando in uno stato che impegna materiale,
    l'Impegnato OP in Magazzino torna a contarlo al prossimo ricalcolo —
    stesso motivo per cui la chiusura lo liberava.
    """
    o = OrdineProduzione.query.get_or_404(oid)
    if o.stato != 'Chiuso CO':
        return jsonify(ok=False, error="Riapertura possibile solo da uno stato 'Chiuso CO'"), 409
    if (o.qta_pianificata or 0) > 0 and (o.qta_buona or 0) >= o.qta_pianificata:
        nuovo_stato = 'Tecnicamente completato'
    elif (o.qta_buona or 0) > 0:
        nuovo_stato = 'In esecuzione'
    else:
        nuovo_stato = 'Rilasciato'
    o.stato, o.data_chiusura_co = nuovo_stato, None
    _audit(o, 'RIAPERTO', f"OP riaperto da 'Chiuso CO' — stato ricalcolato a '{nuovo_stato}'")
    db.session.commit()
    return jsonify(ok=True, ordine=_ordine(o))

@pp_bp.get('/api/pp/orders')
def api_ordini_attivi():
    auth = _api_auth()
    if auth: return auth
    rows = OrdineProduzione.query.filter(OrdineProduzione.stato.in_(['Rilasciato','In esecuzione'])).all()
    rows = [o for o in rows if _is_carpenteria(o.asa)]
    return jsonify(orders=[_ordine(o) for o in sorted(rows, key=lambda o: (o.data_prevista is None, o.data_prevista, o.priorita, o.codice))])

def _fasi_corrispondono(nome_centro, fase_nome):
    """
    Confronto fase↔centro di costo TOLLERANTE, non un'uguaglianza esatta —
    BUG REALE VERIFICATO IN PRODUZIONE che questa funzione esiste per
    correggere: MasterWork manda in 'descrizione_fase' un testo libero
    configurato per articolo (es. 'Saldatura Frontale c/Assemblaggio'),
    non necessariamente identico al nome del Centro di Costo qui in
    IronProduction ('Saldatura') — MasterWork stesso riconosce la
    saldatura per parola chiave ('saldatura' in descrizione_fase.lower()),
    non per uguaglianza esatta, quindi un confronto esatto qui era
    strutturalmente incompatibile: l'evento veniva registrato (Grezzo IW
    lo vede, perché quel calcolo filtra sempre e solo su fase='saldatura'
    esatto — un caso a parte), ma _e_prima_fase_del_ciclo/
    _e_ultima_fase_del_ciclo restituivano sempre False per un nome più
    lungo di quello configurato, quindi l'Ordine di Produzione non
    avanzava mai (quota buona/stato), pur avendo scaricato materiale e
    registrato tutto il resto correttamente.
    """
    a, b = (nome_centro or '').strip().lower(), (fase_nome or '').strip().lower()
    if not a or not b:
        return False
    return a == b or a in b or b in a


def _figli_a_padri_da_mappa(mappa_distinta):
    """Mappa INVERSA della distinta base (figlio -> insieme dei suoi padri
    diretti). Estratta da dentro 'api_dichiarazione_op_aperti' (dove restava
    una closure locale) per poterla riusare anche altrove (vedi
    _credito_da_valle sotto e il suo uso in blueprints/monitor/routes.py)."""
    figli_a_padri = {}
    for padre, righe in mappa_distinta.items():
        for r in righe:
            figli_a_padri.setdefault(r.codice_figlio, set()).add(padre)
    return figli_a_padri


def _antenati_nella_catena_op(codice_comp, codici_di_questo_op, figli_a_padri):
    """Ogni codice che, direttamente o indirettamente, consuma 'codice_comp'
    DENTRO la distinta base di QUESTO specifico OP — mai antenati di un uso
    dello stesso codice_comp in TUTT'ALTRE distinte/OP, che non c'entrano con
    questo ordine. Vedi nota completa in 'api_dichiarazione_op_aperti', dove
    questa stessa logica viveva come closure locale."""
    visti, risultato, da_visitare = set(), [], [codice_comp]
    while da_visitare:
        corrente = da_visitare.pop()
        for padre in figli_a_padri.get(corrente, ()):
            if padre in visti or padre not in codici_di_questo_op:
                continue
            visti.add(padre)
            risultato.append(padre)
            da_visitare.append(padre)
    return risultato


def _fatti_totali_per_componente(codici_op):
    """Totale 'fatti MAI dichiarati per questo componente' (EventoConsuntivoPP
    approvato), SENZA filtro sul centro di costo corrente — un componente a
    valle (es. PINX110-A) ha la SUA fase propria ('Saldatura', non
    'Segatrice'), quindi un filtro scoping al centro corrente non lo
    troverebbe mai. Vedi nota completa in 'api_dichiarazione_op_aperti'."""
    fatti_totali_per_componente = {}
    if codici_op:
        for op_code, componente, buoni in (
                EventoConsuntivoPP.query.filter(EventoConsuntivoPP.op_code.in_(codici_op),
                                                 EventoConsuntivoPP.approvato_direzione == True)  # noqa: E712
                .with_entities(EventoConsuntivoPP.op_code, EventoConsuntivoPP.componente,
                               EventoConsuntivoPP.pezzi_buoni).all()):
            chiave = (op_code, componente)
            fatti_totali_per_componente[chiave] = fatti_totali_per_componente.get(chiave, 0) + (buoni or 0)
    return fatti_totali_per_componente


def _credito_da_valle(o, codice_comp, codici_di_questo_op, figli_a_padri, fatti_totali_per_componente,
                      moltiplicatori=None, giacenza_disponibile=None):
    """Credito 'da valle' (segnalato da Mauri, 06/10/2026 — caso reale
    PINXTT110 -> PINX110-A -> PINX110-B -> PINX110, riapparso identico il
    stesso giorno sul Monitor Macchina/Inventario Codice Padre per la stessa
    commessa 26100072 perché 'api_dichiarazione_op_aperti' era l'UNICO posto
    corretto — vedi _righe_macchina in blueprints/monitor/routes.py): un
    pezzo già avanzato a uno stadio SUCCESSIVO della stessa catena (un
    codice diverso di distinta base di questo OP) resta 'già fatto' a questo
    stadio per sempre, anche se la sua giacenza/WIP come 'codice_comp' è nel
    frattempo scesa — proprio perché è sceso PER QUESTO: è stato consumato
    per produrre lo stadio successivo. Tra i vari stadi successivi si prende
    il MAX (non la somma): un pezzo avanzato fino a PINX110-B è già
    conteggiato anche dentro il cumulativo di PINX110-A (lo stesso pezzo, un
    passo più avanti) — sommarli sarebbe un doppio conteggio dello stesso
    pezzo. Il chiamante deve poi SOMMARE (non max) questo credito al residuo
    ancora fisicamente presente come 'codice_comp': sono due insiemi di
    pezzi DISGIUNTI (quelli ancora fermi qui + quelli già passati avanti)."""
    credito_da_valle = 0
    antenati = _antenati_nella_catena_op(codice_comp, codici_di_questo_op, figli_a_padri)
    for antenato in antenati:
        credito = (o.qta_buona or 0) if antenato == o.codice_articolo else \
            fatti_totali_per_componente.get((o.codice, antenato), 0)
        credito_da_valle = max(credito_da_valle, credito)

    # Credito da GIACENZA a valle (Pierantonio, 13/10/2026 — OP-2026-000077, PINX110:
    # 25 PINX110-A trovati in capannone e caricati a magazzino senza dichiarazione;
    # 212 PINXTT110 + 25 A = 237, ma Segatrice/Satinatrice chiedevano ancora 25 tubi).
    # I semilavorati a valle presenti a magazzino sono pezzi che hanno GIA' superato
    # questo stadio: si sommano (insiemi disgiunti, uno per stadio), convertiti nelle
    # unita' di 'codice_comp' col rapporto dei moltiplicatori di distinta, piu' i finiti
    # gia' prodotti da questo OP (qta_buona). MAI la giacenza del prodotto finito
    # (regola 12/10/2026). Si prende il MAX col credito da dichiarazioni (sopra): un
    # pezzo dichiarato e ancora fermo a valle e' contato in entrambi.
    if antenati:
        if moltiplicatori is None:
            moltiplicatori = {n['codice']: n['moltiplicatore'] for n in _esplodi_componenti_op(o)}
        m_comp = moltiplicatori.get(codice_comp) or 0
        intermedi = [a for a in antenati if a != o.codice_articolo]
        if m_comp > 0:
            # BUG CORRETTO (Mauri, 14/10/2026 — OP-2026-000078 T250DT, commessa
            # 26100078): qui si leggeva la giacenza LORDA dei semilavorati a valle.
            # I TR2501 a magazzino erano gia' impegnati da altre commesse, ma l'OL
            # Segatrice li contava lo stesso come "gia' passati" e dava TPD32L3940
            # "Da produrre 0", mentre la card Situazione (giacenza al netto degli
            # altri OP) diceva giustamente "Mancante 40". Il chiamante passa ora la
            # giacenza DISPONIBILE per questo OP (stessa usata per 'presenti_qui').
            if giacenza_disponibile is not None:
                giac = {a: giacenza_disponibile.get(a, 0) or 0 for a in intermedi}
            else:
                giac = ({g.codice: g.quantita or 0 for g in
                         GiacenzaWood.query.filter(GiacenzaWood.codice.in_(intermedi)).all()}
                        if intermedi else {})
            credito_giacenza = 0.0
            for a in intermedi:
                m_a = moltiplicatori.get(a) or 0
                if m_a > 0:
                    credito_giacenza += max(giac.get(a, 0), 0) * (m_comp / m_a)
            m_root = moltiplicatori.get(o.codice_articolo) or 1
            credito_giacenza += (o.qta_buona or 0) * (m_comp / m_root)
            credito_da_valle = max(credito_da_valle, round(credito_giacenza, 4))
    return credito_da_valle


def _credito_valle_applicabile(codice_comp, credito):
    """Decisione di Angelo (07/10/2026, caso OP-2026-000063): il credito da
    valle chiude la riga SOLO se i pezzi avanzati a valle sono davvero
    passati da questo codice (giacenza non negativa). Se la giacenza del
    codice e' NEGATIVA, a valle e' stato consumato qualcosa che qui non e'
    mai stato dichiarato (dimenticanza): la riga resta aperta, dichiarabile,
    e compare un avviso. Ritorna (credito_da_applicare, avviso_pezzi)."""
    g = GiacenzaWood.query.get(codice_comp)
    if g is not None and (g.quantita or 0) < 0:
        return 0, credito
    return credito, 0


def _e_prima_fase_del_ciclo(codice_lavorato, fase_nome):
    """
    Vero se fase_nome è la PRIMA fase del Ciclo di Lavoro di questo codice —
    quella che lo crea per la prima volta a partire dai suoi materiali
    diretti. Le fasi SUCCESSIVE (es. un pezzo prima piegato e poi forato)
    lavorano ulteriormente lo STESSO semilavorato già esistente: non devono
    scaricare di nuovo i materiali né ricaricare il semilavorato a
    magazzino, altrimenti lo stesso pezzo fisico verrebbe contato una volta
    per ogni fase dichiarata (es. 3 fasi = caricato/scaricato 3 volte).
    Se il codice non ha nessun Ciclo di Lavoro configurato, non possiamo
    saperlo: non blocchiamo, si comporta come prima (comportamento storico).
    """
    prima = (CicloLavoroWood.query.filter_by(codice=codice_lavorato)
             .order_by(CicloLavoroWood.sequenza).first())
    if not prima or not prima.centro_costo:
        return True
    return _fasi_corrispondono(prima.centro_costo.nome, fase_nome)


def _e_ultima_fase_del_ciclo(codice_lavorato, fase_nome):
    """
    Vero se fase_nome è l'ULTIMA fase del Ciclo di Lavoro di questo codice —
    quella che lo rende davvero 'finito'. BUG REALE VERIFICATO IN
    PRODUZIONE che questa funzione esiste per correggere: per un articolo
    che passa per PIÙ fasi mantenendo sempre lo STESSO codice (es.
    Sega→Piega→Saldatura tutte su T200, mai un codice diverso in mezzo),
    il solo confronto codice_lavorato == o.codice_articolo risulta vero a
    OGNI fase, non solo all'ultima — quindi dichiarare la prima fase (Sega)
    faceva avanzare comunque qta_buona/stato dell'INTERO Ordine di
    Produzione, anche con Piega/Saldatura ancora da fare. Vedi uso in
    _registra_evento_consuntivo (avanza_op).
    Se il codice non ha nessun Ciclo di Lavoro configurato, non possiamo
    saperlo: non blocchiamo, si comporta come prima (stessa filosofia di
    _e_prima_fase_del_ciclo — un codice a fase singola è sia prima che
    ultima fase di se stesso).
    """
    ultima = (CicloLavoroWood.query.filter_by(codice=codice_lavorato)
              .order_by(CicloLavoroWood.sequenza.desc()).first())
    if not ultima or not ultima.centro_costo:
        return True
    return _fasi_corrispondono(ultima.centro_costo.nome, fase_nome)


def _fabbisogno_propagato_per_op(o, mappa_distinta=None):
    """
    Per ogni codice della distinta base di o (compreso il codice_articolo
    stesso), calcola la quantità EFFETTIVAMENTE necessaria — non solo
    pianificata × moltiplicatore di distinta (come mostrato finora), ma
    comprensiva del fabbisogno indotto da uno SCARTO GIA' DICHIARATO su un
    livello A VALLE (padre in distinta) che consuma questo codice alla
    PROPRIA prima fase.

    Esempio: OP per 16 TR2001, TR2001 consuma 1× TPD32L3440 alla propria
    (unica) fase Piega. A Piega vengono dichiarati 10 buoni + 6 scarti:
    servirà ANCORA tagliare 6 TPD32L3440 in più oltre ai 16 già tagliati —
    anche se a Taglio nessuno ha scartato nulla direttamente. Senza questa
    propagazione l'operatore di Taglio vede 'saldo 0' (16 pianificati, 16
    già tagliati) e non taglia il materiale mancante: il reintegro resta
    invisibile esattamente dove servirebbe agire.

    ATTENZIONE — la propagazione usa lo SCARTO GIA' DICHIARATO alla fase
    valle, MAI il suo saldo (quanto ancora manca per completare il piano):
    il saldo è quasi sempre positivo su un OP appena aperto o ancora in
    corso, anche con ZERO scarto — è semplicemente lavoro non ancora
    fatto, del tutto fisiologico. Propagare il saldo (bug di una versione
    precedente) significava aggiungere l'intero pianificato ad ogni
    livello della distinta per QUALUNQUE OP in corso, sommandosi e
    moltiplicandosi scendendo nell'albero — un OP a più livelli (es.
    Cavalletto → Fronte → C121 → T1515) esplodeva a migliaia di pezzi
    "da reintegrare" ovunque, pur non essendoci stato nessuno scarto reale.
    Lo scarto già dichiarato, invece, è un fatto realmente accaduto e
    limitato: la formula 'necessaria_valle + scarto_valle' equivale
    esattamente a 'tentativi totali (passato+futuro) della fase valle',
    che è la vera quantità di componente a monte che servirà nel tempo —
    la dimostrazione: tentativi_totali = buoni+scarto (già fatti) + saldo
    (futuri) = buoni+scarto + (necessaria - buoni) = necessaria + scarto.

    Non copre lo scarto tra due fasi DELLO STESSO codice (es. Segatrice poi
    Trapani sullo stesso C121) — lì il saldo diretto di ogni fase è già
    visibile oggi senza bisogno di propagazione, dato che entrambe le fasi
    condividono la stessa quantità pianificata di riferimento.

    Ritorna {codice: qta_necessaria_effettiva}.
    """
    mappa_distinta = mappa_distinta if mappa_distinta is not None else _carica_mappa_distinta_base_wood()

    # Prima passata: raccoglie tutti i codici raggiungibili (stessa
    # esplosione/protezione anti-ciclo di _esplodi_componenti_op) per fare
    # query batch invece che una per nodo.
    tutti_i_codici = {o.codice_articolo}
    def raccogli(codice, visti):
        for rb in _righe_bom_attive_wood(codice, mappa=mappa_distinta):
            if rb.codice_figlio in visti:
                continue
            visti.add(rb.codice_figlio)
            tutti_i_codici.add(rb.codice_figlio)
            raccogli(rb.codice_figlio, visti)
    raccogli(o.codice_articolo, {o.codice_articolo})

    prima_fase_per_codice = {}  # codice -> nome centro della sua prima fase
    if tutti_i_codici:
        for c in (CicloLavoroWood.query.filter(CicloLavoroWood.codice.in_(tutti_i_codici))
                  .order_by(CicloLavoroWood.codice, CicloLavoroWood.sequenza).all()):
            if c.codice not in prima_fase_per_codice and c.centro_costo:
                prima_fase_per_codice[c.codice] = c.centro_costo.nome

    scarto_per_codice_fase = {}  # (codice, fase_lower) -> scarto dichiarato
    for componente, fase, scarto in (db.session.query(
            EventoConsuntivoPP.componente, EventoConsuntivoPP.fase,
            db.func.sum(EventoConsuntivoPP.pezzi_scarto))
            .filter(EventoConsuntivoPP.op_code == o.codice)
            .group_by(EventoConsuntivoPP.componente, EventoConsuntivoPP.fase).all()):
        codice = componente or o.codice_articolo
        scarto_per_codice_fase[(codice, fase.strip().lower())] = scarto or 0

    necessaria = {o.codice_articolo: float(o.qta_pianificata or 0)}
    visitati_walk = set()

    def walk(codice):
        if codice in visitati_walk:
            return
        visitati_walk.add(codice)
        fase1 = prima_fase_per_codice.get(codice)
        scarto_qui = scarto_per_codice_fase.get((codice, fase1.strip().lower()), 0) if fase1 else 0
        base_qui = necessaria.get(codice, 0)
        for rb in _righe_bom_attive_wood(codice, mappa=mappa_distinta):
            necessaria[rb.codice_figlio] = necessaria.get(rb.codice_figlio, 0) + (base_qui + scarto_qui) * (rb.quantita or 1.0)
        for rb in _righe_bom_attive_wood(codice, mappa=mappa_distinta):
            walk(rb.codice_figlio)

    walk(o.codice_articolo)
    return necessaria


def _calcola_consumi_standard(o, componente_finale, componente, qta_tagliata):
    """
    Consumi standard (da distinta base) per QTA_TAGLIATA pezzi — stessa
    logica usata sia per la registrazione vera sia per l'anteprima pre-
    conferma. IMPORTANTE: qta_tagliata deve essere BUONI+SCARTO, non solo
    i pezzi buoni — il materiale grezzo (es. il ferro alla segatrice) si
    consuma per OGNI pezzo tagliato, compreso quello poi scartato: uno
    scarto non è "materiale mai toccato", è materiale già consumato che
    non è diventato un pezzo conforme. Solo il CARICO a magazzino del
    pezzo prodotto (più sotto in _registra_evento_consuntivo) resta sui
    soli pezzi buoni — quello sì che deve rappresentare solo scorta
    davvero utilizzabile.

    Riesplode la distinta SOLO fino ai figli che NON hanno un proprio Ciclo
    di Lavoro (materie prime/componenti d'acquisto puri, mai dichiarabili da
    soli): un figlio CON un proprio ciclo può essere stato dichiarato
    separatamente come semilavorato (scaricando già le SUE materie prime in
    quel momento) — consumarlo di nuovo qui vorrebbe dire scaricare le
    stesse materie prime due volte, e in più scaricare a sua volta il
    semilavorato appena caricato. Si consuma quindi LUI (il semilavorato,
    dal magazzino), non si riesplode sotto di lui.

    Ritorna (consumi, contestuali, legacy_bloccati): 'consumi' sono gli
    scarichi normali (presumono un carico avvenuto altrove/prima, es.
    Taglio/Trapano); 'contestuali' sono i figli marcati come "isola
    one-piece-flow" in distinta base (DistintaBaseWood.contestuale=True, es.
    FRONTE+RETRO di un cavalletto saldati insieme) — nascono e si consumano
    nello stesso istante del padre, quindi vanno caricati E scaricati in
    automatico qui (vedi _registra_evento_consuntivo), mai trattati come
    stock preesistente; 'legacy_bloccati' sono i codici che SAREBBERO
    contestuali ma l'OP è stato aperto prima del flag e non è ancora evaso
    né autorizzato da Angelo — restano sul comportamento storico (dentro
    'consumi') per questo OP specifico, e vengono segnalati come avviso.
    """
    codice_base = o.codice_articolo if componente_finale else componente
    consumi = {}
    contestuali = {}
    legacy_bloccati = []  # codici che sarebbero contestuali ma l'OP è legacy non autorizzato: avviso per Angelo
    with sostituzioni_attive(o):  # materiale sostituito per questa commessa (13/10/2026)
        _esplodi_fino_a_semilavorati_dichiarabili(codice_base, qta_tagliata, consumi, contestuali, o, legacy_bloccati)
    return consumi, contestuali, legacy_bloccati


def _esplodi_fino_a_semilavorati_dichiarabili(codice, qta, consumi, contestuali, o, legacy_bloccati, _visitati=None, _primo_livello=True):
    _visitati = _visitati if _visitati is not None else set()
    if codice in _visitati:
        return  # mai un ciclo infinito su una distinta configurata male per errore
    _visitati.add(codice)
    righe = _righe_bom_attive_wood(codice)

    # ── Ripartizione equa tra N figli di primo livello ────────────────────
    # Se il codice è flaggato (Angelo, in Parametri di Lavorazione) perché
    # MasterWork non riesce a distinguere QUALE componente fisico tra N è
    # stato davvero lavorato (stesso codice, stessa fase per entrambi — es.
    # Fronte/Retro di un cavalletto), la quantità dichiarata va divisa in
    # parti (quasi) uguali tra i figli di primo livello invece di essere
    # applicata per intero a ciascuno (che raddoppierebbe/moltiplicherebbe
    # il consumo). Resto della divisione intera → ULTIMO figlio, mai
    # frazioni di pezzo. Si applica SOLO al primo livello di esplosione (i
    # figli diretti del codice davvero dichiarato) — sotto prosegue tutto
    # come sempre, quantità intere normali.
    par_ripartizione = ParametriLavorazioneWood.query.get(codice) if _primo_livello else None
    ripartisci = bool(par_ripartizione and par_ripartizione.ripartizione_produzione and len(righe) > 1)
    ripartizione_qta = {}
    if ripartisci:
        n = len(righe)
        qta_int = int(qta)
        base = qta_int // n
        resto = qta_int - base * n
        for i, rb in enumerate(righe):
            ripartizione_qta[rb.codice_figlio] = base + (resto if i == n - 1 else 0)

    for rb in righe:
        qta_figlio = ripartizione_qta[rb.codice_figlio] if ripartisci else rb.quantita * qta
        if rb.contestuale and not _contestuale_attivo_per_op(rb, o):
            # OP legacy (aperto prima del flag) e non ancora evaso, non
            # autorizzato da Angelo: resta sul comportamento storico per
            # QUESTO ordine — nessun carico/scarico automatico, si segnala
            # soltanto per l'avviso. Il figlio va comunque trattato come
            # prima (fermarsi qui se ha un proprio ciclo, altrimenti
            # esplodere sotto — stessa logica del ramo 'else' più sotto).
            legacy_bloccati.append(rb.codice_figlio)
            ha_proprio_ciclo_legacy = CicloLavoroWood.query.filter_by(codice=rb.codice_figlio).first() is not None
            figli_del_figlio_legacy = _righe_bom_attive_wood(rb.codice_figlio)
            if ha_proprio_ciclo_legacy or not figli_del_figlio_legacy:
                consumi[rb.codice_figlio] = consumi.get(rb.codice_figlio, 0) + qta_figlio
            else:
                _esplodi_fino_a_semilavorati_dichiarabili(rb.codice_figlio, qta_figlio, consumi, contestuali, o, legacy_bloccati, _visitati, _primo_livello=False)
            continue
        if rb.contestuale:
            # Isola one-piece-flow: questo figlio non è mai stato caricato a
            # magazzino da solo (nasce e si assembla nello stesso istante del
            # padre) — va accumulato a parte per il carico+scarico automatico,
            # MAI messo tra i 'consumi' normali (che presumono stock già
            # esistente). Si continua comunque a esplodere sotto di lui: anche
            # le SUE materie prime/componenti vanno consumate, a meno che pure
            # loro siano contestuali o abbiano un proprio ciclo dichiarato a parte.
            contestuali[rb.codice_figlio] = contestuali.get(rb.codice_figlio, 0) + qta_figlio
            _esplodi_fino_a_semilavorati_dichiarabili(rb.codice_figlio, qta_figlio, consumi, contestuali, o, legacy_bloccati, _visitati, _primo_livello=False)
            continue
        ha_proprio_ciclo = CicloLavoroWood.query.filter_by(codice=rb.codice_figlio).first() is not None
        figli_del_figlio = _righe_bom_attive_wood(rb.codice_figlio)
        if ha_proprio_ciclo or not figli_del_figlio:
            # Ci si ferma qui: o è un semilavorato con un proprio ciclo (può
            # essere stato dichiarato a parte, si consuma lui), oppure è una
            # foglia vera — materia prima/componente d'acquisto senza altra
            # distinta sotto — e va comunque consumata a questo livello.
            consumi[rb.codice_figlio] = consumi.get(rb.codice_figlio, 0) + qta_figlio
        else:
            _esplodi_fino_a_semilavorati_dichiarabili(rb.codice_figlio, qta_figlio, consumi, contestuali, o, legacy_bloccati, _visitati, _primo_livello=False)


def _descrizioni_per_codici(codici):
    """Descrizione per un elenco di codici — ArticoloML (MasterLogistic, se
    raggiungibile) con fallback su DescrizioneCodiceWood locale, stesso
    pattern già in uso altrove per i codici Iron Wood."""
    codici = list(set(codici))
    if not codici:
        return {}
    descr = {}
    try:
        for a in ArticoloML.query.filter(ArticoloML.sku.in_(codici)).all():
            if a.descrizione:
                descr[a.sku] = a.descrizione
    except Exception:
        db.session.rollback()
    mancanti = [c for c in codici if c not in descr]
    if mancanti:
        for d in DescrizioneCodiceWood.query.filter(DescrizioneCodiceWood.codice.in_(mancanti)).all():
            if d.descrizione:
                descr[d.codice] = d.descrizione
    return descr


def _esplodi_per_dichiarazione_libera(codice, qta, consumi, _visitati=None, _primo_livello=True):
    """
    Come _esplodi_fino_a_semilavorati_dichiarabili, ma per una Dichiarazione
    Libera SENZA nessun Ordine di Produzione — niente logica 'contestuale'
    (che esiste solo per proteggere OP già in corso quando cambia una
    regola di distinta base, un concetto che qui non si applica: non c'è
    nessun OP da proteggere). Si ferma a un figlio con un proprio ciclo di
    lavoro (semilavorato dichiarabile da solo, si consuma dal magazzino) o
    a una foglia vera (materia prima/componente d'acquisto), esplodendo
    sotto tutto il resto. Stessa ripartizione equa tra N figli di primo
    livello di _esplodi_fino_a_semilavorati_dichiarabili quando il codice
    ha il flag ripartizione_produzione — vedi quella funzione per i dettagli.
    """
    _visitati = _visitati if _visitati is not None else set()
    if codice in _visitati:
        return  # mai un ciclo infinito su una distinta configurata male per errore
    _visitati.add(codice)
    righe = _righe_bom_attive_wood(codice)

    par_ripartizione = ParametriLavorazioneWood.query.get(codice) if _primo_livello else None
    ripartisci = bool(par_ripartizione and par_ripartizione.ripartizione_produzione and len(righe) > 1)
    ripartizione_qta = {}
    if ripartisci:
        n = len(righe)
        qta_int = int(qta)
        base = qta_int // n
        resto = qta_int - base * n
        for i, rb in enumerate(righe):
            ripartizione_qta[rb.codice_figlio] = base + (resto if i == n - 1 else 0)

    for rb in righe:
        qta_figlio = ripartizione_qta[rb.codice_figlio] if ripartisci else rb.quantita * qta
        ha_proprio_ciclo = CicloLavoroWood.query.filter_by(codice=rb.codice_figlio).first() is not None
        figli_del_figlio = _righe_bom_attive_wood(rb.codice_figlio)
        if ha_proprio_ciclo or not figli_del_figlio:
            consumi[rb.codice_figlio] = consumi.get(rb.codice_figlio, 0) + qta_figlio
        else:
            _esplodi_per_dichiarazione_libera(rb.codice_figlio, qta_figlio, consumi, _visitati, _primo_livello=False)


@pp_bp.get('/api/dichiarazione-produzione/libera/anteprima')
def api_dichiarazione_libera_anteprima():
    """
    Anteprima per la Dichiarazione Libera (produzione di un semilavorato
    SENZA nessun Ordine di Produzione — es. un tondo tagliato usando barre
    già in magazzino, prima ancora che esista una commessa che lo
    richieda). Stessa logica di consumo standard della dichiarazione
    normale, esplosa direttamente dal codice invece che da un OP.
    """
    codice = (request.args.get('codice') or '').strip()
    try:
        quantita = float(request.args.get('quantita', ''))
    except ValueError:
        return jsonify(ok=False, error='Quantità non valida'), 400
    if not codice or quantita <= 0:
        return jsonify(ok=False, error='Indica un codice e una quantità maggiore di zero'), 400
    if not _righe_bom_attive_wood(codice):
        return jsonify(ok=False, error=f'"{codice}" non ha una distinta base — niente da consumare per produrlo qui'), 404

    consumi = {}
    _esplodi_per_dichiarazione_libera(codice, quantita, consumi, set())
    descrizioni = _descrizioni_per_codici(list(consumi.keys()) + [codice])
    return jsonify(ok=True, codice=codice, descrizione=descrizioni.get(codice, ''), quantita=quantita,
                   consumi=[{'codice': c, 'descrizione': descrizioni.get(c, ''), 'quantita': round(q, 4)}
                            for c, q in consumi.items()])


@pp_bp.post('/api/dichiarazione-produzione/libera')
def api_dichiarazione_libera_conferma():
    """
    Registra la Dichiarazione Libera: scarica i consumi dalla distinta base
    del codice e carica il codice prodotto a magazzino — nessun Ordine di
    Produzione coinvolto. Quando in futuro arriverà davvero una commessa
    che richiede questo codice, lo troverà già (in tutto o in parte)
    disponibile a magazzino invece che a saldo zero.
    """
    d = request.get_json(force=True)
    operatore_badge, errore_badge = operatore_dichiarazione(d)
    if errore_badge:
        return jsonify(ok=False, error=errore_badge, badge_richiesto=True), 401
    codice = (d.get('codice') or '').strip()
    try:
        quantita = float(d.get('quantita'))
    except (TypeError, ValueError):
        return jsonify(ok=False, error='Quantità non valida'), 400
    if not codice or quantita <= 0:
        return jsonify(ok=False, error='Indica un codice e una quantità maggiore di zero'), 400
    consumi_override = d.get('consumi')  # {codice: quantita}, dall'anteprima eventualmente corretta a mano

    consumi = {}
    if consumi_override:
        consumi = {k: float(v) for k, v in consumi_override.items() if float(v or 0) > 0}
    else:
        _esplodi_per_dichiarazione_libera(codice, quantita, consumi, set())

    note = f"Dichiarazione libera — {quantita} pz di {codice} (nessun OP)" + (f" — {operatore_badge}" if operatore_badge else '')
    for cod, qta_consumata in consumi.items():
        if qta_consumata:
            costo_corrente = _calcola_costo_standard(cod)['costo_totale']
            _registra_movimento_giacenza(cod, -qta_consumata, 'scarico_produzione', riferimento='', note=note,
                                          costo_unitario=costo_corrente)
            _consuma_wip_multi_fase(cod, qta_consumata)
    costo_prodotto = _calcola_costo_standard(codice)['costo_totale']
    _registra_movimento_giacenza(codice, quantita, 'carico_produzione', riferimento='', note=note,
                                  costo_unitario=costo_prodotto)
    db.session.commit()
    return jsonify(ok=True)


def _registra_evento_con_ripartizione(o, fase_nome, ts, good, scrap, tempo, event_id, componente=None, operatore=None, approvato_direzione=False):
    """
    Livello sopra _registra_evento_consuntivo — decide SE una dichiarazione
    va registrata su un solo codice o SPEZZATA tra i figli che fanno parte
    di un gruppo di ripartizione, prima di chiamarla.

    SEMANTICA DEL FLAG (corretta dopo due bug consecutivi sullo stesso
    meccanismo — la prima correzione era ANCH'ESSA sbagliata, verificata
    di persona da Maurizio): 'Ripartizione Produzione' spuntato su un
    codice FIGLIO (es. M16-SRF) non dice nulla sui SUOI sotto-componenti
    — dice che QUEL figlio fa parte del gruppo su cui va spezzata la
    produzione dichiarata sul PADRE (es. S-14). È una proprietà dal
    basso verso l'alto: il figlio marca la propria appartenenza al
    gruppo di spartizione del padre, non innesca una spartizione verso
    il basso, sui propri figli.

    BUG 1 (corretto): il flag non veniva applicato affatto
    all'accredito dei pezzi finiti, solo al consumo di materiale — una
    dichiarazione sul padre finiva sempre registrata per intero su un
    solo codice, mai spezzata.

    BUG 2 (corretto DOPO, e SBAGLIATO ancora — segnalato da Maurizio):
    il primo tentativo controllava il flag sul BERSAGLIO risolto
    (es. M16-SRF) e, se attivo, esplodeva verso i SUOI figli
    (M16RF01/02/03) — cascata sbagliata verso le materie prime. La
    lettura corretta del flag è l'opposto: si cercano, fra i FIGLI del
    codice bersaglio, quelli che HANNO IL FLAG ATTIVO SU SÉ STESSI, e
    si divide fra QUELLI (non fra tutti i figli indiscriminatamente, e
    mai controllando il flag del bersaglio stesso).

    Se il codice bersaglio (componente, o il codice articolo dell'OP se
    componente_finale) ha almeno 2 figli di primo livello in distinta
    base CON IL FLAG ATTIVO SU SÉ STESSI: divide good/scarto in parti
    (quasi) uguali tra loro (resto all'ULTIMO, stessa convenzione già
    usata per il consumo materiale) e registra UN evento PER FIGLIO
    flaggato, ciascuno con il proprio componente e un event_id derivato
    ma univoco (mai lo stesso event_id due volte: violerebbe la
    deduplicazione). Altrimenti (nessun figlio flaggato, o solo uno):
    una sola chiamata a _registra_evento_consuntivo, come sempre — e
    questo copre da solo anche il caso di un bersaglio già risolto dalla
    mappatura multi-bersaglio MasterWork (es. M16-SRF): i SUOI figli
    (M16RF01/02/03) non hanno il flag attivo su sé stessi, quindi non
    scatta nessuna ulteriore suddivisione, senza bisogno di un segnale
    esplicito dal chiamante.

    Ritorna la lista degli avvisi di magazzino non vuoti (uno per evento
    registrato, se presenti) — stessa forma di quello che tornerebbe una
    singola _registra_evento_consuntivo, solo eventualmente più di uno.
    """
    componente_finale = componente is None
    codice_target = o.codice_articolo if componente_finale else componente
    # BUG REALE TROVATO E CORRETTO (segnalato: dichiarati 50 pezzi 'S-14
    # fase B/FRONTALE' — risolti correttamente in M16-SFS + S-14 dalla
    # mappatura multi-bersaglio, ma quando S-14 arrivava qui come
    # bersaglio, il controllo trovava comunque M16-SRF/M16-SRI flaggati
    # e li faceva scattare DI NUOVO, dividendo 25+25 — anche se quel
    # flag riguarda un gruppo di TUTT'ALTRA fase, 'SALDATURA DEI RETRO'
    # (fase A), che non c'entra niente con la fase B appena dichiarata.
    # La ripartizione era fase-agnostica: scattava per qualunque
    # dichiarazione risolta sul padre, indipendentemente da quale fase.
    # Ora un figlio flaggato entra nel gruppo di ripartizione SOLO se è
    # mappato (in MappaCodiceMasterWork) ANCHE per la fase che si sta
    # dichiarando in QUESTO momento — non basta avere il flag attivo in
    # generale, deve essere il gruppo giusto per QUESTA fase.
    righe_figli = []
    for r in _righe_bom_attive_wood(codice_target):
        p = ParametriLavorazioneWood.query.get(r.codice_figlio)
        if not (p and p.ripartizione_produzione):
            continue
        mappe_figlio = MappaCodiceMasterWork.query.filter_by(codice_ironproduction=r.codice_figlio).all()
        if any(m.fase_masterwork and _fase_masterwork_corrisponde(m.fase_masterwork, fase_nome) for m in mappe_figlio):
            righe_figli.append(r)

    if not righe_figli or len(righe_figli) < 2:
        avviso = _registra_evento_consuntivo(o, fase_nome, ts, good, scrap, tempo, event_id,
                                              componente=componente, operatore=operatore,
                                              approvato_direzione=approvato_direzione)
        return [avviso] if avviso else []

    n = len(righe_figli)
    base_good, resto_good = divmod(int(good), n)
    base_scrap, resto_scrap = divmod(int(scrap), n)
    base_tempo, resto_tempo = divmod(int(tempo), n)
    avvisi = []
    for i, rb in enumerate(righe_figli):
        ultimo = (i == n - 1)
        good_i = base_good + (resto_good if ultimo else 0)
        scrap_i = base_scrap + (resto_scrap if ultimo else 0)
        tempo_i = base_tempo + (resto_tempo if ultimo else 0)
        avviso = _registra_evento_consuntivo(o, fase_nome, ts, good_i, scrap_i, tempo_i,
                                              f'{event_id}-rip-{i}', componente=rb.codice_figlio,
                                              operatore=operatore, approvato_direzione=approvato_direzione)
        if avviso:
            avvisi.append(avviso)
    return avvisi


def _registra_evento_consuntivo(o, fase_nome, ts, good, scrap, tempo, event_id, componente=None, consumi_override=None, operatore=None, approvato_direzione=False):
    """
    Nucleo di registrazione di un consuntivo per l'OP o (già lockato con
    with_for_update dal chiamante): crea l'EventoConsuntivoPP, aggiorna
    quantità/stato dell'OP, scarica la giacenza dei componenti consumati,
    carica il prodotto finito e registra la varianza di lavorazione.
    Condivisa da /api/pp/events (integrazione MasterWork) e dal totem a bordo
    macchina (inizio/fine lavoro) — stesso identico comportamento in entrambi
    i casi. NON fa il commit: il chiamante decide quando farlo.

    'approvato_direzione': chi dichiara conta. Le dichiarazioni fatte dalla
    Dichiarazione di Produzione (dashboard — Angelo/Alessandro, IronProduction)
    sono GIA' fatte dal titolare o da chi ne fa le veci: non serve nessuna
    approvazione successiva, entrano approvate. Solo le dichiarazioni degli
    operai di Saldatura via MasterWork (/api/pp/events) restano da approvare
    da Angelo — quello è personale non titolare, un controllo in più ha senso
    lì e non altrove.

    'componente': None (o uguale a o.codice_articolo) = si sta consuntivando
    il prodotto finito/assieme finale dell'OP — comportamento storico
    invariato (avanza qta_buona/qta_scarto dell'OP, può chiudere l'OP).
    Se invece è il codice di un COMPONENTE della distinta base (es. uno dei
    pezzi che passano dalla segatrice prima di diventare il prodotto finito),
    NON tocca qta_buona/qta_scarto dell'OP (quelle restano riservate al
    prodotto finito): scarica solo la distinta DIRETTA di quel componente,
    lo carica a magazzino come semilavorato pronto, e registra la sua
    varianza separatamente — l'assemblaggio finale (componente=None)
    continua a esplodere l'intera distinta come sempre.
    'consumi_override': dict {codice: quantità} opzionale — se il capo
    reparto ha corretto le quantità nella maschera di anteprima prima di
    confermare, si scarica QUESTO invece di ricalcolare dalla distinta
    standard (stesso principio della maschera "Evasione articoli composti"
    di Zucchetti: valori standard proposti, modificabili prima di confermare).
    ⚠️ LIMITE NOTO: l'esplosione dell'assemblaggio finale non fa ancora
    netting contro lo stock di semilavorati creato qui — se si consuntivano
    ENTRAMBI i livelli per le stesse unità, il consumo di materia prima può
    risultare contato due volte. Da rifinire con un netting dedicato.
    """
    componente_finale = not componente or componente == o.codice_articolo
    codice_lavorato = o.codice_articolo if componente_finale else componente

    # BUG CORRETTO: componente_finale da solo dice solo "sto lavorando lo
    # stesso codice del prodotto finito dell'OP" — vero anche per la PRIMA
    # fase di un articolo a codice unico multi-fase (es. Sega, quando poi
    # ci sono ancora Piega e Saldatura). L'OP deve avanzare (qta_buona,
    # stato, "Tecnicamente completato") solo quando è ANCHE l'ultima fase
    # del ciclo di quel codice — altrimenti dichiarare Sega faceva evadere
    # l'intero OP anche con le fasi successive ancora da fare.
    avanza_op = componente_finale and _e_ultima_fase_del_ciclo(codice_lavorato, fase_nome)

    db.session.add(EventoConsuntivoPP(event_id=event_id, op_code=o.codice, fase=fase_nome,
                                       componente=None if componente_finale else componente,
                                       timestamp_evento=ts, pezzi_buoni=good, pezzi_scarto=scrap, tempo_minuti=tempo,
                                       operatore=operatore, approvato_direzione=approvato_direzione))

    # STAND-BY finché la Direzione non approva: la riga sopra esiste già
    # (compare nella coda "Approva o Elimina"), ma NIENT'ALTRO si muove —
    # OP, magazzino e varianza restano esattamente come prima — finché
    # approvato_direzione non diventa True. Prima ogni dichiarazione era
    # SUBITO valida ovunque, approvazione o no: un carico sbagliato da
    # MasterWork movimentava OP e magazzino PRIMA che Angelo avesse anche
    # solo la possibilità di vederlo e rifiutarlo — l'unico modo per
    # correggerlo era uno storno completo dopo il fatto, con la merce già
    # uscita/entrata nel frattempo. Le dichiarazioni fatte dal titolare
    # (o chi ne fa le veci) dalla Dichiarazione di Produzione qui in
    # IronProduction entrano SEMPRE con approvato_direzione=True (nessuna
    # coda per quelle, vedi la funzione più sopra): per queste il
    # comportamento resta esattamente quello di sempre, applicazione
    # immediata. Solo le dichiarazioni MasterWork (approvato_direzione=False
    # di default) restano in stand-by qui.
    if not approvato_direzione:
        return None

    return _applica_effetti_evento_consuntivo(
        o, fase_nome, ts, good, scrap, tempo, event_id, componente_finale, codice_lavorato, avanza_op, consumi_override)


def _avanza_wip_fase_automatico(codice, fase_nome, good, scrap):
    """
    Avanzamento AUTOMATICO del WIP per fase (WipFaseWood) ad ogni
    dichiarazione approvata — "le WIP devono essere automatiche mica
    manuali" (Mauri, 03/10/2026). Per un codice con Ciclo di Lavoro a più
    fasi (es. Segatrice poi Satinatrice), dichiarare N pezzi buoni a una
    fase significa che N pezzi che erano fermi alla fase PRECEDENTE sono
    appena avanzati a questa: li si sposta da una riga WIP all'altra,
    nessun inserimento a mano richiesto per la produzione da qui in avanti.

    Lo scarto (scrap) "esce" comunque dalla fase precedente (quei pezzi
    sono stati lavorati, non restano più in attesa lì) ma non avanza da
    nessuna parte: solo i pezzi BUONI proseguono alla fase dichiarata.

    Nessun effetto per: un codice mono-fase o senza Ciclo di Lavoro (niente
    da spezzare tra fasi diverse — la singola riga di giacenza resta
    l'unica fonte), o una fase dichiarata non riconosciuta nel ciclo di
    quel codice (testo libero di MasterWork che non corrisponde a nessun
    centro — vedi _fasi_corrispondono, stesso confronto tollerante usato
    ovunque per questo).

    Resta MANUALE solo la giacenza che esisteva già PRIMA che questo
    aggancio entrasse in funzione (vedi pagina "WIP Station"): per quella
    il sistema non ha mai registrato a che fase fosse arrivata, quindi va
    detto una volta — da lì in poi la tiene aggiornata da sola.

    Non deve MAI bloccare la registrazione di un consuntivo: qualunque
    errore resta qui, solo loggato.
    """
    if good <= 0 and scrap <= 0:
        return
    try:
        fasi = (CicloLavoroWood.query.filter_by(codice=codice)
                .order_by(CicloLavoroWood.sequenza).all())
        if len(fasi) < 2:
            return
        indice_corrente = next((i for i, f in enumerate(fasi)
                                 if f.centro_costo and _fasi_corrispondono(f.centro_costo.nome, fase_nome)), None)
        if indice_corrente is None:
            return
        centro_corrente_id = fasi[indice_corrente].centro_costo_id
        movimentati = good + scrap  # entrambi "escono" dalla fase precedente; solo i buoni avanzano
        if indice_corrente > 0:
            centro_precedente_id = fasi[indice_corrente - 1].centro_costo_id
            riga_prec = WipFaseWood.query.filter_by(codice=codice, centro_costo_id=centro_precedente_id).first()
            if riga_prec:
                riga_prec.quantita = max((riga_prec.quantita or 0) - movimentati, 0)
                riga_prec.aggiornato_il = datetime.utcnow()
        if good > 0:
            # Valorizzazione (richiesta Mauri, 03/10/2026 — "ci servirà per
            # calcolare le scorte finali"): costo standard congelato
            # accumulato fino a QUESTA fase — None se il codice non ha mai
            # avuto un Costo Standard salvato, non si inventa un numero.
            valore_unitario, versione_costo_id = _valore_wip_a_fase(codice, centro_corrente_id)
            riga_corrente = WipFaseWood.query.filter_by(codice=codice, centro_costo_id=centro_corrente_id).first()
            if riga_corrente:
                riga_corrente.quantita = (riga_corrente.quantita or 0) + good
                riga_corrente.valore_unitario = valore_unitario
                riga_corrente.versione_costo_id = versione_costo_id
                riga_corrente.aggiornato_il = datetime.utcnow()
            else:
                db.session.add(WipFaseWood(codice=codice, centro_costo_id=centro_corrente_id, quantita=good,
                                            valore_unitario=valore_unitario, versione_costo_id=versione_costo_id))
    except Exception as e:
        log(f'AVVISO avanzamento automatico WIP per fase non riuscito — {codice}/{fase_nome}: {e}')


def _ripristina_wip_multi_fase(codice, qta_ripristinata):
    """
    Inverso di _consuma_wip_multi_fase, chiamato dallo STORNO di una
    dichiarazione che aveva consumato 'codice' come componente.

    BUG REALE (23/10/2026, TR2501 — giacenza 56, WIP 26, differenza 30):
    lo storno restituiva i pezzi alla giacenza piana (movimento
    'rettifica_import' / "STORNO consuntivo ...") ma NON alla suddivisione
    per fase. La dichiarazione originale li aveva tolti dalla fase piu'
    avanzata (Trapani) via _consuma_wip_multi_fase, lo storno li rimetteva
    in magazzino e basta: 29+1 pezzi stornati = esattamente i 30 di
    differenza rimasti tra giacenza e WIP.

    I pezzi tornano sulla fase PIU' AVANZATA del ciclo (da li' erano usciti
    per primi), ma mai oltre cio' che la giacenza puo' contenere: il totale
    WIP dopo il ripristino non supera mai la giacenza piana — meglio un
    residuo da sistemare a mano che un WIP gonfiato. Nessun effetto per un
    codice mono-fase o senza righe WIP (nessuna suddivisione da tenere
    allineata). Mai bloccante: un errore resta solo nel log.
    """
    if qta_ripristinata <= 0:
        return
    try:
        fasi = (CicloLavoroWood.query.filter_by(codice=codice)
                .order_by(CicloLavoroWood.sequenza.desc()).all())
        if len(fasi) < 2:
            return
        righe = WipFaseWood.query.filter_by(codice=codice).all()
        if not righe:
            return
        giacenza = GiacenzaWood.query.get((codice or '').strip().upper())
        spazio = max((giacenza.quantita if giacenza else 0) - sum(r.quantita or 0 for r in righe), 0)
        da_rimettere = min(qta_ripristinata, spazio)
        if da_rimettere <= 0:
            return
        piu_avanzata = fasi[0]
        riga = next((r for r in righe if r.centro_costo_id == piu_avanzata.centro_costo_id), None)
        if riga:
            riga.quantita = (riga.quantita or 0) + da_rimettere
            riga.aggiornato_il = datetime.utcnow()
        else:
            valore_unitario, versione_costo_id = _valore_wip_a_fase(codice, piu_avanzata.centro_costo_id)
            db.session.add(WipFaseWood(codice=codice, centro_costo_id=piu_avanzata.centro_costo_id,
                                        quantita=da_rimettere, valore_unitario=valore_unitario,
                                        versione_costo_id=versione_costo_id))
    except Exception as exc:
        log(f'AVVISO ripristino WIP per fase non riuscito — {codice}: {exc}')


def _storna_wip_fase_automatico(codice, fase_nome, good, scrap, escludi_event_id=None):
    """
    Inverso di _avanza_wip_fase_automatico, chiamato dallo STORNO di una
    dichiarazione approvata (segnalato da Angelo, 07/10/2026, Z01: stornati
    400 pezzi forati a Trapani e ridichiarati -> WIP Trapani 800 invece di
    400, perche' lo storno toglieva l'evento e l'Ordine di Lavoro ma lasciava
    il WIP avanzato dalla dichiarazione).
      - la fase dichiarata perde i pezzi buoni che aveva guadagnato;
      - la fase PRECEDENTE riavrebbe buoni+scarto, ma l'avanzamento originale
        puo' essere stato limitato (max(...,0)): il ritorno viene quindi
        tetto a quanto le dichiarazioni approvate rimaste dicono che deve
        esserci ancora li' (buoni dichiarati alla fase precedente meno quanto
        e' passato alla fase corrente), mai oltre.
    Mai bloccante: un errore resta solo nel log.
    """
    if good <= 0 and scrap <= 0:
        return
    try:
        fasi = (CicloLavoroWood.query.filter_by(codice=codice)
                .order_by(CicloLavoroWood.sequenza).all())
        if len(fasi) < 2:
            return
        idx = next((i for i, f in enumerate(fasi)
                    if f.centro_costo and _fasi_corrispondono(f.centro_costo.nome, fase_nome)), None)
        if idx is None:
            return
        riga_corr = WipFaseWood.query.filter_by(codice=codice, centro_costo_id=fasi[idx].centro_costo_id).first()
        if riga_corr and good > 0:
            riga_corr.quantita = max((riga_corr.quantita or 0) - good, 0)
            riga_corr.aggiornato_il = datetime.utcnow()
        if idx > 0:
            nome_prec = fasi[idx - 1].centro_costo.nome if fasi[idx - 1].centro_costo else None
            riga_prec = WipFaseWood.query.filter_by(codice=codice,
                                                    centro_costo_id=fasi[idx - 1].centro_costo_id).first()
            if riga_prec and nome_prec:
                q = (db.session.query(EventoConsuntivoPP, OrdineProduzione.codice_articolo)
                     .join(OrdineProduzione, EventoConsuntivoPP.op_code == OrdineProduzione.codice)
                     .filter(EventoConsuntivoPP.approvato_direzione == True))  # noqa: E712
                if escludi_event_id:
                    q = q.filter(EventoConsuntivoPP.event_id != escludi_event_id)
                dich_prec = consumati = 0
                for ev, cod_art in q.all():
                    if (ev.componente or cod_art) != codice:
                        continue
                    if _fasi_corrispondono(nome_prec, ev.fase):
                        dich_prec += ev.pezzi_buoni or 0
                    if _fasi_corrispondono(fasi[idx].centro_costo.nome, ev.fase):
                        consumati += (ev.pezzi_buoni or 0) + (ev.pezzi_scarto or 0)
                attuale = riga_prec.quantita or 0
                tetto = max(dich_prec - consumati, 0)
                riga_prec.quantita = max(attuale, min(attuale + good + scrap, tetto))
                riga_prec.aggiornato_il = datetime.utcnow()
    except Exception as exc:
        log(f'AVVISO storno WIP per fase non riuscito — {codice}/{fase_nome}: {exc}')


STORICO_GO_LIVE = datetime(2026, 7, 1)  # prima di questa data lo storico arriva solo da Import CSV


def _storico_kanban_da_grezzi_iw(codice_padre, delta, ts):
    """Aggiorna lo Storico Produzione della scheda Kanban dello SKU esatto
    quando cambia GREZZI IW (delta>0 dichiarazione, delta<0 storno). Non
    blocca mai la dichiarazione."""
    try:
        if not delta:
            return
        ts = ts or datetime.utcnow()
        if ts < STORICO_GO_LIVE:
            return
        p = kanban_per_codice(codice_padre)
        if p:
            storico_aggiungi_auto(p.id, delta, ts.year, ts.month)
    except Exception as exc:
        log(f'Storico produzione: aggiornamento non riuscito per {codice_padre}: {exc}')


def _applica_effetti_evento_consuntivo(o, fase_nome, ts, good, scrap, tempo, event_id,
                                        componente_finale, codice_lavorato, avanza_op, consumi_override=None):
    """
    Tutto quello che una dichiarazione APPROVATA fa DAVVERO muovere: OP
    (qta_buona/scarto, stato, avvisi), scarico/carico giacenza, varianza di
    lavorazione, apprendimento produttività. Separata da
    _registra_evento_consuntivo per poter essere chiamata in DUE momenti
    diversi: SUBITO per una dichiarazione già approvata all'origine (dal
    titolare, in Dichiarazione di Produzione), oppure PIÙ TARDI — quando
    Angelo approva una dichiarazione MasterWork rimasta in stand-by (vedi
    api_dichiarazione_approva) — con esattamente la stessa logica in
    entrambi i casi, un solo posto da mantenere.
    """
    componente = None if componente_finale else codice_lavorato
    o.tempo_consuntivo_minuti += tempo
    if avanza_op:
        o.qta_buona += good; o.qta_scarto += scrap
        # Storico Produzione Kanban (Mauri, 14/11/2026): conta QUI, quando il
        # prodotto finito entra in GREZZI IW (ultima fase del ciclo del codice
        # padre, approvata) — non più al rientro dal terzista, che gli inox non
        # fanno mai. Mese = data della dichiarazione.
        _storico_kanban_da_grezzi_iw(o.codice_articolo, good, ts)
        if o.stato == 'Rilasciato': o.stato = 'In esecuzione'
        if o.qta_pianificata and o.qta_buona >= o.qta_pianificata:
            o.stato, o.data_completamento = 'Tecnicamente completato', datetime.utcnow()
        # Sopra-produzione: si vede in tempo reale appena si supera la
        # tolleranza (10%), non serve aspettare una chiusura esplicita — un
        # 3-4% in più è normale, oltre il 10% è quasi certamente un errore
        # di dichiarazione da rivedere. Un avviso per OP: non ne accumula
        # altri se il primo non è stato ancora letto dalla Direzione.
        if o.qta_pianificata:
            pct_sopra = (o.qta_buona - o.qta_pianificata) / o.qta_pianificata * 100
            if pct_sopra > 10 and not AvvisoScostamentoWood.query.filter_by(
                    op_code=o.codice, tipo='SOPRA_PRODUZIONE', letto=False).first():
                db.session.add(AvvisoScostamentoWood(
                    op_code=o.codice, codice_articolo=o.codice_articolo, tipo='SOPRA_PRODUZIONE',
                    qta_pianificata=o.qta_pianificata, qta_buona=o.qta_buona, percentuale=round(pct_sopra, 1)))
    elif o.stato == 'Rilasciato':
        o.stato = 'In esecuzione'   # una fase (finale o intermedia) ha iniziato la lavorazione: l'OP non è più solo "rilasciato"
    _audit(o, 'EVENTO_CONSUNTIVO', f'componente={codice_lavorato}; fase={fase_nome}; buoni={good}; scarto={scrap}; minuti={tempo}', event_id)

    # Scarico automatico giacenza Iron Wood in proporzione ai pezzi buoni
    # appena consuntivati — SOLO alla PRIMA fase del ciclo di questo codice
    # (vedi _e_prima_fase_del_ciclo): un pezzo che passa da più fasi (es.
    # prima piegato poi forato) esiste come semilavorato UNA volta sola, non
    # una volta per ogni fase dichiarata. Per il prodotto finito: esplode
    # l'INTERA distinta (nessun netting qui, solo la quantità reale
    # consumata) e scarica ogni componente toccato, poi carica il PRODOTTO
    # FINITO a magazzino. Per un componente intermedio: scarica solo la SUA
    # distinta diretta (un livello) e carica LUI STESSO a magazzino come
    # semilavorato pronto. In entrambi i casi si registra comunque la
    # varianza di lavorazione (tempo reale vs standard) per OGNI fase
    # dichiarata — quella è per costruzione specifica di ogni singola fase,
    # non va mai saltata.
    prima_fase = _e_prima_fase_del_ciclo(codice_lavorato, fase_nome)
    # BUG CORRETTO: quando si completa la produzione del CODICE PADRE
    # (avanza_op=True, codice_lavorato == codice_articolo — l'esatta
    # dichiarazione di "fine produzione" che chiude l'OP), il carico a
    # GiacenzaWood del prodotto finito finiva nella STESSA giacenza che
    # alimenta "Finiti IW" sul Kanban — che invece deve rappresentare SOLO
    # merce rientrata dalla verniciatura/zincatura ESTERNA via DDT
    # confermato, mai la produzione interna grezza appena completata. Quel
    # dato resta comunque visibile tramite "Grezzo IW" (_grezzo_iw_per_codici,
    # letto direttamente dalle dichiarazioni approvate) — qui semplicemente
    # non tocchiamo più GiacenzaWood per il prodotto finito in questo caso
    # specifico. Per i semilavorati/componenti intermedi (codice_lavorato
    # diverso dal codice articolo) il carico resta invariato: quello
    # rappresenta davvero scorta fisica di un pezzo pronto, non il prodotto
    # finito in attesa di trattamento esterno.
    carica_prodotto_finito = not (codice_lavorato == o.codice_articolo and avanza_op)
    qta_tagliata = good + scrap  # il materiale si consuma per OGNI pezzo tagliato, buono o scarto
    avviso_magazzino = None
    if qta_tagliata > 0 and prima_fase:
        try:
            consumi_calcolati, contestuali, legacy_bloccati = _calcola_consumi_standard(o, componente_finale, componente, qta_tagliata)
            consumi = consumi_override if consumi_override is not None else consumi_calcolati
            for cod, qta_consumata in consumi.items():
                if qta_consumata:
                    costo_corrente = _calcola_costo_standard(cod)['costo_totale']
                    _registra_movimento_giacenza(cod, -qta_consumata, 'scarico_produzione',
                                                  riferimento=o.codice,
                                                  note=f'Consuntivo {good} pz buoni + {scrap} pz scarto ({codice_lavorato})',
                                                  costo_unitario=costo_corrente)
                    _consuma_wip_multi_fase(cod, qta_consumata)
            # Isole one-piece-flow (DistintaBaseWood.contestuale=True, es.
            # FRONTE+RETRO di un cavalletto saldati insieme): questi figli non
            # sono MAI stock preesistente, nascono e si consumano nello stesso
            # istante del padre — si carica il fabbisogno e lo si scarica
            # subito dopo, così restano tracciati (costo, storico movimenti)
            # senza mai lasciare una giacenza fantasma né andare in negativo.
            # Non passa da consumi_override: è un comportamento automatico
            # legato al flag di distinta, non un valore che il capo reparto
            # corregge a mano nell'anteprima.
            for cod, qta_consumata in contestuali.items():
                if qta_consumata:
                    costo_corrente = _calcola_costo_standard(cod)['costo_totale']
                    _registra_movimento_giacenza(cod, qta_consumata, 'carico_produzione',
                                                  riferimento=o.codice,
                                                  note=(f'Assemblato contestualmente in {fase_nome} ({codice_lavorato}) '
                                                        f'— isola one-piece-flow, mai dichiarato a parte'),
                                                  costo_unitario=costo_corrente)
                    _registra_movimento_giacenza(cod, -qta_consumata, 'scarico_produzione',
                                                  riferimento=o.codice,
                                                  note=(f'Consuntivo {good} pz buoni + {scrap} pz scarto '
                                                        f'— assemblato contestualmente in {codice_lavorato}'),
                                                  costo_unitario=costo_corrente)
                    _consuma_wip_multi_fase(cod, qta_consumata)
        except Exception as e:
            # NON deve mai bloccare la registrazione del consuntivo — ma un
            # errore qui prima spariva nel nulla, senza traccia da nessuna
            # parte: ora finisce nei log e nell'audit dell'OP, così la
            # prossima volta si vede COSA è andato storto invece di doverlo
            # indovinare da un mancato scarico silenzioso.
            avviso_magazzino = f'Scarico materiale FALLITO: {e}'
            log(f'ERRORE scarico giacenza — OP {o.codice}, {codice_lavorato}, evento {event_id}: {e}')
            _audit(o, 'ERRORE_SCARICO_GIACENZA', f'{codice_lavorato}: {e}', event_id)
        else:
            if legacy_bloccati:
                # OP aperto prima del flag 'contestuale' e non ancora evaso/
                # autorizzato: il/i figlio/i sono stati scaricati con la
                # logica storica (stock preesistente presunto), NON con il
                # carico+scarico automatico — Angelo deve intervenire a mano
                # (registrare/verificare la giacenza di questi codici) o
                # autorizzare esplicitamente l'OP al nuovo comportamento.
                avviso_magazzino = (
                    f"Attenzione: {', '.join(sorted(set(legacy_bloccati)))} "
                    f"risultano 'contestuali' in distinta ma questo OP era già aperto prima "
                    f"dell'attivazione del flag e non è ancora evaso — trattati con la logica "
                    f"storica (nessun carico automatico). Serve una verifica manuale di Angelo "
                    f"sulla giacenza di questi codici, oppure l'autorizzazione esplicita dell'OP "
                    f"al nuovo comportamento (POST /api/ordini_produzione/{o.codice}/autorizza_contestuale)."
                )
                _audit(o, 'CONTESTUALE_LEGACY_BLOCCATO', f'{codice_lavorato}: {sorted(set(legacy_bloccati))}', event_id)

        try:
            costo = _calcola_costo_standard(codice_lavorato)
            if carica_prodotto_finito and good > 0:
                if costo['codici_senza_costo']:
                    nota_costo = (f'Consuntivo {good} pz buoni — ⚠️ COSTO INCOMPLETO: mancano prezzi per '
                                   f'{", ".join(sorted(costo["codici_senza_costo"]))} — totale sottostimato')
                else:
                    nota_costo = f'Consuntivo {good} pz buoni' + ('' if componente_finale else ' (semilavorato)')
                _registra_movimento_giacenza(codice_lavorato, good, 'carico_produzione',
                                              riferimento=o.codice, note=nota_costo,
                                              costo_unitario=costo['costo_totale'])
                # Segnala a MasterLogistic-WMS che c'è merce fisica pronta da
                # posizionare — "un potenziale punto di caricamento anche a
                # livello di dichiarazione di produzione la sera" (richiesta
                # esplicita di Mauri). Mai bloccante: se WMS non risponde, il
                # carico in giacenza qui sopra resta comunque valido — è un
                # arricchimento della tracciabilità fisica, non una
                # condizione per registrare la produzione.
                try:
                    segnala_semilavorato_da_allocare(codice_lavorato, good, centro_costo=fase_nome, semilavorato=not componente_finale)
                except MasterLogisticError as e:
                    log(f'AVVISO merce da allocare non segnalata — OP {o.codice}, {codice_lavorato}, evento {event_id}: {e}')
                except Exception as e:
                    log(f'ERRORE inatteso segnalazione merce da allocare — OP {o.codice}, {codice_lavorato}, evento {event_id}: {e}')
        except Exception as e:
            avviso_magazzino = (avviso_magazzino + ' | ' if avviso_magazzino else '') + f'Carico prodotto FALLITO: {e}'
            log(f'ERRORE carico giacenza — OP {o.codice}, {codice_lavorato}, evento {event_id}: {e}')
            _audit(o, 'ERRORE_CARICO_GIACENZA', f'{codice_lavorato}: {e}', event_id)

    # WIP Station AUTOMATICA (richiesta Mauri, 03/10/2026: "le WIP devono
    # essere automatiche mica manuali") — SEMPRE per ogni fase dichiarata,
    # indipendentemente da _e_prima_fase_del_ciclo: ogni dichiarazione
    # sposta fisicamente dei pezzi da una fase del ciclo alla successiva
    # (vedi _avanza_wip_fase_automatico). Da qui in avanti un codice
    # multi-fase non richiede più nessun inserimento manuale — resta
    # manuale SOLO la giacenza che esisteva GIÀ prima di questa modifica
    # (es. i 287 PINXTT110 del caso segnalato), perché per quella il
    # sistema non ha mai registrato a che fase fosse arrivata.
    _avanza_wip_fase_automatico(codice_lavorato, fase_nome, good, scrap)

    # Varianza di lavorazione: SEMPRE per ogni fase dichiarata (tempo
    # reale vs standard), indipendentemente da _e_prima_fase_del_ciclo — a
    # differenza di scarico/carico materiali, ogni fase ha il proprio tempo
    # standard e va sempre tracciata, anche quella successiva alla prima.
    if tempo > 0:
        try:
            riga_ciclo = (CicloLavoroWood.query.filter_by(codice=codice_lavorato)
                          .join(CicloLavoroWood.centro_costo)
                          .filter(db.func.lower(CentroCostoWood.nome) == fase_nome.lower())
                          .first())
            # Apprendimento produttività: SEMPRE (anche con good=0, es. un
            # turno interrotto da una pausa dove alla ripresa non è ancora
            # uscito nessun pezzo buono) — quei minuti sono comunque tempo
            # speso su quella commessa e DEVONO rallentare la produttività
            # calcolata, altrimenti la stima del tempo residuo per finirla
            # (Cruscotto KPI) resta ottimisticamente cieca alle pause reali.
            # La Varianza di Produzione (costo per pezzo) invece resta
            # legata a good>0: non ha senso calcolare una varianza "a pezzo"
            # quando i pezzi sono zero.
            if riga_ciclo and not riga_ciclo.produttivita_oraria_manuale:
                riga_ciclo.produttivita_pezzi_osservati = (riga_ciclo.produttivita_pezzi_osservati or 0) + good
                riga_ciclo.produttivita_minuti_osservati = (riga_ciclo.produttivita_minuti_osservati or 0) + tempo
                if riga_ciclo.produttivita_minuti_osservati >= 15:  # almeno 15 minuti di storico prima di fidarsi
                    riga_ciclo.produttivita_oraria = round(
                        riga_ciclo.produttivita_pezzi_osservati / (riga_ciclo.produttivita_minuti_osservati / 60), 3)

            if good > 0 and riga_ciclo and riga_ciclo.produttivita_oraria:
                fase_congelata = None
                if componente_finale:
                    legame = LegameCostoStandardOrdineWood.query.get(o.codice)
                    if legame and legame.costo_standard_versione_id:
                        fase_congelata = (CostoStandardVersioneFaseWood.query
                                          .filter_by(versione_id=legame.costo_standard_versione_id)
                                          .filter(db.func.lower(CostoStandardVersioneFaseWood.nome_reparto) == fase_nome.lower())
                                          .first())
                # Per i componenti intermedi non esiste ancora uno snapshot di
                # costo standard congelato dedicato: si usano le tariffe
                # CORRENTI sia per lo standard sia per il reale (varianza di
                # tariffa sempre 0 in quel caso — solo efficienza è significativa).

                produttivita_std = fase_congelata.produttivita_oraria_congelata if fase_congelata else riga_ciclo.produttivita_oraria
                tariffa_macchina_std = fase_congelata.costo_orario_congelato if fase_congelata else (riga_ciclo.centro_costo.costo_orario or 0)
                tariffa_mdo_std = fase_congelata.tariffa_manodopera_congelata if fase_congelata else (riga_ciclo.centro_costo.tariffa_manodopera_diretta_oraria or 0)
                tariffa_macchina_reale = riga_ciclo.centro_costo.costo_orario or 0     # sempre quella corrente
                tariffa_mdo_reale = riga_ciclo.centro_costo.tariffa_manodopera_diretta_oraria or 0

                tempo_standard_min = (good / produttivita_std) * 60 if produttivita_std else 0
                ore_standard = tempo_standard_min / 60
                ore_reali_masterwork = (ManodoperaRealeWood.query
                                        .filter_by(ordine_produzione_id=o.id, fonte='masterwork')
                                        .filter(ManodoperaRealeWood.ore_reali.isnot(None))
                                        .order_by(ManodoperaRealeWood.creato_il.desc()).first())
                ore_reali = ore_reali_masterwork.ore_reali if ore_reali_masterwork else tempo / 60

                costo_standard_lav = ore_standard * tariffa_macchina_std
                costo_reale_lav = ore_reali * tariffa_macchina_reale
                costo_standard_mdo = ore_standard * tariffa_mdo_std
                costo_reale_mdo = ore_reali * tariffa_mdo_reale

                var_tariffa_lav = varianza_tariffa(tariffa_macchina_reale, tariffa_macchina_std, ore_reali)
                var_tariffa_mdo = varianza_tariffa(tariffa_mdo_reale, tariffa_mdo_std, ore_reali)

                db.session.add(VarianzaProduzioneWood(
                    op_code=o.codice, codice_articolo=codice_lavorato, fase=fase_nome, quantita=good,
                    tempo_standard_minuti=round(tempo_standard_min, 2), tempo_reale_minuti=tempo,
                    costo_standard_lavorazione=round(costo_standard_lav, 4),
                    costo_reale_lavorazione=round(costo_reale_lav, 4),
                    costo_standard_manodopera=round(costo_standard_mdo, 4),
                    costo_reale_manodopera=round(costo_reale_mdo, 4),
                    varianza=round(costo_reale_lav - costo_standard_lav, 4),
                    varianza_manodopera=round(costo_reale_mdo - costo_standard_mdo, 4),
                    varianza_tariffa_lavorazione=round(var_tariffa_lav, 4) if fase_congelata else 0,
                    varianza_tariffa_manodopera=round(var_tariffa_mdo, 4) if fase_congelata else 0,
                    event_id=event_id,
                ))
        except Exception:
            pass  # nessuna varianza registrabile (fase non abbinabile) non deve bloccare il consuntivo

    # Contapieghe automatico matrice/contromatrice — SEMPRE per ogni fase di
    # Piega/Curvatubi dichiarata (indipendentemente da prima_fase, come la
    # Varianza sopra: l'usura fisica dello stampo avviene ad ogni colpo
    # pressa, non solo alla prima fase del ciclo del codice). Buoni+scarto:
    # uno scarto consuma comunque un colpo pressa quanto un pezzo buono —
    # manutenzione preventiva e prevenzione non conformità sull'usura.
    qta_pieghe = good + scrap
    if qta_pieghe > 0 and any(k in fase_nome.lower() for k in ('piega', 'curva')):
        try:
            scheda_piega = ParametriLavorazioneWood.query.get(codice_lavorato)
            if scheda_piega:
                if scheda_piega.matrice_id:
                    matrice = MatriceWood.query.get(scheda_piega.matrice_id)
                    if matrice:
                        matrice.contapieghe = (matrice.contapieghe or 0) + qta_pieghe
                if scheda_piega.contromatrice_id:
                    contromatrice = ContromatriceWood.query.get(scheda_piega.contromatrice_id)
                    if contromatrice:
                        contromatrice.contapieghe = (contromatrice.contapieghe or 0) + qta_pieghe
        except Exception:
            pass  # mai bloccare il consuntivo per un contatore di manutenzione

    # ── Mappatura WIP per centro di costo (fase 2) — vedi masterlogistic_
    # client.py e warehouse/ lato MasterLogistic-WMS. "Il materiale non va
    # mai lasciato nel limbo": ogni fase dichiarata sposta il codice nella
    # zona WIP di QUESTO centro di costo (fase_nome è già il nome del
    # centro di costo in questo codebase, vedi CentroCostoWood più sopra),
    # a meno che non sia l'ULTIMA fase del ciclo di questo specifico
    # codice — in quel caso il pezzo è pronto (semilavorato o finito) e
    # esce dal tracciamento WIP, non è più "in lavorazione da qualche
    # parte". Chiamata per OGNI fase (non solo la prima, a differenza dello
    # scarico materiali sopra): la posizione fisica cambia a ogni passaggio
    # di reparto, indipendentemente da quando si consuma il materiale.
    # Mai bloccante: se MasterLogistic-WMS non risponde, il consuntivo
    # resta comunque valido — la mappatura fisica è un arricchimento
    # informativo, non una condizione per registrare la produzione.
    if qta_tagliata > 0:
        try:
            ultima_fase_di_questo_codice = _e_ultima_fase_del_ciclo(codice_lavorato, fase_nome)
            if ultima_fase_di_questo_codice:
                rimuovi_ubicazione_wip(codice_lavorato)
            else:
                assegna_ubicazione_wip(codice_lavorato, fase_nome)
        except MasterLogisticError as e:
            log(f'AVVISO mappatura WIP non aggiornata — OP {o.codice}, {codice_lavorato}, evento {event_id}: {e}')
        except Exception as e:
            log(f'ERRORE inatteso mappatura WIP — OP {o.codice}, {codice_lavorato}, evento {event_id}: {e}')

    return avviso_magazzino


@pp_bp.post('/api/pp/events')
def api_evento():
    auth = _api_auth()
    if auth: return auth
    d = request.get_json(silent=True) or {}
    required = ('event_id', 'op_code', 'fase', 'timestamp')
    if any(not str(d.get(k, '')).strip() for k in required): return jsonify(ok=False, error='Campi obbligatori: '+', '.join(required)), 400
    if EventoConsuntivoPP.query.filter_by(event_id=str(d['event_id']).strip()).first(): return jsonify(ok=True, deduplicated=True), 200
    try:
        ts = datetime.fromisoformat(str(d['timestamp']).replace('Z', '+00:00')).replace(tzinfo=None)
        good = _integer(d.get('pezzi_buoni', 0), 'Pezzi buoni'); scrap = _integer(d.get('pezzi_scarto', 0), 'Scarto')
        tempo = _integer(d.get('tempo_minuti', d.get('tempo', 0)), 'Tempo')
        o = OrdineProduzione.query.filter_by(codice=str(d['op_code']).strip()).with_for_update().first()
        if not o: return jsonify(ok=False, error='OP non trovato'), 404
        if not _is_carpenteria(o.asa) or o.stato not in ('Rilasciato','In esecuzione'):
            return jsonify(ok=False, error='OP non attivo o non disponibile per Carpenteria Propria'), 409

        # MasterWork conosce lo stesso pezzo con un codice SUO (es. 'S-14-A'),
        # diverso dal codice usato qui in IronProduction (es. 'M16-SRI') per
        # distinta base/ciclo di lavoro — senza tradurlo, nessun componente
        # della distinta corrisponderebbe MAI e l'evento non farebbe avanzare
        # l'OP né scaricare i materiali giusti. Vedi Parametri di Lavorazione
        # → Corrispondenze MasterWork per gestire le associazioni.
        componente_raw = str(d['componente']).strip() if d.get('componente') else None
        # BUG REALE TROVATO E CORRETTO (segnalato con screenshot: la
        # dichiarazione MasterWork per 30 pezzi mostrava 'COMPONENTE:
        # OP-2026-000046' invece del codice prodotto 'S-14' — confermato
        # dall'evento arrivato con componente='OP-2026-000046' letterale,
        # non vuoto): due problemi in cascata.
        #
        # 1) Il fix precedente (v. commit sul componente mancante) usava
        #    o.codice come ripiego — ma o.codice è il NUMERO DELLA
        #    COMMESSA ('OP-2026-000046'), non il codice prodotto. Il campo
        #    giusto è o.codice_articolo ('S-14'). Non si era notato prima
        #    perché nel primo test MasterWork aveva mandato 'S-14'
        #    direttamente (componente_raw non era vuoto quella volta, il
        #    ripiego non è mai scattato).
        #
        # 2) In questo caso MasterWork manda letteralmente il numero della
        #    commessa come componente (non vuoto) — quindi il controllo
        #    'if not componente_raw' da solo non basta: va trattato come
        #    'nessun componente specifico' anche quando componente_raw
        #    COINCIDE col numero della commessa stessa (non porta nessuna
        #    informazione distintiva in più rispetto a saperlo già).
        if not componente_raw or componente_raw == o.codice:
            componente_raw = o.codice_articolo
        bersagli = _bersagli_masterwork(componente_raw, str(d['fase']).strip())

        for i, (componente, coeff) in enumerate(bersagli):
            good_i = round(good * coeff) if coeff != 1.0 else good
            scrap_i = round(scrap * coeff) if coeff != 1.0 else scrap
            # Il tempo macchina/manodopera è UN solo evento fisico condiviso
            # da tutti i bersagli — attribuito solo al primo, mai duplicato
            # né diviso (diversamente dai pezzi, che ciascun bersaglio
            # riceve per intero secondo il proprio coefficiente).
            tempo_i = tempo if i == 0 else 0
            event_id_i = str(d['event_id']).strip() if i == 0 else f"{str(d['event_id']).strip()}-mw{i}"
            _registra_evento_con_ripartizione(o, str(d['fase']).strip(), ts, good_i, scrap_i, tempo_i, event_id_i,
                                         componente=componente,
                                         operatore=(str(d['operatore']).strip() if d.get('operatore') else None))
        db.session.commit(); return jsonify(ok=True, deduplicated=False, ordine=_ordine(o)), 201
    except ValueError as exc: return jsonify(ok=False, error=str(exc)), 400
    except IntegrityError:
        db.session.rollback(); return jsonify(ok=True, deduplicated=True), 200


@pp_bp.post('/api/pp/events/correggi')
def api_evento_correggi():
    """
    Correzione di una dichiarazione GIA' inviata da MasterWork — es. Angelo
    corregge in Anomalie Settimanali una riga di lavoro le cui ore/pezzi
    erano sbagliati (l'operaio andava in pausa senza segnare, poi
    dichiarava tutto alla fine). La correzione locale in MasterWork
    (api_correggi_lavoro) NON arriva mai qui da sola: questo endpoint è il
    pulsante esplicito che Angelo preme per sincronizzarla.

    ANNULLA per intero l'evento originale (stesso storno usato dall'Area
    Capo di IronProduction — quantità OP, giacenza, tempo, varianza, tutto
    ripristinato come se non fosse mai stato dichiarato), poi REGISTRA da
    zero la versione corretta con gli STESSI passaggi di /api/pp/events
    (stessa tolleranza fase, stessa traduzione codice via
    MappaCodiceMasterWork) — mai un aggiustamento differenziale: più
    sicuro rifare la dichiarazione da capo con i numeri giusti che provare
    a calcolare la sola differenza.

    Se l'evento originale non viene trovato (già stornato, mai arrivato,
    o l'event_id è sbagliato), l'operazione si FERMA con un errore
    esplicito — un pulsante di correzione non deve mai "silenziosamente"
    limitarsi a registrare comunque una dichiarazione nuova quando
    l'obiettivo dichiarato è sostituirne una esistente: se l'originale non
    c'è, MasterWork/Angelo devono saperlo per decidere loro come procedere,
    non scoprirlo dopo da un doppio conteggio.
    """
    auth = _api_auth()
    if auth: return auth
    d = request.get_json(silent=True) or {}
    required = ('event_id_originale', 'nuovo_event_id', 'op_code', 'fase', 'timestamp')
    if any(not str(d.get(k, '')).strip() for k in required):
        return jsonify(ok=False, error='Campi obbligatori: ' + ', '.join(required)), 400
    try:
        ts = datetime.fromisoformat(str(d['timestamp']).replace('Z', '+00:00')).replace(tzinfo=None)
        good = _integer(d.get('pezzi_buoni', 0), 'Pezzi buoni'); scrap = _integer(d.get('pezzi_scarto', 0), 'Scarto')
        tempo = _integer(d.get('tempo_minuti', d.get('tempo', 0)), 'Tempo')
        o = OrdineProduzione.query.filter_by(codice=str(d['op_code']).strip()).with_for_update().first()
        if not o:
            return jsonify(ok=False, error='OP non trovato'), 404

        event_id_orig = str(d['event_id_originale']).strip()
        e_originale = EventoConsuntivoPP.query.filter_by(event_id=event_id_orig).first()
        if not e_originale:
            return jsonify(ok=False, error=(
                f"Evento originale '{event_id_orig}' non trovato — potrebbe essere già stato "
                f"stornato, o non essere mai arrivato a IronProduction. Nessuna correzione "
                f"applicata: verifica prima di riprovare, per evitare un doppio conteggio."
            )), 404
        if e_originale.op_code != o.codice:
            return jsonify(ok=False, error=(
                f"L'evento originale appartiene all'OP {e_originale.op_code}, non a {o.codice} — "
                f"correzione rifiutata per sicurezza."
            )), 409

        # Un evento MasterWork mappato su PIÙ bersagli (vedi _bersagli_
        # masterwork) genera più righe EventoConsuntivoPP: la prima con
        # l'event_id originale, le altre con suffisso '-mwN'. Stornarle
        # tutte, non solo la prima, altrimenti i bersagli aggiuntivi
        # resterebbero applicati due volte dopo la correzione.
        eventi_da_stornare = [e_originale] + EventoConsuntivoPP.query.filter(
            EventoConsuntivoPP.event_id.like(f'{event_id_orig}-mw%'),
            EventoConsuntivoPP.op_code == o.codice).all()
        for e in eventi_da_stornare:
            _storna_evento_consuntivo(e, o)
        db.session.flush()   # l'event_id originale si libera PRIMA di registrare il nuovo, in caso combaci

        componente_raw = str(d['componente']).strip() if d.get('componente') else None
        # Stesso fix di /api/pp/events poco sopra: o.codice è il numero
        # della commessa, non il prodotto — va usato o.codice_articolo, e
        # va trattato come 'nessun componente' anche quando MasterWork
        # manda letteralmente il numero della commessa come componente.
        if not componente_raw or componente_raw == o.codice:
            componente_raw = o.codice_articolo
        bersagli = _bersagli_masterwork(componente_raw, str(d['fase']).strip())

        nuovo_event_id = str(d['nuovo_event_id']).strip()
        # CORREZIONE VOLUTA: ogni dichiarazione corretta resta SEMPRE in
        # stand-by, senza eccezioni — anche quando quella che sostituisce
        # era già approvata. Il bug reale trovato prima (correggere una
        # dichiarazione la retrocedeva sempre in stand-by, facendo
        # sparire pezzi già mossi) sembrava suggerire "eredita
        # l'approvazione dall'originale" — ma quello sarebbe SBAGLIATO
        # nell'altro verso: se il numero corretto è ESSO STESSO
        # sbagliato (es. scritto 120 al posto di 20), ereditare
        # l'approvazione vorrebbe dire applicarlo SUBITO senza che
        # Angelo veda mai il nuovo numero — perderebbe proprio la
        # possibilità di non approvarlo. Una correzione È un nuovo
        # numero: merita SEMPRE un occhio umano fresco, non l'eredità di
        # un'approvazione data su un numero diverso. Il problema del
        # "pezzi persi in stand-by dimenticato" si risolve rendendo
        # affidabile la SINCRONIZZAZIONE (fatta ora in automatico da
        # MasterWork, non più un pulsante manuale da ricordarsi) — non
        # saltando la revisione della Direzione.
        avvisi_magazzino = []
        for i, (componente, coeff) in enumerate(bersagli):
            good_i = round(good * coeff) if coeff != 1.0 else good
            scrap_i = round(scrap * coeff) if coeff != 1.0 else scrap
            tempo_i = tempo if i == 0 else 0
            event_id_i = nuovo_event_id if i == 0 else f'{nuovo_event_id}-mw{i}'
            avvisi_magazzino += _registra_evento_con_ripartizione(
                o, str(d['fase']).strip(), ts, good_i, scrap_i, tempo_i, event_id_i,
                componente=componente,
                operatore=(str(d['operatore']).strip() if d.get('operatore') else None),
                approvato_direzione=False)
        db.session.commit()
        log(f"Correzione da MasterWork applicata: OP {o.codice}, evento originale {event_id_orig} "
            f"stornato e sostituito da {nuovo_event_id} ({good} buoni, {scrap} scarto, {tempo} min)")
        return jsonify(ok=True, evento_originale_stornato=event_id_orig, nuovo_event_id=nuovo_event_id,
                        avviso_magazzino=(avvisi_magazzino[0] if avvisi_magazzino else None), ordine=_ordine(o)), 200
    except ValueError as exc:
        db.session.rollback()
        return jsonify(ok=False, error=str(exc)), 400
    except IntegrityError:
        db.session.rollback()
        return jsonify(ok=False, error=(
            "Il nuovo event_id risulta già registrato — probabile doppio invio. "
            "Nessuna correzione applicata."
        )), 409
    except Exception as exc:
        db.session.rollback()
        return jsonify(ok=False, error=f'Errore durante la correzione: {exc}'), 500


@pp_bp.get('/api/mappa-codici-masterwork/ricerca-catalogo')
def api_mappa_codici_masterwork_ricerca_catalogo():
    """
    Widget di ricerca intelligente per il campo 'Codice MasterWork'
    dell'associazione (Parametri di Lavorazione → Corrispondenze Codici
    MasterWork): cerca nel VERO catalogo articoli di MasterWork
    (anagrafica_articoli), non solo tra le corrispondenze già create —
    quella ricerca (vedi api_ricerca_mappa_codici_masterwork in
    blueprints/magazzino/routes.py) è utile per riconoscere un codice
    riusato, ma dà 'nessuna corrispondenza' per qualunque codice mai
    mappato prima, anche se esiste benissimo in MasterWork.

    Ogni risultato include le fasi in cui MasterWork lavora quel codice
    (mostrate come contesto per riconoscere il pezzo giusto) — il valore
    da associare resta il solo codice_interno.
    """
    q = (request.args.get('q') or '').strip()
    if len(q) < 2:
        return jsonify([])
    url = current_app.config.get('MASTERWORK_URL', '').rstrip('/')
    token = current_app.config.get('PP_API_TOKEN', '')
    if not url or not token:
        return jsonify({'errore': True, 'messaggio': 'Integrazione MasterWork non configurata (MASTERWORK_URL/PP_API_TOKEN mancanti)'}), 503
    try:
        r = requests.get(f'{url}/api/anagrafica_articoli/ricerca', params={'q': q},
                          headers={'Authorization': f'Bearer {token}'}, timeout=8)
        r.raise_for_status()
        return jsonify(r.json())
    except requests.exceptions.RequestException as e:
        return jsonify({'errore': True, 'messaggio': f'MasterWork irraggiungibile: {e}'}), 502


@pp_bp.get('/api/mappa-codici-masterwork/fasi-per-codice')
def api_mappa_codici_masterwork_fasi_per_codice():
    """
    Le fasi REALI di un codice MasterWork esatto — per il menu a tendina
    'Fase' accanto al campo 'Codice MasterWork': niente testo libero (un
    errore di battitura romperebbe l'abbinamento in silenzio), solo le
    fasi in cui quel codice viene davvero lavorato su MasterWork.
    """
    codice = (request.args.get('codice') or '').strip()
    if not codice:
        return jsonify([])
    url = current_app.config.get('MASTERWORK_URL', '').rstrip('/')
    token = current_app.config.get('PP_API_TOKEN', '')
    if not url or not token:
        return jsonify({'errore': True, 'messaggio': 'Integrazione MasterWork non configurata (MASTERWORK_URL/PP_API_TOKEN mancanti)'}), 503
    try:
        r = requests.get(f'{url}/api/anagrafica_articoli/fasi-per-codice', params={'codice': codice},
                          headers={'Authorization': f'Bearer {token}'}, timeout=8)
        r.raise_for_status()
        return jsonify(r.json())
    except requests.exceptions.RequestException as e:
        return jsonify({'errore': True, 'messaggio': f'MasterWork irraggiungibile: {e}'}), 502


@pp_bp.get('/api/mappa-codici-masterwork')
def api_mappa_codici_masterwork_lista():
    righe = MappaCodiceMasterWork.query.order_by(MappaCodiceMasterWork.codice_ironproduction).all()
    return jsonify([{
        'id': m.id, 'codice_ironproduction': m.codice_ironproduction,
        'codice_masterwork': m.codice_masterwork, 'fase_masterwork': m.fase_masterwork, 'note': m.note,
    } for m in righe])


@pp_bp.post('/api/mappa-codici-masterwork')
def api_mappa_codici_masterwork_crea():
    """
    Crea un'associazione codice MasterWork -> codice IronProduction.
    'fase_masterwork' è FACOLTATIVA: lasciarla vuota crea una mappa
    GENERICA (vale per qualunque fase di quel codice — comportamento
    tradizionale, per i codici a fase unica). Se lo stesso
    codice_masterwork ha PIU' fasi che vanno a componenti DIVERSI della
    distinta base (es. 'PINX110' — Fase A/B/C su PINX110-A/PINX110-B/
    PINX110), va creata UNA mappa per ciascuna fase, valorizzando
    fase_masterwork di volta in volta con l'esatta fase da distinguere.
    """
    d = request.get_json(force=True)
    codice_ip = (d.get('codice_ironproduction') or '').strip()
    codice_mw = (d.get('codice_masterwork') or '').strip()
    fase_mw = (d.get('fase_masterwork') or '').strip() or None
    if not codice_ip or not codice_mw:
        return jsonify(ok=False, error='Servono entrambi i codici'), 400
    if fase_mw:
        if MappaCodiceMasterWork.query.filter_by(codice_masterwork=codice_mw, fase_masterwork=fase_mw).first():
            return jsonify(ok=False, error=f'"{codice_mw}" con fase "{fase_mw}" è già associato a un altro codice'), 409
    else:
        if MappaCodiceMasterWork.query.filter_by(codice_masterwork=codice_mw, fase_masterwork=None).first():
            return jsonify(ok=False, error=f'Il codice MasterWork "{codice_mw}" ha già una mappa generica (senza fase) — se questo codice ha più fasi verso componenti diversi, specifica la fase per distinguerle.'), 409
    m = MappaCodiceMasterWork(codice_ironproduction=codice_ip, codice_masterwork=codice_mw,
                               fase_masterwork=fase_mw, note=(d.get('note') or '').strip())
    db.session.add(m)
    db.session.commit()
    return jsonify(ok=True, id=m.id)


@pp_bp.delete('/api/mappa-codici-masterwork/<int:mid>')
def api_mappa_codici_masterwork_elimina(mid):
    m = MappaCodiceMasterWork.query.get_or_404(mid)
    db.session.delete(m)
    db.session.commit()
    return jsonify(ok=True)


# ══════════════════════════════════════════════════════════════════════════════
#  ANALISI COSTO / VARIANZE PER ORDINE DI PRODUZIONE — confronta lo standard
#  CONGELATO al rilascio (LegameCostoStandardOrdineWood) con l'effettivo
#  ricavato da: movimenti di scarico materiali valorizzati (MovimentoGiacenzaWood),
#  varianze di lavorazione già registrate ad ogni consuntivo (VarianzaProduzioneWood).
#  Dove un dato "vero" non è disponibile con l'architettura attuale, lo
#  dichiara esplicitamente invece di fingere un valore.
# ══════════════════════════════════════════════════════════════════════════════
@pp_bp.get('/ordini-produzione/<codice>/analisi-costo')
def pagina_analisi_costo(codice):
    return render_template('produzione_pp/analisi_costo.html', active='produzione_pp', codice=codice)


@pp_bp.get('/impostazioni-contabili')
def pagina_impostazioni_contabili():
    return render_template('produzione_pp/impostazioni_contabili.html', active='impostazioni_contabili')


def _analisi_costo_ordine_dict(o):
    """
    Calcolo COMPLETO standard-vs-effettivo per un OP (già recuperato e
    validato dal chiamante): unica fonte di verità, usata sia dalla route
    JSON /analisi-costo sia dalla generazione dei movimenti contabili
    (_genera_movimenti_contabili_ordine) — così i numeri del report e quelli
    scritti in contabilità sono SEMPRE gli stessi. Ritorna un dict "grezzo"
    (senza jsonify) con tutti i campi già usati dal report.
    """

    limiti = []

    # ── Standard congelato al rilascio ──────────────────────────────────
    legame = LegameCostoStandardOrdineWood.query.get(o.codice)
    versione = legame.versione if legame else None
    if not versione:
        limiti.append('Nessuna versione di Costo Standard agganciata a questo OP (probabilmente non ancora rilasciato, '
                       'o l\'aggancio non è riuscito): i confronti sotto usano 0 come standard e vanno considerati inattendibili.')
        std_unit = {'costo_materiali': 0, 'costo_lavorazione': 0, 'costo_manodopera': 0, 'costo_overhead': 0, 'costo_totale': 0}
        versione_info = None
    else:
        std_unit = {'costo_materiali': versione.costo_materiali, 'costo_lavorazione': versione.costo_lavorazione,
                    'costo_manodopera': versione.costo_manodopera,
                    'costo_overhead': versione.costo_overhead, 'costo_totale': versione.costo_totale}
        versione_info = {'versione': versione.versione, 'calcolato_il': versione.calcolato_il.strftime('%d/%m/%Y %H:%M') if versione.calcolato_il else None,
                          'completo': versione.completo, 'codici_senza_costo': versione.codici_senza_costo.split(',') if versione.codici_senza_costo else []}
        if not versione.completo:
            limiti.append(f'Lo standard agganciato (versione {versione.versione}) era già incompleto al momento del rilascio '
                           f'(mancava il prezzo di: {", ".join(versione.codici_senza_costo.split(","))}) — i totali standard sotto sono sottostimati.')

    qta_buona = o.qta_buona or 0
    qta_scarto = o.qta_scarto or 0

    std_materiali_tot = round(std_unit['costo_materiali'] * qta_buona, 2)
    std_lavorazione_tot = round(std_unit['costo_lavorazione'] * qta_buona, 2)
    std_manodopera_tot = round(std_unit['costo_manodopera'] * qta_buona, 2)
    std_overhead_tot = round(std_unit['costo_overhead'] * qta_buona, 2)
    std_totale_tot = round(std_unit['costo_totale'] * qta_buona, 2)
    std_totale_pianificato = round(std_unit['costo_totale'] * (o.qta_pianificata or 0), 2)

    # ── Materiali effettivi (dai movimenti di scarico valorizzati) ──────
    movimenti = (MovimentoGiacenzaWood.query
                 .filter_by(riferimento=o.codice, tipo='scarico_produzione').all())
    per_componente = {}
    materiali_senza_costo = set()
    for m in movimenti:
        riga = per_componente.setdefault(m.codice, {'quantita': 0.0, 'valore': 0.0, 'valore_disponibile': True})
        riga['quantita'] += abs(m.quantita or 0)
        if m.costo_unitario is None:
            riga['valore_disponibile'] = False
            materiali_senza_costo.add(m.codice)
        else:
            riga['valore'] += (m.valore or 0)

    eff_materiali_tot = round(sum(r['valore'] for r in per_componente.values()), 2)
    if materiali_senza_costo:
        limiti.append(f'Movimenti di scarico senza costo registrato (dati precedenti a questa funzione) per: '
                       f'{", ".join(sorted(materiali_senza_costo))} — il loro valore NON è incluso nel totale effettivo materiali, che quindi è sottostimato.')
    if not movimenti:
        limiti.append('Nessun movimento di scarico materiali trovato per questo OP: il costo effettivo materiali è 0 per mancanza di dati, non perché sia davvero zero.')

    # Dettaglio quantità/prezzo per componente — usa lo snapshot CONGELATO
    # (CostoStandardVersioneDettaglioWood) legato alla stessa versione dello
    # standard usato sopra: quantità e prezzo sono esattamente quelli in
    # vigore al momento del rilascio, quindi la somma delle varianze per
    # componente riconcilia sempre col totale materiali qui sopra.
    dettaglio_materiali = []
    if per_componente or versione:
        dettaglio_standard = {}
        if versione:
            for det in CostoStandardVersioneDettaglioWood.query.filter_by(versione_id=versione.id).all():
                dettaglio_standard[det.codice_componente] = det
        tutti_i_codici = set(per_componente.keys()) | set(dettaglio_standard.keys())
        for cod in sorted(tutti_i_codici):
            riga_eff = per_componente.get(cod)
            det_std = dettaglio_standard.get(cod)
            qty_standard = round(det_std.quantita_standard * qta_buona, 4) if det_std else None
            prezzo_standard = det_std.prezzo_standard_unitario if det_std else None
            qty_effettiva = round(riga_eff['quantita'], 4) if riga_eff else 0.0
            prezzo_effettivo = (round(riga_eff['valore'] / riga_eff['quantita'], 4)
                                 if riga_eff and riga_eff['valore_disponibile'] and riga_eff['quantita'] else None)
            var_quantita = (round(varianza_quantita_materiale(qty_standard, qty_effettiva, prezzo_standard), 2)
                             if qty_standard is not None and prezzo_standard is not None else None)
            var_prezzo = (round(varianza_prezzo_materiale(prezzo_standard, prezzo_effettivo, qty_effettiva), 2)
                          if prezzo_effettivo is not None and prezzo_standard is not None else None)
            dettaglio_materiali.append({
                'codice': cod, 'quantita_standard': qty_standard, 'quantita_effettiva': qty_effettiva,
                'prezzo_standard': prezzo_standard, 'prezzo_effettivo': prezzo_effettivo,
                'valore_disponibile': bool(riga_eff and riga_eff['valore_disponibile']),
                'standard_disponibile': det_std is not None and prezzo_standard is not None,
                'varianza_quantita': var_quantita, 'varianza_prezzo': var_prezzo,
                'tipo': det_std.tipo if det_std else '',
            })
    if versione is None:
        limiti.append('Nessuno snapshot standard per componente disponibile (nessuna versione agganciata): '
                       'il dettaglio materiali sotto mostra solo i consumi effettivi, senza confronto.')

    # ── Lavorazione effettiva (da varianze già registrate ad ogni consuntivo) ──
    varianze_lav = VarianzaProduzioneWood.query.filter_by(op_code=o.codice).all()
    eff_lavorazione_tot = round(sum(v.costo_reale_lavorazione for v in varianze_lav), 2)
    std_lavorazione_da_eventi = round(sum(v.costo_standard_lavorazione for v in varianze_lav), 2)
    var_tariffa_lav_tot = round(sum(v.varianza_tariffa_lavorazione for v in varianze_lav), 2)
    var_efficienza_tot = round(sum(v.varianza - v.varianza_tariffa_lavorazione for v in varianze_lav), 2)
    eff_manodopera_tot = round(sum(v.costo_reale_manodopera for v in varianze_lav), 2)
    var_tariffa_mdo_tot = round(sum(v.varianza_tariffa_manodopera for v in varianze_lav), 2)
    var_efficienza_manodopera_tot = round(sum(v.varianza_manodopera - v.varianza_tariffa_manodopera for v in varianze_lav), 2)

    eventi = EventoConsuntivoPP.query.filter_by(op_code=o.codice).all()
    fasi_tracciate = {v.fase for v in varianze_lav}
    fasi_non_tracciate = sorted({e.fase for e in eventi if e.fase not in fasi_tracciate})
    if fasi_non_tracciate:
        limiti.append(f'Fasi consuntivate ma non abbinabili a un reparto del Ciclo di Lavoro (nome fase diverso dal nome '
                       f'reparto): {", ".join(fasi_non_tracciate)} — il loro tempo/costo NON è incluso nella lavorazione/manodopera effettiva.')
    versione_id_corrente = legame.costo_standard_versione_id if legame else None
    fasi_con_tariffa_congelata = ({f.nome_reparto.lower() for f in
                                   CostoStandardVersioneFaseWood.query.filter_by(versione_id=versione_id_corrente).all()}
                                  if versione_id_corrente else set())
    fasi_senza_tariffa_congelata = sorted({f for f in fasi_tracciate if f.lower() not in fasi_con_tariffa_congelata})
    if fasi_senza_tariffa_congelata:
        limiti.append(f'Varianza di tariffa non disponibile per: {", ".join(fasi_senza_tariffa_congelata)} — nessuna '
                       f'tariffa congelata trovata per quella fase al momento del rilascio (probabilmente il Costo '
                       f'Standard non era ancora stato ricalcolato con le tariffe attuali). La varianza mostrata per '
                       f'quella fase è quindi solo di tempo/efficienza.')

    # ── Scarto ──────────────────────────────────────────────────────────
    impatto_scarto = round(std_unit['costo_totale'] * qta_scarto, 2)

    # ── Overhead ─────────────────────────────────────────────────────────
    overhead_pct_corrente = _overhead_pct()
    eff_overhead_tot = round((eff_materiali_tot + eff_lavorazione_tot) * (overhead_pct_corrente / 100.0), 2)
    var_overhead = round(eff_overhead_tot - std_overhead_tot, 2)
    if versione and versione.overhead_pct_usata != overhead_pct_corrente:
        limiti.append(f'Aliquota overhead cambiata dopo il rilascio: era {versione.overhead_pct_usata}% allo standard, '
                       f'ora è {overhead_pct_corrente}% — parte della varianza overhead deriva da questo cambio, non da un vero scostamento operativo.')

    # ── Totali ───────────────────────────────────────────────────────────
    eff_totale_tot = round(eff_materiali_tot + eff_lavorazione_tot + eff_manodopera_tot + eff_overhead_tot, 2)
    var_materiali_tot = round(eff_materiali_tot - std_materiali_tot, 2)
    var_lavorazione_tot = round(eff_lavorazione_tot - std_lavorazione_tot, 2)
    var_manodopera_tot = round(eff_manodopera_tot - std_manodopera_tot, 2)
    var_totale = round(eff_totale_tot - std_totale_tot, 2)
    var_totale_pct = round((var_totale / std_totale_tot) * 100, 2) if std_totale_tot else None
    var_scarto_pct = round((qta_scarto / (qta_buona + qta_scarto)) * 100, 2) if (qta_buona + qta_scarto) else None

    # ── Soglie di allarme (configurabili) e segnalazioni automatiche ──────
    soglie = SogliaAllarmeVarianzaWood.query.first()
    if not soglie:
        soglie = SogliaAllarmeVarianzaWood()
        db.session.add(soglie); db.session.commit()

    def _pct(varr, std):
        return round((varr / std) * 100, 2) if std else None

    pct_materiali = _pct(var_materiali_tot, std_materiali_tot)
    pct_lavorazione = _pct(var_lavorazione_tot, std_lavorazione_tot)
    pct_manodopera = _pct(var_manodopera_tot, std_manodopera_tot)

    segnalazioni = []
    if pct_materiali is not None and abs(pct_materiali) >= soglie.soglia_materiali_pct:
        segnalazioni.append({'categoria': 'materiali', 'livello': 'sfavorevole' if var_materiali_tot > 0 else 'favorevole',
                              'messaggio': f'Varianza materiali {"+"if var_materiali_tot>0 else ""}{var_materiali_tot} € ({pct_materiali}%) oltre la soglia configurata di {soglie.soglia_materiali_pct}%'})
    if pct_lavorazione is not None and abs(pct_lavorazione) >= soglie.soglia_lavorazione_pct:
        segnalazioni.append({'categoria': 'lavorazione', 'livello': 'sfavorevole' if var_lavorazione_tot > 0 else 'favorevole',
                              'messaggio': f'Varianza lavorazione {"+"if var_lavorazione_tot>0 else ""}{var_lavorazione_tot} € ({pct_lavorazione}%) oltre la soglia configurata di {soglie.soglia_lavorazione_pct}%'})
    if pct_manodopera is not None and abs(pct_manodopera) >= soglie.soglia_manodopera_pct:
        segnalazioni.append({'categoria': 'manodopera', 'livello': 'sfavorevole' if var_manodopera_tot > 0 else 'favorevole',
                              'messaggio': f'Varianza manodopera {"+"if var_manodopera_tot>0 else ""}{var_manodopera_tot} € ({pct_manodopera}%) oltre la soglia configurata di {soglie.soglia_manodopera_pct}%'})
    if var_totale_pct is not None and abs(var_totale_pct) >= soglie.soglia_totale_pct:
        segnalazioni.append({'categoria': 'totale', 'livello': 'sfavorevole' if var_totale > 0 else 'favorevole',
                              'messaggio': f'Varianza totale commessa {"+"if var_totale>0 else ""}{var_totale} € ({var_totale_pct}%) oltre la soglia configurata di {soglie.soglia_totale_pct}%'})
    if var_scarto_pct is not None and var_scarto_pct >= soglie.soglia_scarto_pct:
        segnalazioni.append({'categoria': 'scarto', 'livello': 'sfavorevole',
                              'messaggio': f'Scarto {var_scarto_pct}% oltre la soglia configurata di {soglie.soglia_scarto_pct}%'})

    # ── Riepilogo manageriale in linguaggio naturale ──────────────────────
    riepilogo_manageriale = []
    materiali_peggiori = sorted([r for r in dettaglio_materiali if r['varianza_quantita']], key=lambda r: abs(r['varianza_quantita']), reverse=True)[:3]
    for r in materiali_peggiori:
        delta_q = round(r['quantita_effettiva'] - (r['quantita_standard'] or 0), 3)
        if delta_q:
            riepilogo_manageriale.append(
                f"Materiale {r['codice']} consumato {'oltre' if delta_q > 0 else 'sotto'} lo standard: "
                f"{'+' if delta_q > 0 else ''}{delta_q} — varianza {'sfavorevole' if r['varianza_quantita'] > 0 else 'favorevole'} € {r['varianza_quantita']}")
    if var_efficienza_tot:
        ore_delta = round(sum((v.tempo_reale_minuti - v.tempo_standard_minuti) for v in varianze_lav) / 60, 2)
        riepilogo_manageriale.append(
            f"Tempo di lavorazione {'superiore' if ore_delta > 0 else 'inferiore'} allo standard: "
            f"{'+' if ore_delta > 0 else ''}{ore_delta} ore — varianza {'sfavorevole' if var_efficienza_tot > 0 else 'favorevole'} € {var_efficienza_tot}")
    if var_totale:
        riepilogo_manageriale.append(
            f"Costo effettivo commessa {'superiore' if var_totale > 0 else 'inferiore'} al costo standard di € {abs(var_totale)}"
            + (f" ({var_totale_pct}%)" if var_totale_pct is not None else ''))
    if impatto_scarto:
        riepilogo_manageriale.append(f"Impatto economico dello scarto ({qta_scarto} pz): € {impatto_scarto}")
    if not riepilogo_manageriale:
        riepilogo_manageriale.append("Nessuno scostamento rilevante rispetto allo standard.")

    return dict(ok=True, codice=o.codice, codice_articolo=o.codice_articolo, stato=o.stato,
        qta_pianificata=o.qta_pianificata, qta_buona=qta_buona, qta_scarto=qta_scarto,
        data_rilascio=o.data_rilascio.strftime('%d/%m/%Y %H:%M') if o.data_rilascio else None,
        versione_standard=versione_info,
        standard={'materiali': std_materiali_tot, 'lavorazione': std_lavorazione_tot, 'manodopera': std_manodopera_tot,
                   'overhead': std_overhead_tot, 'totale': std_totale_tot, 'totale_su_pianificata': std_totale_pianificato,
                   'unitario': {'materiali': std_unit['costo_materiali'], 'lavorazione': std_unit['costo_lavorazione'],
                                'manodopera': std_unit['costo_manodopera'],
                                'overhead': std_unit['costo_overhead'], 'totale': std_unit['costo_totale']}},
        effettivo={'materiali': eff_materiali_tot, 'lavorazione': eff_lavorazione_tot, 'manodopera': eff_manodopera_tot,
                    'overhead': eff_overhead_tot, 'totale': eff_totale_tot},
        varianza={'materiali': var_materiali_tot, 'lavorazione': var_lavorazione_tot, 'manodopera': var_manodopera_tot,
                   'overhead': var_overhead, 'totale': var_totale, 'totale_pct': var_totale_pct,
                   'scarto_impatto': impatto_scarto, 'scarto_pct': var_scarto_pct,
                   'lavorazione_efficienza': var_efficienza_tot, 'manodopera_efficienza': var_efficienza_manodopera_tot,
                   'lavorazione_tariffa': var_tariffa_lav_tot, 'manodopera_tariffa': var_tariffa_mdo_tot},
        dettaglio_materiali=dettaglio_materiali,
        dettaglio_lavorazione=[{
            'fase': v.fase, 'tempo_standard_minuti': v.tempo_standard_minuti, 'tempo_reale_minuti': v.tempo_reale_minuti,
            'costo_standard': v.costo_standard_lavorazione, 'costo_reale': v.costo_reale_lavorazione, 'varianza': v.varianza,
            'costo_standard_manodopera': v.costo_standard_manodopera, 'costo_reale_manodopera': v.costo_reale_manodopera,
            'varianza_manodopera': v.varianza_manodopera,
            'varianza_tariffa_lavorazione': v.varianza_tariffa_lavorazione,
            'varianza_tariffa_manodopera': v.varianza_tariffa_manodopera,
        } for v in varianze_lav],
        soglie={'materiali_pct': soglie.soglia_materiali_pct, 'lavorazione_pct': soglie.soglia_lavorazione_pct,
                'manodopera_pct': soglie.soglia_manodopera_pct, 'totale_pct': soglie.soglia_totale_pct,
                'scarto_pct': soglie.soglia_scarto_pct},
        segnalazioni=segnalazioni,
        riepilogo_manageriale=riepilogo_manageriale,
        limiti=limiti,
    )


@pp_bp.get('/api/ordini-produzione/<codice>/analisi-costo')
def api_analisi_costo_ordine(codice):
    o = OrdineProduzione.query.filter_by(codice=codice).first()
    if not o:
        return jsonify(ok=False, error='Ordine di produzione non trovato'), 404
    return jsonify(**_analisi_costo_ordine_dict(o))


# ══════════════════════════════════════════════════════════════════════════════
#  MANODOPERA REALE — PLACEHOLDER in attesa dell'integrazione con MasterWork.
#  Oggi non c'è nessun collegamento automatico: queste API permettono solo di
#  inserire/consultare a mano un consuntivo ore con fonte='masterwork' per un
#  OP, che (se presente) viene già usato al posto del tempo auto-riportato
#  nel calcolo della varianza manodopera (vedi sopra). Quando l'integrazione
#  vera sarà collegata, basterà farla scrivere qui con fonte='masterwork'
#  invece di passare da un inserimento manuale.
# ══════════════════════════════════════════════════════════════════════════════

@pp_bp.route('/api/ordini_produzione/<int:oid>/manodopera_reale', methods=['GET'])
def api_lista_manodopera_reale(oid):
    OrdineProduzione.query.get_or_404(oid)
    righe = ManodoperaRealeWood.query.filter_by(ordine_produzione_id=oid).order_by(ManodoperaRealeWood.creato_il.desc()).all()
    return jsonify([{
        'id': r.id, 'ore_reali': r.ore_reali, 'fonte': r.fonte, 'note': r.note or '',
        'creato_il': r.creato_il.isoformat() if r.creato_il else None,
    } for r in righe])


@pp_bp.route('/api/ordini_produzione/<int:oid>/manodopera_reale', methods=['POST'])
def api_add_manodopera_reale(oid):
    OrdineProduzione.query.get_or_404(oid)
    d = request.get_json(force=True)
    try:
        ore_reali = float(d['ore_reali']) if d.get('ore_reali') not in (None, '') else None
    except (TypeError, ValueError):
        return jsonify({'errore': True, 'messaggio': 'Ore reali non valide'}), 400
    fonte = d.get('fonte') or 'placeholder'
    if fonte not in ('placeholder', 'masterwork'):
        return jsonify({'errore': True, 'messaggio': 'Fonte non valida'}), 400
    db.session.add(ManodoperaRealeWood(
        ordine_produzione_id=oid, ore_reali=ore_reali, fonte=fonte, note=(d.get('note') or '').strip(),
    ))
    db.session.commit()
    return jsonify({'ok': True})


# ══════════════════════════════════════════════════════════════════════════════
#  PREDISPOSIZIONE CONTABILE PER MASTERLEDGER (non ancora integrato)
#  ---------------------------------------------------------------
#  Questo modulo NON trasmette nulla a nessun sistema esterno: genera solo
#  righe strutturate in partita doppia a partire dagli stessi numeri già
#  mostrati in Analisi Costo (_analisi_costo_ordine_dict è l'unica fonte di
#  verità condivisa), pronte per una futura integrazione. Finché
#  MasterLedger non è collegato, l'unica "uscita" è l'export CSV qui sotto.
#
#  Logica di ogni riga generata (vedi _genera_movimenti_contabili_ordine):
#   - Consumo materiali: DARE Consumo materiali standard / AVERE Magazzino,
#     valorizzato a QUANTITÀ STANDARD × PREZZO STANDARD; le differenze reali
#     (quantità consumata ed eventuale prezzo diverso) finiscono su righe di
#     varianza separate, sempre in contropartita al Magazzino — così il
#     Magazzino si muove per il valore ESATTO realmente scaricato, mentre a
#     conto economico restano visibili standard e varianze separati.
#   - Lavorazione/manodopera: assorbimento a costo standard in Produzione in
#     Corso (WIP), con varianze di efficienza e tariffa separate.
#   - Chiusura: il prodotto finito entra a magazzino al costo standard pieno
#     (mai al costo effettivo), il residuo del WIP diventa Varianza di
#     Produzione — esattamente lo schema SAP richiesto.
# ══════════════════════════════════════════════════════════════════════════════

def _riga_varianza_contabile(rows, data, op, conti, voce_varianza, voce_contropartita, importo, causale, centro_costo='', tipo_varianza=''):
    """
    Aggiunge una coppia DARE/AVERE per una varianza: se importo > 0 (sfavorevole)
    la varianza va a DARE (costo aggiuntivo) e la contropartita ad AVERE;
    se importo < 0 (favorevole) è il contrario. Non scrive nulla se importo è ~0.
    """
    importo = round(importo, 2)
    if abs(importo) < 0.005:
        return
    conto_varianza = conti.get(voce_varianza, '')
    conto_contro = conti.get(voce_contropartita, '')
    if importo > 0:
        rows.append(MovimentoContabileWood(data=data, causale=causale, op_code=op.codice, codice_articolo=op.codice_articolo,
                                            conto=conto_varianza, centro_costo=centro_costo, dare_avere='DARE', importo=abs(importo), tipo_varianza=tipo_varianza))
        rows.append(MovimentoContabileWood(data=data, causale=causale, op_code=op.codice, codice_articolo=op.codice_articolo,
                                            conto=conto_contro, centro_costo=centro_costo, dare_avere='AVERE', importo=abs(importo), tipo_varianza=tipo_varianza))
    else:
        rows.append(MovimentoContabileWood(data=data, causale=causale, op_code=op.codice, codice_articolo=op.codice_articolo,
                                            conto=conto_contro, centro_costo=centro_costo, dare_avere='DARE', importo=abs(importo), tipo_varianza=tipo_varianza))
        rows.append(MovimentoContabileWood(data=data, causale=causale, op_code=op.codice, codice_articolo=op.codice_articolo,
                                            conto=conto_varianza, centro_costo=centro_costo, dare_avere='AVERE', importo=abs(importo), tipo_varianza=tipo_varianza))


def _genera_movimenti_contabili_ordine(o):
    """
    Genera (rigenerando le sole righe NON ancora esportate) i movimenti
    contabili strutturati per l'OP o, a partire da _analisi_costo_ordine_dict.
    Ritorna (righe_create: int, avvisi: list[str]).
    """
    assicura_conti_contabili_wood()
    conti = {c.voce: c.conto for c in ContoContabileMappaWood.query.all()}
    conti_mancanti = sorted(v for v, conto in conti.items() if not conto)

    d = _analisi_costo_ordine_dict(o)
    oggi = date.today()
    rows = []

    # ── Materiali ──────────────────────────────────────────────────────
    for r in d['dettaglio_materiali']:
        if r['quantita_standard'] is None or r['prezzo_standard'] is None:
            continue
        voce_magazzino = 'MAGAZZINO_SEMILAVORATI' if r['tipo'] == 'SEMILAVORATO' else 'MAGAZZINO_MP'
        base_std = round(r['quantita_standard'] * r['prezzo_standard'], 2)
        if base_std:
            rows.append(MovimentoContabileWood(data=oggi, causale=f"Consumo standard {r['codice']} — {o.codice}",
                                                op_code=o.codice, codice_articolo=o.codice_articolo,
                                                conto=conti.get('CONSUMO_MATERIALI_STD', ''), dare_avere='DARE', importo=base_std))
            rows.append(MovimentoContabileWood(data=oggi, causale=f"Consumo standard {r['codice']} — {o.codice}",
                                                op_code=o.codice, codice_articolo=o.codice_articolo,
                                                conto=conti.get(voce_magazzino, ''), dare_avere='AVERE', importo=base_std))
        if r['varianza_quantita']:
            _riga_varianza_contabile(rows, oggi, o, conti, 'VARIANZA_QUANTITA_MATERIALI', voce_magazzino,
                                      r['varianza_quantita'], f"Varianza quantità {r['codice']} — {o.codice}", tipo_varianza='quantita_materiale')
        if r['varianza_prezzo']:
            _riga_varianza_contabile(rows, oggi, o, conti, 'VARIANZA_PREZZO_MATERIALI', voce_magazzino,
                                      r['varianza_prezzo'], f"Varianza prezzo {r['codice']} — {o.codice}", tipo_varianza='prezzo_materiale')

    # ── Lavorazione (macchina) + Manodopera, per fase ───────────────────
    for v in d['dettaglio_lavorazione']:
        if v['costo_standard']:
            rows.append(MovimentoContabileWood(data=oggi, causale=f"Assorbimento macchina std. {v['fase']} — {o.codice}",
                                                op_code=o.codice, codice_articolo=o.codice_articolo, centro_costo=v['fase'],
                                                conto=conti.get('PRODUZIONE_IN_CORSO', ''), dare_avere='DARE', importo=v['costo_standard']))
            rows.append(MovimentoContabileWood(data=oggi, causale=f"Assorbimento macchina std. {v['fase']} — {o.codice}",
                                                op_code=o.codice, codice_articolo=o.codice_articolo, centro_costo=v['fase'],
                                                conto=conti.get('ASSORBIMENTO_MACCHINA_STD', ''), dare_avere='AVERE', importo=v['costo_standard']))
        var_efficienza_macch = round(v['varianza'] - v['varianza_tariffa_lavorazione'], 2)
        _riga_varianza_contabile(rows, oggi, o, conti, 'VARIANZA_EFFICIENZA_MACCHINA', 'ASSORBIMENTO_MACCHINA_STD',
                                  var_efficienza_macch, f"Varianza efficienza macchina {v['fase']} — {o.codice}", v['fase'], 'efficienza_macchina')
        _riga_varianza_contabile(rows, oggi, o, conti, 'VARIANZA_TARIFFA_MACCHINA', 'ASSORBIMENTO_MACCHINA_STD',
                                  v['varianza_tariffa_lavorazione'], f"Varianza tariffa macchina {v['fase']} — {o.codice}", v['fase'], 'tariffa_macchina')

        if v['costo_standard_manodopera']:
            rows.append(MovimentoContabileWood(data=oggi, causale=f"Assorbimento manodopera std. {v['fase']} — {o.codice}",
                                                op_code=o.codice, codice_articolo=o.codice_articolo, centro_costo=v['fase'],
                                                conto=conti.get('PRODUZIONE_IN_CORSO', ''), dare_avere='DARE', importo=v['costo_standard_manodopera']))
            rows.append(MovimentoContabileWood(data=oggi, causale=f"Assorbimento manodopera std. {v['fase']} — {o.codice}",
                                                op_code=o.codice, codice_articolo=o.codice_articolo, centro_costo=v['fase'],
                                                conto=conti.get('ASSORBIMENTO_MANODOPERA_STD', ''), dare_avere='AVERE', importo=v['costo_standard_manodopera']))
        var_efficienza_mdo = round(v['varianza_manodopera'] - v['varianza_tariffa_manodopera'], 2)
        _riga_varianza_contabile(rows, oggi, o, conti, 'VARIANZA_EFFICIENZA_MANODOPERA', 'ASSORBIMENTO_MANODOPERA_STD',
                                  var_efficienza_mdo, f"Varianza efficienza manodopera {v['fase']} — {o.codice}", v['fase'], 'efficienza_manodopera')
        _riga_varianza_contabile(rows, oggi, o, conti, 'VARIANZA_TARIFFA_MANODOPERA', 'ASSORBIMENTO_MANODOPERA_STD',
                                  v['varianza_tariffa_manodopera'], f"Varianza tariffa manodopera {v['fase']} — {o.codice}", v['fase'], 'tariffa_manodopera')

    # ── Carico prodotto finito a costo standard + chiusura varianza di produzione ──
    std_tot = d['standard']['totale']
    if std_tot:
        rows.append(MovimentoContabileWood(data=oggi, causale=f"Carico PF a costo standard — {o.codice}",
                                            op_code=o.codice, codice_articolo=o.codice_articolo,
                                            conto=conti.get('MAGAZZINO_PF', ''), dare_avere='DARE', importo=std_tot))
        rows.append(MovimentoContabileWood(data=oggi, causale=f"Carico PF a costo standard — {o.codice}",
                                            op_code=o.codice, codice_articolo=o.codice_articolo,
                                            conto=conti.get('PRODUZIONE_IN_CORSO', ''), dare_avere='AVERE', importo=std_tot))
    _riga_varianza_contabile(rows, oggi, o, conti, 'VARIANZA_PRODUZIONE', 'PRODUZIONE_IN_CORSO',
                              d['varianza']['totale'], f"Varianza di produzione — {o.codice}", tipo_varianza='produzione')

    # Rigenerazione idempotente: cancella solo le righe NON ancora esportate di questo OP
    MovimentoContabileWood.query.filter_by(op_code=o.codice, esportato=False).delete()
    for r in rows:
        db.session.add(r)
    db.session.commit()

    avvisi = []
    if conti_mancanti:
        avvisi.append(f"Conti non ancora mappati (righe generate con conto vuoto): {', '.join(conti_mancanti)} — "
                       f"compilali in Impostazioni → Mappa Conti Contabili.")
    return len(rows), avvisi


@pp_bp.route('/api/ordini-produzione/<codice>/genera-movimenti-contabili', methods=['POST'])
def api_genera_movimenti_contabili(codice):
    o = OrdineProduzione.query.filter_by(codice=codice).first()
    if not o:
        return jsonify({'errore': True, 'messaggio': 'Ordine di produzione non trovato'}), 404
    n, avvisi = _genera_movimenti_contabili_ordine(o)
    return jsonify({'ok': True, 'righe_generate': n, 'avvisi': avvisi})


@pp_bp.route('/api/ordini-produzione/<codice>/movimenti-contabili')
def api_lista_movimenti_contabili(codice):
    righe = (MovimentoContabileWood.query.filter_by(op_code=codice)
             .order_by(MovimentoContabileWood.id).all())
    return jsonify([{
        'id': r.id, 'data': r.data.isoformat(), 'causale': r.causale, 'conto': r.conto,
        'centro_costo': r.centro_costo, 'dare_avere': r.dare_avere, 'importo': r.importo,
        'tipo_varianza': r.tipo_varianza, 'esportato': r.esportato,
    } for r in righe])


@pp_bp.route('/api/movimenti-contabili/export.csv')
def api_export_movimenti_contabili():
    """
    Export CSV di tutti i movimenti NON ancora esportati (o tutti, con
    ?tutti=1) — marca esportato=True quelli inclusi, PRONTI per una futura
    trasmissione a MasterLedger (oggi solo scaricabili a mano).
    """
    solo_non_esportati = request.args.get('tutti') != '1'
    q = MovimentoContabileWood.query
    if solo_non_esportati:
        q = q.filter_by(esportato=False)
    righe = q.order_by(MovimentoContabileWood.data, MovimentoContabileWood.op_code, MovimentoContabileWood.id).all()

    intestazione = 'data;causale;commessa;codice_articolo;conto;centro_costo;dare_avere;importo;tipo_varianza;riferimento\n'
    corpo = ''.join(
        f"{r.data.isoformat()};{r.causale};{r.op_code};{r.codice_articolo};{r.conto};{r.centro_costo};"
        f"{r.dare_avere};{r.importo:.2f};{r.tipo_varianza};MOV-{r.id}\n"
        for r in righe
    )
    now = datetime.utcnow()
    for r in righe:
        r.esportato = True
        r.esportato_il = now
    db.session.commit()
    return Response(intestazione + corpo, mimetype='text/csv',
                     headers={'Content-Disposition': 'attachment; filename="movimenti_contabili_wood.csv"'})


# ══════════════════════════════════════════════════════════════════════════════
#  IMPOSTAZIONI: soglie di allarme varianza + mappa conti contabili
# ══════════════════════════════════════════════════════════════════════════════

@pp_bp.route('/api/impostazioni/soglie_varianza', methods=['GET'])
def api_get_soglie_varianza():
    s = SogliaAllarmeVarianzaWood.query.first()
    if not s:
        s = SogliaAllarmeVarianzaWood(); db.session.add(s); db.session.commit()
    return jsonify({'materiali_pct': s.soglia_materiali_pct, 'lavorazione_pct': s.soglia_lavorazione_pct,
                     'manodopera_pct': s.soglia_manodopera_pct, 'totale_pct': s.soglia_totale_pct,
                     'scarto_pct': s.soglia_scarto_pct})


@pp_bp.route('/api/impostazioni/soglie_varianza', methods=['POST'])
def api_set_soglie_varianza():
    s = SogliaAllarmeVarianzaWood.query.first()
    if not s:
        s = SogliaAllarmeVarianzaWood(); db.session.add(s)
    d = request.get_json(force=True)
    try:
        for campo, chiave in (('soglia_materiali_pct', 'materiali_pct'), ('soglia_lavorazione_pct', 'lavorazione_pct'),
                               ('soglia_manodopera_pct', 'manodopera_pct'), ('soglia_totale_pct', 'totale_pct'),
                               ('soglia_scarto_pct', 'scarto_pct')):
            if chiave in d:
                setattr(s, campo, float(d[chiave]))
    except (TypeError, ValueError):
        return jsonify({'errore': True, 'messaggio': 'Valori soglia non validi'}), 400
    db.session.commit()
    return jsonify({'ok': True})


@pp_bp.route('/api/impostazioni/conti_contabili', methods=['GET'])
def api_get_conti_contabili():
    assicura_conti_contabili_wood()
    righe = ContoContabileMappaWood.query.order_by(ContoContabileMappaWood.voce).all()
    return jsonify([{'id': r.id, 'voce': r.voce, 'conto': r.conto, 'descrizione_conto': r.descrizione_conto} for r in righe])


@pp_bp.route('/api/impostazioni/conti_contabili/<int:cid>', methods=['PUT'])
def api_set_conto_contabile(cid):
    r = ContoContabileMappaWood.query.get_or_404(cid)
    d = request.get_json(force=True)
    r.conto = (d.get('conto') or '').strip()
    db.session.commit()
    return jsonify({'ok': True})


# ══════════════════════════════════════════════════════════════════════════════
#  LISTE DI LAVORO — ordini cartacei generati dal programma, uno per OGNI
#  centro di costo ("Lista Tagli", "Lista Piega", "Lista Punzonatrice", "Lista
#  Trapani", ecc. — il nome è sempre "Lista " + nome del centro di costo,
#  niente di scritto a mano nel codice). Stessa impostazione del foglio Excel
#  di Angelo:
#    - MATERIALE = codice_figlio, CODICE = codice_padre, MISURA = sviluppo
#    - lunghezza barra da Lunghezza Barra, pezzi per barra dai Parametri di
#      Lavorazione, Nr Barre = pezzi da tagliare / pezzi per barra
#    - raggruppato per codice_figlio (materiale), perché si lavora un
#      materiale alla volta (es. prima le barre da ø32, poi quelle da ø25)
#  Le colonne mostrate si adattano al TIPO di parametri compilati per quel
#  centro (barra per il taglio, matrice/punto zero/rullo per la piega,
#  impostazione per la satinatura) — se per un centro non è stato ancora
#  compilato nulla in Parametri di Lavorazione, la lista resta comunque
#  utilizzabile con le sole quantità, in attesa che vengano aggiunti.
# ══════════════════════════════════════════════════════════════════════════════

def _prefisso_lista(nome_centro):
    """Prefisso del numero di lista (es. CUT/001) in base al tipo di macchina."""
    n = (nome_centro or '').strip().lower()
    if 'sega' in n: return 'CUT'
    if 'punzon' in n: return 'PUNZ'
    if 'piega' in n: return 'PRES'
    if 'curva' in n: return 'CURV'
    if 'trapan' in n: return 'TRAPA'
    if 'satin' in n: return 'SAT'
    return 'LIST'


def _numero_lista_lavoro(op_code, centro):
    """Numero di lista idempotente per la coppia OP+centro — vedi NumeroListaLavoroWood."""
    prefisso = _prefisso_lista(centro.nome)
    esistente = NumeroListaLavoroWood.query.filter_by(op_code=op_code, centro_costo_id=centro.id).first()
    if esistente:
        return f'{esistente.prefisso}/{esistente.numero:03d}'
    ultimo = (db.session.query(db.func.max(NumeroListaLavoroWood.numero))
              .filter_by(prefisso=prefisso).scalar()) or 0
    nuovo = NumeroListaLavoroWood(op_code=op_code, centro_costo_id=centro.id, prefisso=prefisso, numero=ultimo + 1)
    db.session.add(nuovo)
    db.session.commit()
    return f'{prefisso}/{nuovo.numero:03d}'


def _lista_lavoro_op(o, centro, assegna_numero=True):
    """
    Costruisce la Lista di Lavoro per l'OP o SU QUESTO centro di costo: una
    riga per ogni componente della sua distinta base il cui Ciclo di Lavoro
    passa da questo centro, raggruppate per materiale (codice_figlio) — con
    le specifiche macchina di Parametri di Lavorazione già compilate (o vuote
    se non ancora inserite per quel tipo di lavorazione).

    Le colonne mostrate dipendono dal TIPO di macchina (nome del centro di
    costo), NON da quali campi risultano compilati nella Scheda di Lavorazione
    — la stessa coppia padre/figlio può avere sia dati di taglio (barra) sia
    dati di piega, perché lo stesso componente passa da entrambe le macchine
    in sequenza: mostrare le colonne di piega sulla lista Segatrice (o
    viceversa) sarebbe fuorviante, anche se il dato esiste nel database.
    """
    nome_l = (centro.nome or '').strip().lower()
    mostra_barra = any(k in nome_l for k in ('sega', 'punzon'))
    mostra_piega = any(k in nome_l for k in ('piega', 'curva'))
    mostra_rullo = 'piega' in nome_l   # il Rullo è specifico della Pressopiegatrice, non del Curvatubi
    mostra_satinatura = 'satin' in nome_l

    nodi = _esplodi_componenti_op(o)
    moltiplicatore_per_codice = {n['codice']: n['moltiplicatore'] for n in nodi}

    # Solo i componenti il cui Ciclo di Lavoro passa DAVVERO da questo centro.
    componenti_di_centro = [c for c in moltiplicatore_per_codice
                            if CicloLavoroWood.query.filter_by(codice=c, centro_costo_id=centro.id).first()]

    parametri_per_codice = {}
    if componenti_di_centro:
        for p in ParametriLavorazioneWood.query.filter(ParametriLavorazioneWood.codice.in_(componenti_di_centro)).all():
            parametri_per_codice[p.codice] = p

    # BUG REALE TROVATO E CORRETTO (il commento precedente qui era
    # sbagliato — 'il pianificato dell'OP tiene già conto della giacenza'
    # non è vero: qta_pianificata è una quantità FISSA del prodotto
    # finito, mai ricalcolata in base a quanto SEMILAVORATO esiste già a
    # magazzino). Esempio reale: P60120SA pianificato 60, il suo
    # semilavorato PP60120 ha già 60 pezzi in giacenza (tagliati in
    # precedenza, mai consumati) — l'Ordine di Lavoro per la Segatrice
    # continuava a chiedere di tagliarne 60 nuovi, ignorando che sono
    # già pronti; solo l'ultima fase sul codice padre (qui: Trapani)
    # dovrebbe davvero comparire.
    # Fix: sottrae anche quanto di QUESTO componente risulta già
    # disponibile a magazzino, al netto di ciò che altri OP aperti (a
    # parità o maggiore priorità) già se ne contendono — stessa logica
    # di 'Impegnato/Disponibile' già in uso in Magazzino, non un nuovo
    # calcolo isolato.
    # Stessa allocazione del Monitor Live (Mauri, 26/10/2026, OP-2026-000077): la scorta
    # condivisa va agli OP in ordine (priorita', id) e un OP vede solo quanto lasciano
    # quelli che lo precedono. Prima si toglievano gli impegni di TUTTI gli altri OP,
    # anche di quelli dopo di lui: l'OL stampato chiedeva di tagliare 25 pezzi che
    # il Monitor Live dava per coperti.
    _res_per_op, _res_finale = _residuo_giacenza_progressivo(mappa=_carica_mappa_distinta_base_wood())
    residuo_giacenza_per_op = _res_per_op.get(o.id, _res_finale)
    # "WIP Station" (richiesta Mauri, 03/10/2026): suddivisione per fase
    # della giacenza, SOLO per i codici che l'hanno — vedi
    # _gia_disponibile_per_fase più sotto.
    wip_per_codice = _wip_fase_per_codice(componenti_di_centro)

    figli_a_padri = _figli_a_padri_da_mappa(_carica_mappa_distinta_base_wood())
    fatti_totali_per_componente = _fatti_totali_per_componente([o.codice])
    codici_di_questo_op = set(moltiplicatore_per_codice)

    righe_per_materiale = {}
    for codice_comp in componenti_di_centro:
        moltiplicatore = moltiplicatore_per_codice[codice_comp]
        nr_pz_da_fare = round((o.qta_pianificata or 0) * moltiplicatore)
        componente_param = None if codice_comp == o.codice_articolo else codice_comp
        # BUG REALE TROVATO E CORRETTO: mancava il filtro per fase — sommava
        # i pezzi buoni dichiarati per questo componente su QUALUNQUE
        # centro, non solo su QUESTO. Un codice che passa da più macchine
        # (es. Segatrice poi Trapani) mostrava "già fatto" su Trapani non
        # appena Segatrice aveva dichiarato la SUA parte — anche se Trapani
        # non aveva ancora lavorato nulla. Ogni centro deve vedere SOLO
        # quello che è stato dichiarato su di lui, indipendente dagli altri.
        # BUG REALE TROVATO E CORRETTO: il confronto fase↔centro era
        # un'uguaglianza ESATTA (fase.lower() == centro.nome.lower()),
        # non il confronto TOLLERANTE (_fasi_corrispondono) già usato per
        # far avanzare qta_buona dell'OP. MasterWork manda in 'fase' un
        # testo discorsivo per articolo (es. 'Saldatura Frontale
        # c/Assemblaggio'), non il nome esatto del Centro di Costo qui
        # ('Saldatura') — quella dichiarazione avanzava CORRETTAMENTE
        # qta_buona (avanza_op usa già il matcher tollerante), ma qui
        # veniva IGNORATA dal conteggio 'Fatti' stampato sull'Ordine di
        # Lavoro: l'OP mostrava 76 pezzi evasi (corretto) ma la stampa
        # Saldatura ne mostrava solo 29 (i soli con fase scritta identica
        # a 'Saldatura') — stesso numero, due calcoli diversi che
        # potevano disallinearsi.
        # BUG REALE TROVATO E CORRETTO (segnalato da Mauri, 07/10/2026 —
        # commessa 26100072, PINX110: l'Ordine di Lavoro Saldatura mostrava
        # 130 'Prodotti' per il finale mentre i pezzi veri erano 84, e il
        # Monitor Live (che già filtrava) diceva 84): qui mancava il filtro
        # sugli eventi APPROVATI — le dichiarazioni MasterWork ancora in
        # stand-by (approvato_direzione=False) non hanno mosso nulla di
        # ufficiale ma venivano comunque sommate ai 'Prodotti' stampati.
        eventi_componente = (EventoConsuntivoPP.query
                             .filter(EventoConsuntivoPP.op_code == o.codice,
                                     EventoConsuntivoPP.approvato_direzione == True,  # noqa: E712
                                     EventoConsuntivoPP.componente == componente_param if componente_param
                                     else EventoConsuntivoPP.componente.is_(None)).all())
        pezzi_fatti = sum(e.pezzi_buoni or 0 for e in eventi_componente
                          if _fasi_corrispondono(centro.nome, e.fase))
        saldo_prima_giacenza = max(nr_pz_da_fare - pezzi_fatti, 0)
        # BUG REALE TROVATO E CORRETTO (segnalato: pianificato alzato da 110
        # a 200, i tre componenti T1515 restavano a Saldo 0 invece di
        # riaprirsi — es. C104: 200 da fare, 110 fatti, 110 già a
        # magazzino, doveva mancare 90 e invece appariva 0): la giacenza
        # sottratta qui è la STESSA quantità già cutta per QUESTO OP (i 110
        # pezzi appena tagliati e non ancora consumati dalla fase
        # successiva) — sottrarla di nuovo, oltre a 'pezzi_fatti', la
        # contava due volte (110 fatti + 110 di scorta stessa origine =
        # 220, coprendo per intero un fabbisogno di 200 che invece i fatti
        # da soli coprivano solo per 110). La giacenza va scontata di
        # 'pezzi_fatti' PRIMA di usarla come sconto ulteriore: solo
        # l'eventuale ECCEDENZA oltre a quanto quest'OP ha già dichiarato
        # (es. scorta genuinamente preesistente da altre commesse, o un
        #'ricalcolo BOM' su un OP con priorità superiore che libera stock
        # non suo) rappresenta davvero un risparmio di taglio.
        gia_disponibile = residuo_giacenza_per_op.get(codice_comp, 0)
        # REGOLA (Mauri, 12/10/2026, OP-2026-000077 PINX110: 44 finiti a magazzino scalati
        # dall'OL Saldatura, 237 -> 193): la giacenza del PRODOTTO FINITO dell'OP non
        # scala MAI quell'OP — l'OP e' produzione AGGIUNTIVA (100 pronti + nuova
        # commessa da 100 = arrivare a 200). Valgono solo i semilavorati/componenti.
        if codice_comp == o.codice_articolo:
            gia_disponibile = 0
        # "WIP Station": se per questo codice è stata inserita una
        # suddivisione per fase, restringe 'già disponibile' a quanto è
        # fermo ad ALMENO questa fase — non il totale, che varrebbe anche
        # per fasi successive mai davvero raggiunte (caso reale PINX110).
        # Ordine corretto (segnalato da Mauri, 08/10/2026, Z01 di OP-2026-000063:
        # 660 fatti a Trapani + 150 ancora a Curvatubi, la Dichiarazione dava
        # saldo 150 ma OL e Live Trapani lo davano 0): il tetto WIP della fase
        # va applicato alla giacenza TOTALE e SOLO DOPO si sottraggono i pezzi
        # gia' dichiarati — prima si sottraeva e poi si confrontava con un WIP
        # che contiene gia' quei pezzi, contandoli due volte.
        gia_disponibile = _gia_disponibile_per_fase(codice_comp, centro.id, gia_disponibile, wip_per_codice)
        presenti_qui = gia_disponibile
        # Credito "da valle" (segnalato da Mauri, 07/10/2026 — stessa commessa
        # 26100072): l'Ordine di Lavoro stampato della Segatrice chiedeva
        # ancora di tagliare 84 PINXTT110, già saldati in PINX110-A/B/finale,
        # mentre il Monitor Live (che il credito lo applicava già) risultava
        # chiuso — stesso calcolo, stesso helper condiviso, mai due versioni.
        credito_da_valle = _credito_da_valle(o, codice_comp, codici_di_questo_op,
                                              figli_a_padri, fatti_totali_per_componente,
                                              moltiplicatori=moltiplicatore_per_codice,
                                              giacenza_disponibile=residuo_giacenza_per_op)
        # Decisione di Angelo (07/10/2026): con giacenza negativa il credito da
        # valle non chiude la riga, resta un avviso (_credito_valle_applicabile).
        credito_da_valle, credito_non_dichiarato = _credito_valle_applicabile(codice_comp, credito_da_valle)
        # FIX 12/10/2026 (OP-2026-000072, OL Saldatura LIST/047: PINX110-A/B 'Prodotti 158,
        # Da Produrre 0' con Residuo 416 a piede pagina): i pezzi gia' dichiarati qui
        # CONTENGONO gia' quelli poi passati a valle — sommare il credito da valle ai
        # dichiarati li contava due volte. Coperto = MAX(dichiarati, presenti qui + a valle).
        gia_disponibile = min(saldo_prima_giacenza, round(max(presenti_qui + credito_da_valle - pezzi_fatti, 0)))
        saldo = max(saldo_prima_giacenza - gia_disponibile, 0)
        a_valle_non_dichiarati = int(max(min(nr_pz_da_fare, credito_non_dichiarato) - pezzi_fatti, 0))
        avviso_a_valle = (f'⚠️ {a_valle_non_dichiarati} pz risultano già lavorati a valle: '
                          f'dichiarazione dimenticata?') if a_valle_non_dichiarati > 0 else ''

        # 'Materiale' mostrato in tabella è SEMPRE il primo figlio diretto in
        # Distinta Base di codice_comp — un dato di distinta, indipendente
        # dai parametri macchina (che ora sono per codice_comp stesso, non
        # più legati a una coppia padre/figlio — vedi ParametriLavorazioneWood).
        with sostituzioni_attive(o):  # materiale sostituito per questa commessa (13/10/2026)
            figli = _righe_bom_attive_wood(codice_comp)
        materiale = figli[0].codice_figlio if figli else '—'

        par = parametri_per_codice.get(codice_comp)
        if par:
            pz_per_barra = par.pezzi_per_barra if mostra_barra else None
            nr_barre = int((saldo + pz_per_barra - 1) // pz_per_barra) if (mostra_barra and pz_per_barra) else None
            riga = {
                'codice': codice_comp, 'materiale': materiale, 'misura': par.sviluppo or '',
                'lunghezza_barra_mm': par.lunghezza_barra_mm if mostra_barra else None,
                'spessore_mm': par.spessore_mm if mostra_barra else None,
                'matrice': (par.matrice.codice if par.matrice else '') if mostra_piega else '',
                'punto_zero': (par.punto_zero or '') if mostra_piega else '',
                'indice_assorbimento': (par.indice_assorbimento or '') if mostra_piega else '',
                'rullo': (par.rullo.codice if par.rullo else '') if mostra_rullo else '',
                'impostazione_satinatrice': (par.impostazione_satinatrice or '') if mostra_satinatura else '',
                'nr_pz_da_fare': nr_pz_da_fare, 'pezzi_fatti': pezzi_fatti, 'saldo': saldo,
                'pz_per_barra': pz_per_barra, 'nr_barre': nr_barre, 'nota': '',
            }
        else:
            # Nessun parametro compilato ancora per questo componente in
            # Parametri di Lavorazione — la riga compare comunque nella lista.
            riga = {
                'codice': codice_comp, 'materiale': materiale, 'misura': '', 'lunghezza_barra_mm': None,
                'matrice': '', 'punto_zero': '', 'indice_assorbimento': '', 'rullo': '',
                'impostazione_satinatrice': '', 'nr_pz_da_fare': nr_pz_da_fare, 'pezzi_fatti': pezzi_fatti,
                'saldo': saldo, 'pz_per_barra': None, 'nr_barre': None,
                # In Saldatura non si compilano mai (né servono) i parametri di
                # Parametri di Lavorazione (matrice/punto zero/rullo/satinatura,
                # tutti per macchine di piega/taglio) — l'avviso lì è sempre
                # falso allarme, va mostrato solo dove quei parametri hanno senso.
                'nota': '' if 'sald' in nome_l else '⚠️ Parametri non ancora compilati in Parametri di Lavorazione',
            }
        if avviso_a_valle:
            riga['nota'] = (riga.get('nota') + ' ' if riga.get('nota') else '') + avviso_a_valle
        righe_per_materiale.setdefault(materiale, []).append(riga)

    codici_materiale = list(righe_per_materiale.keys())
    giacenze = {g.codice: g.quantita for g in GiacenzaWood.query.filter(GiacenzaWood.codice.in_(codici_materiale)).all()} if codici_materiale else {}
    unita_misura = {a.codice: a.unita_misura for a in ArticoloApprovvigionamento.query.filter(ArticoloApprovvigionamento.codice.in_(codici_materiale)).all()} if codici_materiale else {}
    ordinato = {}
    if codici_materiale:
        for cod, qta_orig, qta_ric in (db.session.query(RigaOrdineAcquistoWood.codice,
                                                          RigaOrdineAcquistoWood.qta_originale,
                                                          RigaOrdineAcquistoWood.qta_ricevuta)
                                        .join(OrdineAcquistoWood)
                                        .filter(RigaOrdineAcquistoWood.codice.in_(codici_materiale),
                                                OrdineAcquistoWood.stato_label != 'ORDINE_RICEVUTO').all()):
            residuo = (qta_orig or 0) - (qta_ric or 0)
            if residuo > 0:
                ordinato[cod] = ordinato.get(cod, 0) + residuo

    gruppi = []
    totale_pz = totale_fatti = 0
    for materiale, righe in sorted(righe_per_materiale.items()):
        ha_barra_gruppo = any(r['lunghezza_barra_mm'] for r in righe)
        # Schemi di taglio (14/10/2026): se il materiale ne ha, le barre dei codici
        # coperti vengono dal Piano di Taglio (meno barre, pezzi extra a magazzino).
        esito_piano = applica_piano_al_gruppo(o, centro.id, materiale, righe) if materiale != '—' else None
        piano_taglio = extra_taglio = None
        if esito_piano:
            piano_taglio, extra_taglio, barre_fuori_piano = esito_piano
            barre_piano = piano_taglio['barre_totali'] if piano_taglio else 0
            lung_piano = (piano_taglio or {}).get('lunghezza_barra_mm') or \
                next((r['lunghezza_barra_mm'] for r in righe if r['lunghezza_barra_mm']), 0) or 0
            nr_barre_tot = barre_piano + barre_fuori_piano
            metri_piano = piano_taglio['metri_barre'] if piano_taglio else 0
            metri_fuori = barre_fuori_piano * (next((r['lunghezza_barra_mm'] for r in righe
                                                      if r['lunghezza_barra_mm'] and not r.get('nel_piano')), lung_piano) or 0) / 1000
            necessario_qta = round(metri_piano + metri_fuori, 3)
            um_default = 'mt'
            ha_barra_gruppo = True
            for r in righe:
                if r.get('nel_piano') and not r.get('lunghezza_barra_mm'):
                    r['lunghezza_barra_mm'] = lung_piano
        elif ha_barra_gruppo:
            nr_barre_tot = sum(r['nr_barre'] or 0 for r in righe)
            lunghezza_m = (next((r['lunghezza_barra_mm'] for r in righe if r['lunghezza_barra_mm']), 0) or 0) / 1000
            necessario_qta = round(nr_barre_tot * lunghezza_m, 3)
            um_default = 'mt'
        else:
            nr_barre_tot = None
            necessario_qta = sum(r['saldo'] for r in righe)  # senza distinta barra: quantità pezzi come proxy generico
            um_default = 'pz'
        um = unita_misura.get(materiale, um_default)
        disponibile_qta = giacenze.get(materiale, 0)
        if disponibile_qta >= necessario_qta:
            stato_materiale = {'stato': 'disponibile', 'label': '✅ OK Disponibile'}
        elif ordinato.get(materiale, 0) > 0:
            stato_materiale = {'stato': 'ordinato', 'label': '🟠 Ordinato'}
        else:
            stato_materiale = {'stato': 'da_ordinare', 'label': '🔴 Non disponibile / da ordinare'}
        gruppi.append({
            'materiale': materiale, 'righe': righe, 'nr_barre_totale': nr_barre_tot,
            'quantita_necessaria': necessario_qta, 'unita_misura': um, 'disponibile': disponibile_qta,
            'stato_materiale': stato_materiale, 'ha_barra': ha_barra_gruppo,
            'piano_taglio': piano_taglio, 'extra_taglio': extra_taglio,
        })
        totale_pz += sum(r['nr_pz_da_fare'] for r in righe)
        totale_fatti += sum(r['pezzi_fatti'] for r in righe)

    # Miniatura di riferimento del prodotto finito (la più recente caricata in
    # Documentazione Articolo per questo codice) — mostrata in testa alla
    # Lista di Lavoro al posto della Data commessa, poco utile qui.
    foto = (FotoArticolo.query.filter_by(codice_articolo=o.codice_articolo)
            .order_by(FotoArticolo.caricato_il.desc()).first())

    return {
        'centro_id': centro.id, 'centro_nome': centro.nome,
        'op_codice': o.codice, 'codice_articolo': o.codice_articolo, 'descrizione': o.descrizione or '',
        'commessa': o.commessa or '', 'cliente': o.cliente or '', 'stato': o.stato,
        'a_scorta': bool(getattr(o, 'a_scorta', False)),
        'qta_pianificata': o.qta_pianificata,
        'data_inizio': o.data_inizio.strftime('%d/%m/%Y') if o.data_inizio else '',
        'numero_lista': _numero_lista_lavoro(o.codice, centro) if assegna_numero else None,
        'foto_id': foto.id if foto else None,
        'gruppi': gruppi, 'ha_barra': mostra_barra, 'ha_piega': mostra_piega,
        'ha_rullo': mostra_rullo, 'ha_satinatura': mostra_satinatura,
        'totale_pz': totale_pz, 'pz_effettuati': totale_fatti,
        'residuo_pz': max(totale_pz - totale_fatti, 0),
        'sostituzioni': [{'codice_padre': x.codice_padre, 'originale': x.materiale_originale,
                          'sostitutivo': x.materiale_sostitutivo, 'motivo': x.motivo}
                         for x in sostituzioni_per_op(o.id).values()],
        'aggiunte': [{'codice_padre': x.codice_padre, 'codice': x.codice_figlio, 'quantita': x.quantita,
                      'motivo': x.motivo}
                     for lista in aggiunte_per_op(o.id).values() for x in lista],
    }


@pp_bp.get('/liste-lavoro')
def pagina_liste_lavoro_index():
    """Se non specificato un centro, va sul primo disponibile (stesso principio del Monitor Macchina)."""
    from flask import redirect, url_for
    from models import get_macchine_monitor
    macchine = get_macchine_monitor()
    if not macchine:
        return render_template('monitor/nessuna_macchina.html', active='liste_lavoro',
            messaggio='Nessun centro di costo disponibile: configuralo prima in Centri di Costo e Ciclo di Lavoro.')
    return redirect(url_for('produzione_pp.pagina_liste_lavoro', cid=macchine[0]['id']))


@pp_bp.get('/liste-tagli')
def pagina_liste_tagli_legacy():
    """Vecchio indirizzo — redirect di cortesia verso la Lista Lavoro generalizzata (stesso centro se è una segatrice, altrimenti la prima disponibile)."""
    from flask import redirect, url_for
    from models import get_macchine_monitor
    macchine = get_macchine_monitor()
    sega = next((m for m in macchine if 'sega' in m['nome'].lower() or 'tagli' in m['nome'].lower()), None)
    if sega:
        return redirect(url_for('produzione_pp.pagina_liste_lavoro', cid=sega['id']))
    return redirect(url_for('produzione_pp.pagina_liste_lavoro_index'))


@pp_bp.get('/liste-lavoro/<int:cid>')
def pagina_liste_lavoro(cid):
    from models import get_macchine_monitor
    centro = CentroCostoWood.query.get_or_404(cid)
    macchine = get_macchine_monitor()
    # Centri interni attivi che ESISTONO (li vedi es. in Dichiarazione
    # Produzione) ma non compaiono qui perché nessun articolo ha ancora una
    # fase di Ciclo di Lavoro assegnata a loro — senza questo avviso sembra
    # un pezzo di programma mancante, mentre è solo un dato da configurare.
    id_mostrati = {m['id'] for m in macchine}
    centri_senza_ciclo = (CentroCostoWood.query
                          .filter_by(esterno=False, attivo=True)
                          .filter(~CentroCostoWood.id.in_(id_mostrati)).order_by(CentroCostoWood.nome).all()
                          ) if id_mostrati else []
    return render_template('produzione_pp/liste_lavoro.html', active='liste_lavoro',
        centro=centro, macchine=macchine, centri_senza_ciclo=centri_senza_ciclo)


@pp_bp.get('/wip-station')
def pagina_wip_station():
    """
    "WIP Station" (richiesta Mauri, 03/10/2026 — caso reale PINX110): dove
    si corregge la suddivisione per fase della giacenza di un codice con
    Ciclo di Lavoro a più fasi, così il Lancio Produzione/Liste di Lavoro
    sa quanti pezzi sono fermi a quale fase invece di considerare tutta la
    giacenza come "già fatto" per ogni fase (vedi WipFaseWood in models.py
    e _gia_disponibile_per_fase in blueprints/magazzino/routes.py).
    """
    return render_template('produzione_pp/wip_station.html', active='wip_station')


def _codici_multi_fase():
    """Codici con almeno 2 fasi distinte nel Ciclo di Lavoro — solo quelli
    possono avere una giacenza "spezzata" tra fasi, quindi solo quelli
    hanno senso su questa pagina."""
    righe = (db.session.query(CicloLavoroWood.codice, db.func.count(CicloLavoroWood.id))
             .group_by(CicloLavoroWood.codice).all())
    return {codice for codice, n in righe if n >= 2}


@pp_bp.get('/api/wip-station')
def api_wip_station():
    """
    Un elenco per ogni codice multi-fase: le sue fasi in ordine (sequenza),
    la giacenza totale attuale (GiacenzaWood, per riferimento — non è
    toccata da questa pagina), le quantità WIP già tracciate per fase
    (automatiche o dal seed manuale) e il loro valore (costo standard
    congelato — richiesta Mauri, 03/10/2026: "ci servirà per calcolare le
    scorte finali"; None = nessun Costo Standard mai salvato per quel
    codice, quindi non valorizzabile).
    """
    codici = _codici_multi_fase()
    out = []
    if codici:
        cicli_per_codice = {}
        for c in (CicloLavoroWood.query.filter(CicloLavoroWood.codice.in_(codici))
                  .order_by(CicloLavoroWood.codice, CicloLavoroWood.sequenza).all()):
            cicli_per_codice.setdefault(c.codice, []).append(c)
        giacenze = {g.codice: g.quantita for g in
                    GiacenzaWood.query.filter(GiacenzaWood.codice.in_(codici)).all()}
        wip_righe_per_codice = {}
        for w in WipFaseWood.query.filter(WipFaseWood.codice.in_(codici)).all():
            wip_righe_per_codice.setdefault(w.codice, {})[w.centro_costo_id] = w
        descrizioni = {d.codice: d.descrizione for d in
                       DescrizioneCodiceWood.query.filter(DescrizioneCodiceWood.codice.in_(codici)).all()}
        for codice in sorted(codici):
            fasi = cicli_per_codice.get(codice, [])
            wip_righe = wip_righe_per_codice.get(codice, {})
            fasi_out = []
            for f in fasi:
                w = wip_righe.get(f.centro_costo_id)
                quantita_wip = w.quantita if w else 0
                valore_unitario = w.valore_unitario if w else None
                fasi_out.append({
                    'centro_costo_id': f.centro_costo_id,
                    'centro_nome': f.centro_costo.nome if f.centro_costo else '?',
                    'sequenza': f.sequenza,
                    'quantita_wip': quantita_wip,
                    'valore_unitario': valore_unitario,
                    'valore_totale': round(quantita_wip * valore_unitario, 2) if valore_unitario is not None else None,
                })
            valori_noti = [f['valore_totale'] for f in fasi_out if f['valore_totale'] is not None]
            out.append({
                'codice': codice, 'descrizione': descrizioni.get(codice, ''),
                'giacenza_totale': giacenze.get(codice, 0),
                'wip_totale_inserito': sum(f['quantita_wip'] for f in fasi_out),
                'valore_totale_wip': round(sum(valori_noti), 2) if valori_noti else None,
                'fasi': fasi_out,
            })
    return jsonify(out)


@pp_bp.post('/api/wip-station/<codice>')
def api_salva_wip_station(codice):
    """
    Sostituisce TUTTE le righe WIP di 'codice' con quelle passate — niente
    merge parziale, la UI manda sempre lo stato completo delle sue fasi.
    Payload: {"fasi": {"<centro_costo_id>": quantita, ...}}.
    Nessun vincolo che la somma debba coincidere con GiacenzaWood.quantita:
    è un aiuto per chi inserisce i dati, mostrato in UI, non un blocco — la
    giacenza reale resta l'unica fonte di verità per il totale.
    """
    body = request.get_json(silent=True) or {}
    fasi = body.get('fasi') or {}
    if not isinstance(fasi, dict):
        return jsonify(errore=True, messaggio='Formato fasi non valido'), 400
    fasi_valide = {c.centro_costo_id for c in CicloLavoroWood.query.filter_by(codice=codice).all()}
    WipFaseWood.query.filter_by(codice=codice).delete()
    for centro_id_str, quantita in fasi.items():
        try:
            centro_id = int(centro_id_str)
            quantita = float(quantita or 0)
        except (TypeError, ValueError):
            continue
        if centro_id not in fasi_valide or quantita <= 0:
            continue
        # Valorizzazione automatica anche qui — nessun campo valore da
        # inserire a mano, nemmeno per il seed una tantum della giacenza
        # storica (vedi _avanza_wip_fase_automatico per lo stesso calcolo
        # usato ad ogni movimento futuro).
        valore_unitario, versione_costo_id = _valore_wip_a_fase(codice, centro_id)
        db.session.add(WipFaseWood(codice=codice, centro_costo_id=centro_id, quantita=quantita,
                                    valore_unitario=valore_unitario, versione_costo_id=versione_costo_id))
    db.session.commit()
    log(f'WIP Station: aggiornata suddivisione per fase di {codice}')
    return jsonify(ok=True)


@pp_bp.get('/api/liste-lavoro/<int:cid>')
def api_liste_lavoro(cid):
    """
    Riepilogo per commessa su QUESTO centro: totale / effettuati / saldo —
    solo per gli OP con almeno una riga in questo centro.

    BUG REALE CORRETTO — 'Errore di rete durante il caricamento': prima si
    chiamava _lista_lavoro_op() (query per componente) per OGNI OP ancora
    aperto, anche quelli senza nessuna relazione con questo centro — con
    molti OP e distinte complesse (visto in produzione: T200 da solo tocca
    una decina di componenti diversi) si arriva a centinaia di query SQL
    per un solo caricamento pagina, che su Postgres remoto (Railway) supera
    facilmente qualunque timeout — un timeout e un errore di rete sono
    indistinguibili per il browser. Stessa causa, stessa soluzione già
    usata per le card di Situazione OP
    (_riepilogo_ordini_lavoro_per_op — poche query BATCH totali,
    indipendenti da quanti OP sono aperti) — qui il dettaglio completo
    riga-per-riga (parametri macchina, materiale) non serve comunque: la
    pagina Liste di Lavoro mostra solo il totale per commessa, il
    dettaglio arriva solo aprendo/stampando il singolo Ordine di Lavoro.
    """
    centro = CentroCostoWood.query.get_or_404(cid)
    ordini = (OrdineProduzione.query.filter(OrdineProduzione.stato != 'Chiuso CO')
              .order_by(*_ordine_impegno()).all())
    mappa_distinta = _carica_mappa_distinta_base_wood()
    riepilogo_per_op = _riepilogo_ordini_lavoro_per_op(ordini, mappa_distinta)
    risultato = []
    for o in ordini:
        voce = next((v for v in riepilogo_per_op.get(o.id, []) if v['centro_id'] == cid), None)
        if not voce:
            continue
        # Commessa già evasa su QUESTO centro (saldo/residuo a zero) — non
        # deve più comparire tra quelle da fare: l'operaio deve vedere solo
        # cosa resta ancora da lavorare, non anche quello già finito.
        if voce['residuo_pz'] <= 0:
            continue
        risultato.append({
            'op_codice': o.codice, 'codice_articolo': o.codice_articolo,
            'descrizione': o.descrizione or '', 'commessa': o.commessa or '', 'stato': o.stato,
            'qta_pianificata': o.qta_pianificata,
            'totale_pz': voce['totale_pz'], 'pz_effettuati': voce['pz_effettuati'], 'residuo_pz': voce['residuo_pz'],
        })
    return jsonify(risultato)


@pp_bp.get('/ordini-produzione/<codice>/lista-lavoro/<int:cid>')
def pagina_lista_lavoro_op(codice, cid):
    centro = CentroCostoWood.query.get_or_404(cid)
    o = OrdineProduzione.query.filter_by(codice=codice).first()
    return render_template('produzione_pp/lista_lavoro_stampa.html',
        dati=(_lista_lavoro_op(o, centro) if o else None), codice=codice, centro=centro)


@pp_bp.get('/api/ordini-produzione/<codice>/lista-lavoro/<int:cid>')
def api_lista_lavoro_op(codice, cid):
    centro = CentroCostoWood.query.get_or_404(cid)
    o = OrdineProduzione.query.filter_by(codice=codice).first()
    if not o:
        return jsonify({'errore': True, 'messaggio': 'Ordine di produzione non trovato'}), 404
    return jsonify(_lista_lavoro_op(o, centro))


@pp_bp.get('/dichiarazione-produzione')
def pagina_dichiarazione_produzione():
    return render_template('produzione_pp/dichiarazione_produzione.html', active='dichiarazione_produzione')


@pp_bp.get('/rietichettatura')
def pagina_rietichettatura():
    """
    Rietichettatura — per merce trovata in officina SENZA etichetta (o con
    l'etichetta persa/illeggibile), già regolarmente a magazzino: cerca il
    codice, e la Scheda Identificazione Materiale (fase eseguita/prossima)
    si genera da sola — nessun carico a magazzino qui, quella merce c'è
    già, serve solo ristampare l'etichetta giusta.
    """
    return render_template('produzione_pp/rietichettatura.html', active='rietichettatura')


@pp_bp.get('/dichiarazione-produzione/app')
def pagina_dichiarazione_produzione_app():
    """
    Pagina AUTONOMA (nessuna sidebar/menu del programma) per il capo reparto
    — pensata per essere aperta su un tablet/PC in reparto a fine giornata,
    stesso stile visivo del Totem live a bordo macchina. Nessun accesso allo
    storico/correzioni da qui: solo dichiarare, come nella pagina completa.
    """
    return render_template('produzione_pp/dichiarazione_produzione_app.html')


@pp_bp.get('/api/dichiarazione-produzione/centri')
def api_dichiarazione_centri():
    """
    Tutti i centri di costo INTERNI (non esterno), non solo quelli già usati
    in un Ciclo di Lavoro come per il Monitor — qui il capo reparto deve
    poter scegliere il proprio centro anche se non è ancora stato assegnato
    a nessun articolo, altrimenti il menu risulterebbe vuoto o incompleto.
    """
    centri = (CentroCostoWood.query.filter_by(esterno=False, attivo=True)
              .order_by(CentroCostoWood.nome).all())
    return jsonify([{'id': c.id, 'nome': c.nome} for c in centri])


@pp_bp.get('/api/dichiarazione-produzione/diagnostica-fasi-op/<path:op_code>')
def api_diagnostica_fasi_op(op_code):
    """
    Diagnostica GREZZA per un OP — o per TUTTI gli OP di un articolo, se
    quello che viene cercato non è un codice OP ma un codice articolo (es.
    "T200" invece di "OP-2026-000004", facile confonderli: la tabella
    sopra li mostra fianco a fianco). Ogni EventoConsuntivoPP registrato
    con la sua 'fase' esatta (stringa così com'è nel database, senza
    nessuna elaborazione) — con l'OP di provenienza ben visibile quando ce
    n'è più di uno — più l'elenco di tutti i Centri di Costo (id, nome
    esatto). Serve per beccare sul fatto un caso in cui dichiarare su un
    centro sembra far salire 'Fatti' anche su un altro: il confronto
    carattere per carattere fra fase salvata e nome centro lo mostra subito.
    """
    cercato = op_code.strip()
    ordini = OrdineProduzione.query.filter_by(codice=cercato).all()
    cercato_per = 'op_code'
    if not ordini:
        ordini = OrdineProduzione.query.filter(
            db.func.upper(OrdineProduzione.codice_articolo) == cercato.upper()).all()
        cercato_per = 'codice_articolo'
    if not ordini:
        return jsonify(ok=False, error=f'Nessun OP trovato né come codice OP né come codice articolo per "{cercato}"'), 404

    codici_op = [o.codice for o in ordini]
    eventi = (EventoConsuntivoPP.query.filter(EventoConsuntivoPP.op_code.in_(codici_op))
              .order_by(EventoConsuntivoPP.timestamp_evento.desc()).all())
    centri = CentroCostoWood.query.order_by(CentroCostoWood.nome).all()
    return jsonify(ok=True, cercato=cercato, cercato_per=cercato_per,
        ordini=[{'op_code': o.codice, 'codice_articolo': o.codice_articolo,
                 'qta_buona': o.qta_buona, 'qta_pianificata': o.qta_pianificata, 'stato': o.stato} for o in ordini],
        eventi=[{'id': e.id, 'op_code': e.op_code, 'fase_esatta': e.fase, 'componente': e.componente,
                 'pezzi_buoni': e.pezzi_buoni, 'pezzi_scarto': e.pezzi_scarto,
                 'timestamp': e.timestamp_evento.strftime('%d/%m/%Y %H:%M:%S')} for e in eventi],
        centri=[{'id': c.id, 'nome_esatto': c.nome} for c in centri])


# ══════════════════════════════════════════════════════════════════════════════
#  VERNICIATURA INTERNA — Angelo manda una parte di un lotto grezzo a
#  verniciare "in casa" (non tramite terzista esterno, niente DDT). Vive
#  come strumento a sé stante dentro Dichiarazione di Produzione, SENZA
#  passare dal ciclo di lavoro ufficiale del codice: se Verniciatura
#  diventasse una fase vera del ciclo (dopo Saldatura), Saldatura smetterebbe
#  di far avanzare l'OP (avanza_op scatta solo all'ULTIMA fase) — rompendo
#  il flusso già funzionante dei pezzi che vanno dal terzista esterno, che
#  non passano MAI da una dichiarazione interna di Verniciatura. Sposta
#  semplicemente la quantità da Grezzo IW a Finiti IW, stesso effetto del
#  rientro da un terzista ma senza DDT — "lo faccio dentro".
# ══════════════════════════════════════════════════════════════════════════════
@pp_bp.get('/api/dichiarazione-produzione/verniciatura-interna/ricerca-commesse')
def api_verniciatura_interna_ricerca_commesse():
    """
    Widget di ricerca intelligente per trovare un codice a cui applicare
    la verniciatura interna — cerca per codice o descrizione TRA TUTTI i
    codici conosciuti dal programma (DescrizioneCodiceWood), non solo tra
    quelli con un Ordine di Produzione aperto in questo momento.

    BUG REALE CORRETTO: prima la ricerca partiva dagli Ordini di
    Produzione APERTI, richiedendo che ce ne fosse uno per il codice —
    ma il Grezzo IW è materiale già fisicamente pronto a magazzino,
    indipendente da un OP attivo (può essere avanzato da un OP già
    chiuso, o da una rettifica manuale): un codice con Grezzo IW > 0 ma
    nessuna commessa aperta restava invisibile a questa ricerca, pur
    avendo davvero del materiale pronto da verniciare (segnalato con un
    caso reale: A601012CTD6-CP, Grezzo IW 5, nessuna commessa aperta).

    L'OP aperto più prioritario, se esiste, resta mostrato come
    riferimento SUGGERITO — non più un requisito per comparire qui.
    """
    q = (request.args.get('q') or '').strip()
    if len(q) < 2:
        return jsonify([])
    like = f'%{q}%'
    candidati = (DescrizioneCodiceWood.query
                 .filter(db.or_(DescrizioneCodiceWood.codice.ilike(like),
                                 DescrizioneCodiceWood.descrizione.ilike(like)))
                 .limit(80).all())
    if not candidati:
        return jsonify([])
    codici = [c.codice for c in candidati]
    grezzo_per_codice = _grezzo_iw_per_codici(codici)

    # L'OP aperto più prioritario per ciascun codice, SE esiste — solo
    # come riferimento suggerito (per l'audit trail), mai più un
    # requisito per comparire nei risultati.
    ordini_aperti = (OrdineProduzione.query
                     .filter(OrdineProduzione.stato.in_(('Rilasciato', 'In esecuzione')))
                     .filter(OrdineProduzione.codice_articolo.in_(codici)).all())
    migliore_op_per_codice = {}
    for o in ordini_aperti:
        attuale = migliore_op_per_codice.get(o.codice_articolo)
        if attuale is None or chiave_rilascio(o) < chiave_rilascio(attuale):
            migliore_op_per_codice[o.codice_articolo] = o

    descrizioni = {c.codice: c.descrizione for c in candidati}
    risultati = []
    for codice in codici:
        grezzo = round(grezzo_per_codice.get(codice, 0), 3)
        if grezzo <= 0:
            continue
        o = migliore_op_per_codice.get(codice)
        risultati.append({
            'codice_articolo': codice, 'descrizione': descrizioni.get(codice, ''),
            'op_code': o.codice if o else None,
            'commessa': (o.commessa or '') if o else '', 'cliente': (o.cliente or '') if o else '',
            'grezzo_iw_disponibile': grezzo,
        })
    risultati.sort(key=lambda r: r['codice_articolo'])
    return jsonify(risultati[:20])


@pp_bp.post('/api/dichiarazione-produzione/verniciatura-interna')
def api_verniciatura_interna_conferma():
    """
    Conferma l'invio di N pezzi a verniciatura interna per un CODICE —
    scarica Grezzo IW e carica Finiti IW (magazzino locale + Kanban) della
    stessa quantità. Blocca se la quantità richiesta supera il Grezzo IW
    davvero disponibile per quel codice (a differenza di altri scarichi
    automatici nel sistema, qui è un'azione manuale diretta di Angelo — un
    refuso di battitura va segnalato subito, non silenziato).

    'codice' è il campo obbligatorio (non più 'op_code'): l'OP resta
    facoltativo, solo per tracciare a quale commessa aperta si riferisce
    SE ce n'è una — il movimento è valido anche senza, come una
    Dichiarazione Libera (stesso principio già in uso altrove: un
    movimento senza OP dietro non è un errore, è un caso normale).
    """
    d = request.get_json(force=True)
    codice = (d.get('codice') or '').strip()
    op_code = (d.get('op_code') or '').strip()
    try:
        quantita = float(d.get('quantita'))
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'error': 'Quantità non valida'}), 400
    if quantita <= 0:
        return jsonify({'ok': False, 'error': 'La quantità deve essere maggiore di zero'}), 400
    if not codice:
        return jsonify({'ok': False, 'error': 'Codice obbligatorio'}), 400

    o = OrdineProduzione.query.filter_by(codice=op_code).first() if op_code else None

    grezzo_disponibile = _grezzo_iw_per_codici([codice]).get(codice, 0)
    if quantita > grezzo_disponibile:
        return jsonify({'ok': False, 'error':
            f'Grezzo IW disponibile per {codice}: {grezzo_disponibile} — richiesti {quantita}. '
            f'Verifica la quantità o attendi che venga saldata altra produzione.'}), 400

    riferimento_nota = f'OP {o.codice}' if o else 'nessun OP aperto'
    db.session.add(RettificaGrezzoIW(
        codice=codice, delta=-quantita,
        note=f'Verniciatura interna — {riferimento_nota}'))
    _registra_movimento_giacenza(codice, quantita, 'carico_produzione',
                                  riferimento=(o.codice if o else ''),
                                  note='Verniciatura interna (nessun DDT — lavorazione in casa)')

    kanban_verniciati_dopo = None
    p = kanban_per_codice(codice)  # SKU esatto, mai 'inizia con' (fix 12/10/2026)
    if p:
        p.verniciati = (p.verniciati or 0) + quantita
        kanban_verniciati_dopo = p.verniciati

    if o:
        _audit(o, 'VERNICIATURA_INTERNA', f'{quantita} pezzi di {codice} verniciati internamente (nessun DDT)')
    else:
        db.session.add(AuditPP(op_code='', azione='VERNICIATURA_INTERNA',
                        dettaglio=f'{quantita} pezzi di {codice} verniciati internamente (nessun DDT, nessun OP aperto)'))
    db.session.commit()
    nuova_giacenza = GiacenzaWood.query.get(codice)
    log(f'Verniciatura interna: {codice} -{quantita} da Grezzo IW, +{quantita} a Finiti IW' +
        (f' (OP {o.codice})' if o else ' (nessun OP aperto)'))
    return jsonify({'ok': True, 'codice': codice,
                     'grezzo_iw_residuo': _grezzo_iw_per_codici([codice]).get(codice, 0),
                     'giacenza_finiti_iw': nuova_giacenza.quantita if nuova_giacenza else None,
                     'kanban_verniciati_residuo': kanban_verniciati_dopo})


@pp_bp.get('/api/dichiarazione-produzione/reintegro-scarti')
@pp_bp.get('/api/dichiarazione-produzione/reintegro-scarti')
def api_reintegro_scarti():
    """
    Elenco di TUTTI i codici (su qualunque centro di costo interno, o SOLO
    su un centro specifico con ?centro_id=X — usato dal Totem Live e dal
    Monitor di ogni macchina, per mostrare solo quello che riguarda QUELLA
    macchina) dove manca ancora produzione a causa di uno scarto — sia
    scarto DIRETTO (dichiarato proprio su quella riga) sia scarto INDOTTO
    da una fase A VALLE che consuma questo codice (vedi
    _fabbisogno_propagato_per_op): un OP per 16 TR2001 con 10 buoni + 6
    scarti alla Piega genera qui ANCHE una riga per il codice figlio (es.
    TPD32L3440) al Taglio con saldo 6, pur non avendo scarto diretto
    dichiarato lì — altrimenti il Taglio resterebbe "già completato" (16
    pianificati, 16 già tagliati) e nessuno saprebbe che servono altri 6
    pezzi per rimpiazzare quelli persi in Piega. Il meccanismo per
    dichiararli resta lo STESSO di sempre (dichiara di nuovo sulla stessa
    riga, in Dichiarazione Produzione) — questo endpoint serve solo a
    renderlo impossibile da perdere.
    """
    centro_filtro = request.args.get('centro_id', type=int)
    ordini = (OrdineProduzione.query.filter(OrdineProduzione.stato.in_(STATI_CHE_IMPEGNANO))
              .order_by(*_ordine_impegno()).all())
    if not ordini:
        return jsonify([])

    centri_interni = {c.id: c for c in CentroCostoWood.query.filter_by(esterno=False).all()}
    mappa_distinta = _carica_mappa_distinta_base_wood()
    componenti_per_op = {o.id: _esplodi_componenti_op(o, mappa_distinta=mappa_distinta) for o in ordini}
    tutti_i_codici = {c['codice'] for lista in componenti_per_op.values() for c in lista}

    fasi_per_codice = {}
    if tutti_i_codici:
        for f in CicloLavoroWood.query.filter(CicloLavoroWood.codice.in_(tutti_i_codici)).all():
            if f.centro_costo_id in centri_interni:
                fasi_per_codice.setdefault(f.codice, []).append(f)

    codici_op = [o.codice for o in ordini]
    dati_per_riga = {}  # (op_code, componente, fase_lower) -> {buoni, scarto}
    if codici_op:
        # Solo eventi APPROVATI — stessa correzione applicata ovunque in
        # questo file: uno scarto ancora in stand-by potrebbe essere
        # respinto (dichiarazione sbagliata), quindi non deve ancora
        # generare un bisogno di reintegro reale.
        for op_code, componente, fase, buoni, scarto in (
                db.session.query(EventoConsuntivoPP.op_code, EventoConsuntivoPP.componente,
                                  EventoConsuntivoPP.fase, db.func.sum(EventoConsuntivoPP.pezzi_buoni),
                                  db.func.sum(EventoConsuntivoPP.pezzi_scarto))
                .filter(EventoConsuntivoPP.op_code.in_(codici_op),
                        EventoConsuntivoPP.approvato_direzione == True)  # noqa: E712
                .group_by(EventoConsuntivoPP.op_code, EventoConsuntivoPP.componente, EventoConsuntivoPP.fase).all()):
            dati_per_riga[(op_code, componente, fase.strip().lower())] = {
                'buoni': buoni or 0, 'scarto': scarto or 0}

    risultato = []
    for o in ordini:
        with sostituzioni_attive(o):
            fabbisogno_effettivo = _fabbisogno_propagato_per_op(o, mappa_distinta=mappa_distinta)
        for comp in componenti_per_op[o.id]:
            codice_comp = comp['codice']
            componente_finale = (codice_comp == o.codice_articolo)
            componente_param = None if componente_finale else codice_comp
            for ciclo in fasi_per_codice.get(codice_comp, []):
                centro = centri_interni.get(ciclo.centro_costo_id)
                if not centro:
                    continue
                if centro_filtro and centro.id != centro_filtro:
                    continue
                chiave = (o.codice, componente_param, centro.nome.strip().lower())
                dati = dati_per_riga.get(chiave) or {'buoni': 0, 'scarto': 0}
                qta_necessaria_base = round((o.qta_pianificata or 0) * comp['moltiplicatore'], 4)
                qta_necessaria = round(fabbisogno_effettivo.get(codice_comp, qta_necessaria_base), 4)
                indotto_da_valle = qta_necessaria > qta_necessaria_base
                if dati['scarto'] <= 0 and not indotto_da_valle:
                    continue  # nessuno scarto qui, né diretto né indotto da una fase a valle: non è un reintegro
                saldo = max(qta_necessaria - dati['buoni'], 0)
                if saldo <= 0:
                    continue  # lo scarto c'è stato ma è già stato rifatto: niente da reintegrare
                # 'Da rifare' NON è il saldo generale dell'ordine (quello è
                # 'quanto manca in tutto per chiudere l'ordine', comprende
                # anche produzione normale non ancora fatta) — è SOLO la
                # quantità imputabile allo scarto: lo scarto diretto
                # dichiarato su questa riga, oppure — se indotto da una fase
                # a valle — la parte in più richiesta rispetto al pianificato
                # originale. Non può comunque superare il saldo residuo
                # (non ha senso "dover rifare" più di quanto in totale manca
                # ancora da produrre).
                da_rifare = dati['scarto'] if dati['scarto'] > 0 else round(max(qta_necessaria - qta_necessaria_base, 0), 4)
                da_rifare = min(da_rifare, saldo)
                risultato.append({
                    'op_code': o.codice, 'commessa': o.commessa or '', 'codice_articolo': o.codice_articolo,
                    'componente': componente_param, 'codice_lavorato': codice_comp,
                    'centro_id': centro.id, 'centro_nome': centro.nome,
                    'qta_necessaria': qta_necessaria, 'buoni': dati['buoni'], 'scarto_totale': dati['scarto'],
                    'da_rifare': da_rifare, 'saldo_ordine': saldo,
                    'indotto_da_scarto_a_valle': indotto_da_valle,
                })
    # COERENZA con la Dichiarazione Produzione (Mauri, 10/12/2026 — TPD32L3440, OP-2026-000101, Segatrice:
    # "Dichiara →" apriva il centro ma l'ordine non c'era, quindi non si poteva reintegrare). Qui sopra il
    # saldo conta solo le dichiarazioni; la pagina di dichiarazione conta anche WIP, giacenza riservata
    # all'OP e pezzi gia' avanzati a valle. Un reintegro si mostra SOLO se quella riga e' davvero
    # dichiarabile su quel centro, e "da rifare" non supera il saldo che la dichiarazione mostrera'.
    risultato = _solo_reintegri_dichiarabili(risultato)
    risultato.sort(key=lambda r: -r['da_rifare'])
    return jsonify(risultato)


def _solo_reintegri_dichiarabili(righe):
    from flask import current_app
    saldi = {}
    for cid in {r['centro_id'] for r in righe}:
        with current_app.test_request_context():
            dati = api_dichiarazione_op_aperti(cid).get_json() or []
        for g in dati:
            for c in g.get('componenti') or []:
                saldi[(cid, g['codice'], c.get('componente'))] = c.get('saldo') or 0
    tenute = []
    for r in righe:
        saldo = saldi.get((r['centro_id'], r['op_code'], r['componente']), 0)
        if saldo <= 0:
            continue
        tenute.append({**r, 'da_rifare': min(r['da_rifare'], saldo), 'saldo_ordine': saldo})
    return tenute


@pp_bp.get('/api/dichiarazione-produzione/ultime')
def api_dichiarazione_ultime():
    """ULTIME DICHIARAZIONI di produzione di tutti i centri TRANNE la Saldatura, per il Totem
    Alessandro (Mauri, 10/12/2026): a video vedono cosa hanno dichiarato e segnalano a voce quelle
    inserite per errore. Solo lettura. ?limite=N (default 40, max 200)."""
    limite = min(max(request.args.get('limite', 40, type=int), 1), 200)
    eventi = (EventoConsuntivoPP.query.filter(~db.func.lower(EventoConsuntivoPP.fase).contains('saldatur'))
              .order_by(EventoConsuntivoPP.ricevuto_il.desc(), EventoConsuntivoPP.id.desc()).limit(limite).all())
    op_codici = {e.op_code for e in eventi}
    articoli = {o.codice: o.codice_articolo for o in
                OrdineProduzione.query.filter(OrdineProduzione.codice.in_(op_codici)).all()} if op_codici else {}
    return jsonify([{'id': e.id, 'quando': e.timestamp_evento.isoformat() if e.timestamp_evento else '',
                     'registrata_il': e.ricevuto_il.isoformat() if e.ricevuto_il else '',
                     'centro': e.fase, 'operatore': e.operatore or '', 'op_code': e.op_code,
                     'codice': e.componente or articoli.get(e.op_code) or '',
                     'prodotto_finito': not e.componente, 'buoni': e.pezzi_buoni or 0, 'scarto': e.pezzi_scarto or 0,
                     'approvata': bool(e.approvato_direzione)} for e in eventi])


@pp_bp.get('/api/dichiarazione-produzione/<int:cid>/op-aperti')
def api_dichiarazione_op_aperti(cid):
    """
    Tutti i CODICI dichiarabili su questo centro di costo, raggruppati per
    OP/commessa — non solo il prodotto finito dell'OP (limite del vecchio
    comportamento: un centro attraversato solo da un componente intermedio,
    es. Segatrice prima dell'assemblaggio finale, risultava sempre vuoto).
    Stesso motore di risoluzione già usato in Monitor/LIVE: esplode la
    distinta base di ogni OP aperto e tiene solo i codici il cui Ciclo di
    Lavoro passa da QUESTO centro, con il saldo calcolato sui consuntivi già
    dichiarati per quel componente specifico. 'qta_necessaria' include il
    fabbisogno propagato da eventuali scarti su una fase A VALLE che
    consuma questo codice (vedi _fabbisogno_propagato_per_op) — altrimenti
    un componente a monte (es. il Taglio di un semilavorato) risulterebbe
    "già completato" anche quando servono altri pezzi per rimpiazzare uno
    scarto avvenuto più avanti nel ciclo (es. alla Piega).
    """
    centro = CentroCostoWood.query.get_or_404(cid)
    # DIAGNOSI (Mauri, 27/11/2026 — T200DT OP-2026-000109: TR2001 non compariva al Curvatubi):
    # ?diagnosi=1 (eventualmente &op=OP-...) restituisce anche le righe NASCOSTE con tutti i numeri
    # del calcolo e il motivo, invece di indovinare quale credito ha azzerato il saldo.
    diagnosi = request.args.get('diagnosi') == '1'
    op_filtro = (request.args.get('op') or '').strip()
    nascoste = []
    ordini = (OrdineProduzione.query.filter(OrdineProduzione.stato.in_(STATI_CHE_IMPEGNANO))
              .order_by(*_ordine_impegno()).all())
    if diagnosi and op_filtro:
        o_f = OrdineProduzione.query.filter_by(codice=op_filtro).first()
        if o_f is None:
            return jsonify({'diagnosi': [{'op': op_filtro, 'motivo': 'OP inesistente'}], 'righe': []})
        if o_f.stato not in STATI_CHE_IMPEGNANO:
            return jsonify({'diagnosi': [{'op': op_filtro, 'motivo': f'OP in stato {o_f.stato}: non e\' tra gli stati che impegnano {list(STATI_CHE_IMPEGNANO)}'}], 'righe': []})
    if not ordini:
        return jsonify({'diagnosi': [], 'righe': []} if diagnosi else [])

    mappa_distinta = _carica_mappa_distinta_base_wood()
    componenti_per_op = {o.id: _esplodi_componenti_op(o, mappa_distinta=mappa_distinta) for o in ordini}
    # giacenza disponibile per ciascun OP (in ordine di priorita'), per il credito da valle
    _residuo_dichiarazione = _residuo_giacenza_progressivo(op_aperti=ordini, mappa=mappa_distinta)
    tutti_i_codici = {c['codice'] for lista in componenti_per_op.values() for c in lista}
    fasi_per_codice = {}
    if tutti_i_codici:
        for f in (CicloLavoroWood.query.filter(CicloLavoroWood.codice.in_(tutti_i_codici))
                  .filter_by(centro_costo_id=centro.id).all()):
            fasi_per_codice.setdefault(f.codice, []).append(f)

    # "WIP Station" (segnalato: Satinatrice dichiarazione mostrava Saldo
    # 287 — l'intero ordine — quando il Monitor Live, corretto in
    # precedenza, mostra correttamente 96: rischio concreto che l'operaio
    # dichiari 287 pezzi invece dei 96 davvero da satinare). Serve il
    # ciclo COMPLETO di ogni codice (tutte le fasi, non solo questo
    # centro) per sapere quale sequenza ha ciascuna riga WIP — vedi
    # 'fatti_eff' più sotto.
    sequenza_per_centro_per_codice = {}
    if tutti_i_codici:
        for f in CicloLavoroWood.query.filter(CicloLavoroWood.codice.in_(tutti_i_codici)).all():
            sequenza_per_centro_per_codice.setdefault(f.codice, {})[f.centro_costo_id] = f.sequenza
    wip_per_codice = _wip_fase_per_codice(tutti_i_codici)
    # Tetto di sicurezza (segnalato da Mauri, 06/10/2026 — caso reale:
    # PINXTT110 consumato come componente da un altro codice aveva scaricato
    # la giacenza piana ma NON la WIP per fase, che restava "più alta" del
    # fisicamente esistente — la WIP sommata risultava 287 quando in
    # magazzino ce n'erano davvero solo 250, nascondendo una riga ancora
    # davvero da dichiarare). Stessa cautela già applicata da
    # _gia_disponibile_per_fase: la WIP può dire "già fatto" solo fino a
    # quanto esiste FISICAMENTE in giacenza per quel codice, mai di più —
    # un tetto difensivo, utile anche se la causa di fondo (sopra) è ora
    # corretta, per non ripetere lo stesso sintomo da un'altra causa futura.
    giacenze_per_codice = ({g.codice: g.quantita or 0 for g in
                            GiacenzaWood.query.filter(GiacenzaWood.codice.in_(tutti_i_codici)).all()}
                           if tutti_i_codici else {})

    codici_op = [o.codice for o in ordini]
    fatti_per_componente = {}
    if codici_op:
        # Confronto TOLLERANTE (_fasi_corrispondono), non un'uguaglianza
        # esatta — stesso bug reale già trovato e corretto oggi in più
        # punti del programma: MasterWork manda in 'fase' un testo libero
        # per articolo (es. 'Saldatura Frontale c/Assemblaggio'), non
        # necessariamente identico al nome del Centro di Costo qui
        # ('Saldatura'). Un confronto esatto qui faceva risultare 'Fatti'
        # errato proprio sulla schermata principale di dichiarazione — il
        # capo reparto vedeva un saldo sbagliato per produzione già
        # dichiarata da MasterWork con un nome fase diverso.
        # Solo eventi GIÀ APPROVATI dalla Direzione contano come "fatti" —
        # da quando esiste lo stand-by (vedi _registra_evento_consuntivo),
        # una dichiarazione MasterWork non ancora approvata non ha ancora
        # mosso nulla di ufficiale: contarla qui dava un saldo "ottimista"
        # (es. 8 pezzi) disallineato da quello vero sul Kanban (basato su
        # qta_buona, che riflette solo gli eventi APPROVATI — es. 151),
        # rischiando di far pensare al capo reparto che manchi pochissimo
        # quando in realtà una fetta consistente di quel "fatto" è ancora
        # da confermare e potrebbe essere respinta.
        for op_code, componente, fase, buoni in (
                EventoConsuntivoPP.query.filter(EventoConsuntivoPP.op_code.in_(codici_op),
                                                 EventoConsuntivoPP.approvato_direzione == True)  # noqa: E712
                .with_entities(EventoConsuntivoPP.op_code, EventoConsuntivoPP.componente,
                               EventoConsuntivoPP.fase, EventoConsuntivoPP.pezzi_buoni).all()):
            if _fasi_corrispondono(centro.nome, fase):
                chiave = (op_code, componente)
                fatti_per_componente[chiave] = fatti_per_componente.get(chiave, 0) + (buoni or 0)

    # Credito "da valle" (segnalato da Mauri, 06/10/2026 — caso reale
    # PINXTT110 -> PINX110-A -> PINX110-B -> PINX110): a differenza del
    # Ciclo di Lavoro a più fasi dello STESSO codice (dove WIP Station
    # segue già i pezzi che avanzano), qui un pezzo che ha superato
    # 'codice_comp' diventa un codice DIVERSO di distinta base (vedi
    # MappaCodiceMasterWork — "Fase A: Saldatura Tappo" = PINX110-A, "Fase
    # B" = PINX110-B, sono articoli distinti, non fasi dello stesso
    # CicloLavoroWood). Quando quei pezzi vengono consumati per produrre
    # lo stadio successivo, la giacenza/WIP di 'codice_comp' scende — è
    # corretto — ma quei pezzi NON vanno rifatti da capo: hanno già
    # superato 'codice_comp' per sempre, semplicemente non esistono più
    # CON QUEL codice. Senza questo credito, un componente a monte
    # risultava "ancora da produrre" anche per pezzi legittimamente già
    # avanzati più avanti nella stessa catena di questo stesso OP — un
    # ordine già di fatto coperto riappariva come "da produrre" in un
    # reparto a monte.
    #
    # Serve quindi un totale "fatti MAI dichiarati per questo componente",
    # SENZA il filtro sul centro corrente (un componente a valle, es.
    # PINX110-A, ha la SUA fase propria — 'Saldatura', non 'Segatrice' —
    # quindi il filtro sopra, scoping a questo centro, non lo troverebbe
    # mai).
    # Da qui in giù, 'fatti_totali_per_componente', 'figli_a_padri' e
    # '_antenati_nella_catena_op' sono condivisi (vedi i moduli-level helper
    # subito dopo '_fasi_corrispondono' più sopra nel file) con
    # 'blueprints/monitor/routes.py' (_righe_macchina): lo stesso identico
    # bug "credito da valle" risultava ANCORA presente lì (e sull'Inventario
    # Codice Padre a cascata) perché questa logica viveva SOLO qui come
    # closure locale, non riusabile — stessa commessa reale 26100072,
    # segnalato lo stesso giorno della fix originale.
    fatti_totali_per_componente = _fatti_totali_per_componente(codici_op)
    figli_a_padri = _figli_a_padri_da_mappa(mappa_distinta)
    # FIX 12/10/2026 (commessa 26090062, OP-2026-000062: TR2005 gia' a magazzino,
    # Ordine di Lavoro Segatrice 'Da produrre 0' ma Dichiarazione ancora 'Saldo 240'):
    # stessa giacenza residua per OP (priorita') gia' usata da Ordine di Lavoro,
    # Monitor LIVE e Cruscotto — la Dichiarazione era l'unica a ignorarla.
    residuo_per_op, _ = _residuo_giacenza_progressivo(op_aperti=ordini, mappa=mappa_distinta)

    # Descrizione di ogni codice dichiarabile — ArticoloML (magazzino
    # condiviso MasterLogistic) prima, riserva locale (da import
    # Zucchetti/DESCOM) solo per i codici che ArticoloML non conosce.
    descrizione_per_codice = {}
    if tutti_i_codici:
        try:
            for a in ArticoloML.query.filter(ArticoloML.sku.in_(tutti_i_codici)).all():
                if a.descrizione:
                    descrizione_per_codice[a.sku] = a.descrizione
        except Exception:
            db.session.rollback()
        codici_senza_descr = tutti_i_codici - set(descrizione_per_codice.keys())
        if codici_senza_descr:
            for d in DescrizioneCodiceWood.query.filter(DescrizioneCodiceWood.codice.in_(codici_senza_descr)).all():
                if d.descrizione:
                    descrizione_per_codice[d.codice] = d.descrizione

    risultato = []
    for o in ordini:
        with sostituzioni_attive(o):
            fabbisogno_effettivo = _fabbisogno_propagato_per_op(o, mappa_distinta=mappa_distinta)
        codici_di_questo_op = {c['codice'] for c in componenti_per_op[o.id]}
        gruppo_componenti = []
        if diagnosi and op_filtro and o.codice != op_filtro:
            continue
        if diagnosi:
            nascoste.append({'op': o.codice, 'commessa': o.commessa, 'stato_op': o.stato,
                             'componenti_distinta': [c['codice'] for c in componenti_per_op[o.id]]})
        for comp in componenti_per_op[o.id]:
            codice_comp = comp['codice']
            if codice_comp not in fasi_per_codice:
                if diagnosi:
                    nascoste.append({'op': o.codice, 'codice': codice_comp,
                                     'motivo': f'il Ciclo di Lavoro di {codice_comp} non passa da {centro.nome}'})
                continue  # questo codice non passa da questo centro
            # 'componente_finale' qui decide SOLO cosa mandare come
            # 'componente' nella creazione (None = storicamente sempre
            # stato "stesso codice dell'articolo", per compatibilità con
            # come viene salvato/cercato EventoConsuntivoPP — MAI cambiarlo
            # in base alla fase, altrimenti la ricerca di 'fatti già
            # dichiarati' sopra smette di trovare le righe già salvate).
            # 'es_ultima_fase' è SOLO per l'etichetta mostrata all'operaio:
            # dice se questa riga è davvero l'ultima fase del ciclo (quella
            # che fa avanzare l'OP) o solo una fase intermedia con lo
            # stesso codice (es. Sega, quando poi c'è ancora Saldatura) —
            # il bug per cui dichiarare Sega evadeva l'intero OP è
            # corretto in _registra_evento_consuntivo (avanza_op), non qui.
            componente_finale = (codice_comp == o.codice_articolo)
            componente_param = None if componente_finale else codice_comp
            es_ultima_fase = componente_finale and _e_ultima_fase_del_ciclo(codice_comp, centro.nome)
            qta_necessaria_base = round((o.qta_pianificata or 0) * comp['moltiplicatore'], 4)
            qta_necessaria = round(fabbisogno_effettivo.get(codice_comp, qta_necessaria_base), 4)
            fatti = fatti_per_componente.get((o.codice, componente_param), 0)
            # "WIP Station": pezzi fermi ad ALMENO questa fase contano come
            # "già fatto" qui tanto quanto una dichiarazione — SOLO additivo
            # (un codice senza righe WIP Station si comporta esattamente
            # come prima: fatti_eff == fatti). Questo NON è lo stesso
            # "ERRORE CONCETTUALE" descritto sotto: quella sottrazione
            # rimossa era sulla giacenza GREZZA totale (GiacenzaWood), un
            # campo che la Dichiarazione Libera stessa alimenta come
            # effetto collaterale — sottrarla qui creava un doppio
            # conteggio circolare. WIP Station invece è la suddivisione
            # PER FASE, oggi aggiornata automaticamente dalle dichiarazioni
            # APPROVATE (vedi _avanza_wip_fase_automatico): è esattamente
            # il dato che dice all'operaio "quanti pezzi mancano DAVVERO a
            # QUESTA fase", lo stesso già usato dal Monitor Live — non
            # applicarlo qui rischiava di far dichiarare l'intera quantità
            # dell'OP (287) invece del vero residuo (96).
            fatti_eff = fatti
            presenti_wip = 0
            wip_righe_comp = wip_per_codice.get(codice_comp)
            if wip_righe_comp:
                sequenza_richiesta = sequenza_per_centro_per_codice.get(codice_comp, {}).get(centro.id)
                if sequenza_richiesta is not None:
                    pezzi_wip_fase_o_oltre = sum(q for cid, q in wip_righe_comp.items()
                                                 if sequenza_per_centro_per_codice.get(codice_comp, {}).get(cid, -1)
                                                 >= sequenza_richiesta)
                    pezzi_wip_fase_o_oltre = min(pezzi_wip_fase_o_oltre,
                                                  giacenze_per_codice.get(codice_comp, pezzi_wip_fase_o_oltre))
                    # FIX 27/11/2026 (Mauri — T200DT OP-2026-000109, commessa 26110109): 300 TR2001
                    # curvati fermi in WIP (di altre commesse) chiudevano il Curvatubi anche per questo
                    # OP ("Da produrre 120" sull'Ordine di Lavoro, riga assente in Dichiarazione). Come
                    # fa l'OL, i pezzi WIP valgono per questo OP solo fino alla giacenza che gli spetta
                    # in ordine di priorita' (residuo progressivo), non tutti a ciascun OP.
                    if codice_comp != o.codice_articolo:
                        pezzi_wip_fase_o_oltre = min(pezzi_wip_fase_o_oltre,
                                                      max(residuo_per_op.get(o.id, {}).get(codice_comp, 0) or 0, 0))
                    presenti_wip = pezzi_wip_fase_o_oltre
                    fatti_eff = max(fatti, min(pezzi_wip_fase_o_oltre, qta_necessaria))
            # Credito "da valle" — vedi nota sopra su fatti_totali_per_componente
            # e _antenati_nella_catena_op: un pezzo già avanzato a uno stadio
            # SUCCESSIVO della stessa catena (un codice diverso di distinta
            # base di questo OP) resta "già fatto" qui per sempre, anche se
            # la sua giacenza/WIP come 'codice_comp' è nel frattempo scesa —
            # proprio perché è sceso PER QUESTO: è stato consumato per
            # produrre lo stadio successivo. Va quindi SOMMATO al residuo
            # ancora fisicamente presente come 'codice_comp' (fatti_eff
            # sopra), non confrontato con un max: sono due insiemi di pezzi
            # DISGIUNTI (quelli ancora fermi qui + quelli già passati
            # avanti), che insieme ricompongono il totale mai prodotto a
            # questo stadio. Tra i vari stadi successivi invece si prende
            # il MAX (non la somma): un pezzo avanzato fino a PINX110-B è
            # già conteggiato anche dentro il cumulativo di PINX110-A (lo
            # stesso pezzo, un passo più avanti) — sommarli sarebbe un
            # doppio conteggio dello stesso pezzo.
            credito_da_valle = _credito_da_valle(o, codice_comp, codici_di_questo_op,
                                                  figli_a_padri, fatti_totali_per_componente,
                                                  moltiplicatori={c['codice']: c['moltiplicatore']
                                                                  for c in componenti_per_op[o.id]},
                                                  giacenza_disponibile=_residuo_dichiarazione[0].get(o.id, _residuo_dichiarazione[1]))
            # DECISIONE DI ANGELO (07/10/2026, caso OP-2026-000063): se il
            # codice ha giacenza NEGATIVA il credito da valle non chiude la
            # riga (vedi _credito_valle_applicabile): resta dichiarabile e
            # compare un avviso breve.
            credito_da_valle, credito_non_dichiarato = _credito_valle_applicabile(codice_comp, credito_da_valle)
            # FIX 12/10/2026 (OP-2026-000072, OL Saldatura LIST/047: PINX110-A/B 'Prodotti 158,
            # Da Produrre 0' con Residuo 416 a piede pagina): i pezzi gia' dichiarati qui
            # CONTENGONO gia' quelli poi passati a valle — sommare il credito da valle ai
            # dichiarati li contava due volte. Coperto = MAX(dichiarati, presenti qui + a valle).
            # Pezzi gia' presenti a magazzino per QUESTO OP (dopo gli OP a priorita'
            # maggiore), ristretti alla fase via WIP Station: stessa formula di
            # _lista_lavoro_op. MAX con i dichiarati (mai somma): i pezzi dichiarati
            # da questo OP sono gia' dentro la giacenza — nessun doppio conteggio.
            # Solo dove la giacenza dice con certezza che la fase e' gia' fatta: prima
            # fase del ciclo (il codice esiste a magazzino solo dopo di essa), oppure
            # codice con WIP Station compilata. Per una fase successiva SENZA WIP la
            # giacenza e' ambigua (i pezzi potrebbero essere fermi a una fase prima):
            # resta il comportamento precedente.
            seq_codice = sequenza_per_centro_per_codice.get(codice_comp, {})
            prima_fase = (not seq_codice) or seq_codice.get(centro.id) == min(seq_codice.values())
            # Mai la giacenza del prodotto finito dell'OP stesso (vedi _netta_e_esplodi_wood).
            if codice_comp == o.codice_articolo:
                presenti_stock = 0
            elif prima_fase or wip_per_codice.get(codice_comp):
                presenti_stock = max(residuo_per_op.get(o.id, {}).get(codice_comp, 0) or 0, 0)
                presenti_stock = _gia_disponibile_per_fase(codice_comp, centro.id, presenti_stock, wip_per_codice)
            else:
                presenti_stock = 0
            presenti_qui = max(presenti_wip, presenti_stock)
            fatti_eff = min(qta_necessaria, max(fatti_eff, presenti_qui + credito_da_valle))
            a_valle_non_dichiarati = int(max(min(qta_necessaria, credito_non_dichiarato) - fatti_eff, 0))
            # Nota storica: la vecchia SOTTRAZIONE della giacenza dal saldo era un
            # doppio conteggio (la dichiarazione stessa alimenta il magazzino). Ora la
            # giacenza entra con un MAX contro i dichiarati (sopra), non sommata:
            # cosi' la scorta preesistente chiude la riga senza contare due volte.
            saldo = max(qta_necessaria - fatti_eff, 0)
            if diagnosi:
                nascoste.append({'op': o.codice, 'codice': codice_comp, 'centro': centro.nome,
                                 'qta_necessaria': qta_necessaria, 'qta_necessaria_base': qta_necessaria_base,
                                 'fatti_dichiarati_qui': fatti, 'presenti_wip': presenti_wip,
                                 'presenti_stock_riservati_op': presenti_stock, 'prima_fase': prima_fase,
                                 'credito_da_valle': credito_da_valle, 'credito_non_dichiarato': credito_non_dichiarato,
                                 'fatti_effettivi': fatti_eff, 'saldo': saldo,
                                 'motivo': 'VISIBILE' if saldo > 0 else 'nascosta: saldo 0 (coperta da '
                                 + ', '.join(n for n, v in (('dichiarazioni', fatti), ('WIP', presenti_wip),
                                                            ('giacenza riservata all\'OP', presenti_stock),
                                                            ('credito da valle', credito_da_valle)) if v) + ')'})
            if saldo <= 0:
                continue  # già completato su questo centro: non dichiarabile
            gruppo_componenti.append({
                'componente': componente_param, 'componente_finale': es_ultima_fase,
                'codice_lavorato': codice_comp, 'descrizione': descrizione_per_codice.get(codice_comp, ''),
                'qta_necessaria': qta_necessaria, 'fatti': fatti, 'saldo': saldo,
                'reintegro_da_scarto_a_valle': qta_necessaria > qta_necessaria_base,
                'avviso_a_valle': a_valle_non_dichiarati,
            })
        if not gruppo_componenti:
            continue
        risultato.append({
            'codice': o.codice, 'codice_articolo': o.codice_articolo, 'descrizione': o.descrizione,
            'commessa': o.commessa, 'priorita': o.priorita,
            'qta_pianificata': o.qta_pianificata, 'qta_buona': o.qta_buona, 'qta_scarto': o.qta_scarto,
            'saldo': max((o.qta_pianificata or 0) - (o.qta_buona or 0), 0),
            'componenti': gruppo_componenti,
        })
    if diagnosi:
        return jsonify({'diagnosi': nascoste, 'righe': risultato})
    return jsonify(risultato)


@pp_bp.get('/api/dichiarazione-produzione/diagnosi')
def api_dichiarazione_diagnosi():
    """Perche' un OP non compare (o compare) in Dichiarazione Produzione, centro per centro.
    Uso dal browser: /api/dichiarazione-produzione/diagnosi?op=OP-2026-000109"""
    from flask import current_app
    op = (request.args.get('op') or '').strip()
    if not op:
        return jsonify(ok=False, error='indica ?op=OP-AAAA-NNNNNN'), 400
    esito = {}
    for c in CentroCostoWood.query.filter_by(esterno=False).order_by(CentroCostoWood.nome).all():
        with current_app.test_request_context(query_string={'diagnosi': '1', 'op': op}):
            r = api_dichiarazione_op_aperti(c.id)
        dati = r.get_json() if hasattr(r, 'get_json') else {}
        righe = [d for d in (dati or {}).get('diagnosi', []) if d.get('codice') and 'non passa da' not in d.get('motivo', '')]
        if righe or not esito:
            esito[c.nome] = righe or (dati or {}).get('diagnosi', [])[:1]
    return jsonify(ok=True, op=op, centri=esito)


@pp_bp.post('/api/dichiarazione-produzione')
def api_dichiarazione_crea():
    """Il capo reparto dichiara: crea SOLO, nessun accesso a modifica/storico.
    'componente' opzionale: quale codice della distinta base si sta
    dichiarando (None/assente = prodotto finito dell'OP).
    'consumi' opzionale: {codice: quantità} — se il capo ha corretto le
    quantità nella maschera di anteprima, si scarica quello invece dello
    standard di distinta (vedi _registra_evento_consuntivo).

    Blocco eccedenza produzione: se i pezzi buoni dichiarati (sommati a
    quelli già fatti su questa riga) superano la quantità pianificata di
    oltre SOGLIA_ECCEDENZA_PCT_DICHIARAZIONE, la dichiarazione viene
    RIFIUTATA — un'eccedenza così grande quasi certamente segnala scarti
    o un errore, non va lasciata passare in automatico. Sblocco solo con
    un Modulo Non Conformità 8D (semplificato) APPROVATO da Angelo per
    ESATTAMENTE questa quantità — vedi ModuloNonConformita8D."""
    d = request.get_json(force=True)
    # Badge del Totem Alessandro (16/10/2026): chi dichiara. Vale solo per il totem.
    operatore_badge, errore_badge = operatore_dichiarazione(d)
    if errore_badge:
        return jsonify(ok=False, error=errore_badge, badge_richiesto=True), 401
    o = OrdineProduzione.query.filter_by(codice=(d.get('op_code') or '').strip()).first()
    if not o:
        return jsonify(ok=False, error='Ordine di produzione non trovato'), 404
    centro = CentroCostoWood.query.get(d.get('centro_id'))
    if not centro:
        return jsonify(ok=False, error='Centro di costo non trovato'), 404
    componente = (d.get('componente') or '').strip() or None
    try:
        good = _integer(d.get('pezzi_buoni', 0), 'Pezzi buoni')
        scrap = _integer(d.get('pezzi_scarto', 0), 'Pezzi scarto')
        tempo = _integer(d.get('tempo_minuti', 0), 'Tempo')
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    if good <= 0 and scrap <= 0:
        return jsonify(ok=False, error='Dichiara almeno un pezzo buono o di scarto'), 400

    consumi_override = None
    if 'consumi' in d and isinstance(d['consumi'], dict):
        consumi_override = {}
        for cod, qta in d['consumi'].items():
            try:
                qta_f = float(qta)
            except (TypeError, ValueError):
                continue
            if qta_f > 0:
                consumi_override[cod] = qta_f

    blocco_wip = (_verifica_wip_fase_precedente(o, centro, componente, good, scrap)
                  or _verifica_semilavorati_disponibili(o, centro, componente, good, scrap, consumi_override))
    if blocco_wip:
        return jsonify(blocco_wip), 409

    if good > 0:
        blocco = _verifica_eccedenza_dichiarazione(o, centro, componente, good)
        if blocco:
            return jsonify(blocco), 409

    ts, errore_data = _data_di_carico(d.get('data_carico'))
    if errore_data:
        return jsonify(ok=False, error=errore_data), 400
    event_id = str(uuid.uuid4())
    from flask import g as _richiesta
    _richiesta.data_movimenti = ts if ts.date() != datetime.utcnow().date() else None
    try:
        avviso_magazzino = _registra_evento_consuntivo(o, centro.nome, ts, good, scrap, tempo, event_id,
                                                         componente=componente, consumi_override=consumi_override,
                                                         approvato_direzione=True, operatore=operatore_badge)
    finally:
        _richiesta.data_movimenti = None

    # Se questa dichiarazione era autorizzata da un 8D approvato, lo consuma:
    # non autorizza più nessuna dichiarazione futura, un'eccedenza successiva
    # richiede un nuovo modulo.
    if good > 0:
        modulo = (ModuloNonConformita8D.query
                  .filter_by(op_code=o.codice, centro_costo_id=centro.id, componente=componente,
                             stato='APPROVATO', qta_richiesta=good).order_by(ModuloNonConformita8D.id.desc()).first())
        if modulo:
            modulo.stato = 'CONSUMATO'
            modulo.event_id_consumato = event_id

    db.session.commit()
    # La dichiarazione è comunque registrata (mai bloccata da un problema di
    # magazzino) — ma se lo scarico/carico giacenza è fallito, l'operatore
    # deve saperlo SUBITO invece che scoprirlo da una giacenza sbagliata
    # settimane dopo: 'avviso' non blocca nulla, è solo visibile.
    return jsonify(ok=True, event_id=event_id, ordine=_ordine(o), avviso_magazzino=avviso_magazzino)


GIORNI_MAX_DATA_CARICO = 60


def _data_di_carico(valore):
    """DATA DI CARICO della dichiarazione (Mauri, 10/12/2026): 'YYYY-MM-DD' scelta nella maschera di
    conferma, per caricare oggi una produzione fatta giorni fa. Vuota o oggi = adesso. Non nel futuro
    e non oltre GIORNI_MAX_DATA_CARICO giorni fa. Ritorna (datetime UTC, errore)."""
    adesso = datetime.utcnow()
    valore = str(valore or '').strip()
    if not valore:
        return adesso, None
    try:
        giorno = datetime.strptime(valore[:10], '%Y-%m-%d').date()
    except ValueError:
        return adesso, 'Data di carico non valida.'
    if giorno > adesso.date():
        return adesso, 'La data di carico non può essere nel futuro.'
    if (adesso.date() - giorno).days > GIORNI_MAX_DATA_CARICO:
        return adesso, f'La data di carico non può essere più vecchia di {GIORNI_MAX_DATA_CARICO} giorni.'
    if giorno == adesso.date():
        return adesso, None
    return datetime.combine(giorno, adesso.time()), None


def _verifica_wip_fase_precedente(o, centro, componente, good, scrap):
    """
    Blocco richiesto da Mauri/Angelo (07/10/2026, Z01 di OP-2026-000063):
    non si dichiara una fase SUCCESSIVA di un codice con Ciclo di Lavoro a
    piu' fasi se la fase PRECEDENTE non ha in WIP (WipFaseWood) abbastanza
    pezzi, o non ha nessuna riga WIP. Prima si dichiara la fase precedente
    (o si inserisce il WIP in 'WIP Station' per lo stock preesistente):
    altrimenti magazzino e WIP si sfalsano (400 forati senza 400 piegati).
    Solo per la dichiarazione manuale: gli eventi MasterWork restano in
    stand-by e non vengono mai rifiutati qui (non si perde un dato).
    Ritorna None se si puo' procedere, altrimenti il dict di errore."""
    codice = componente or o.codice_articolo
    fasi = (CicloLavoroWood.query.filter_by(codice=codice)
            .order_by(CicloLavoroWood.sequenza).all())
    if len(fasi) < 2:
        return None
    idx = next((i for i, f in enumerate(fasi)
                if f.centro_costo and _fasi_corrispondono(f.centro_costo.nome, centro.nome)), None)
    if idx is None or idx == 0:
        return None
    prec = fasi[idx - 1]
    nome_prec = prec.centro_costo.nome if prec.centro_costo else 'fase precedente'
    riga = WipFaseWood.query.filter_by(codice=codice, centro_costo_id=prec.centro_costo_id).first()
    disponibile = int((riga.quantita or 0) if riga else 0)
    richiesti = (good or 0) + (scrap or 0)
    if richiesti <= disponibile:
        return None
    if disponibile <= 0:
        msg = (f'{codice}: alla fase precedente «{nome_prec}» non risulta nessun pezzo (WIP vuoto o assente). '
               f'Dichiara prima «{nome_prec}», oppure inserisci il WIP in WIP Station se i pezzi esistevano già.')
    else:
        msg = (f'{codice}: alla fase precedente «{nome_prec}» risultano solo {disponibile} pezzi, '
               f'ne stai dichiarando {richiesti}. Dichiara prima «{nome_prec}» (o riduci la quantità a {disponibile}).')
    return {'ok': False, 'error': msg, 'wip_insufficiente': True,
            'fase_precedente': nome_prec, 'disponibile': disponibile}


def _disponibile_semilavorato(codice):
    """Pezzi di un semilavorato davvero utilizzabili da chi lo consuma: se ha
    un ciclo a piu' fasi e una suddivisione WIP, contano solo quelli arrivati
    all'ULTIMA fase (gli altri non sono ancora finiti); altrimenti la giacenza."""
    fasi = (CicloLavoroWood.query.filter_by(codice=codice)
            .order_by(CicloLavoroWood.sequenza).all())
    if len(fasi) >= 2 and WipFaseWood.query.filter_by(codice=codice).first():
        riga = WipFaseWood.query.filter_by(codice=codice, centro_costo_id=fasi[-1].centro_costo_id).first()
        return float(riga.quantita or 0) if riga else 0.0
    g = GiacenzaWood.query.get(codice)
    return float(g.quantita or 0) if g else 0.0


def _verifica_semilavorati_disponibili(o, centro, componente, good, scrap, consumi_override=None):
    """
    Seconda parte del blocco di Mauri/Angelo (07/10/2026, TR2006-L dichiarato
    senza TR2006 disponibili): dichiarando un codice alla sua PRIMA fase si
    consumano i suoi figli di distinta che hanno un proprio ciclo
    (semilavorati) — TUTTI devono essere disponibili in quantita' sufficiente
    (giacenza, o WIP all'ultima fase se multi-fase). Anche le materie prime
    pure non possono andare in negativo (avviso 'chiama Angelo'). I figli
    'contestuali' (one-piece-flow) non sono bloccati qui.
    Ritorna None se si puo' procedere, altrimenti il dict di errore."""
    componente_finale = not componente or componente == o.codice_articolo
    codice = o.codice_articolo if componente_finale else componente
    if not _e_prima_fase_del_ciclo(codice, centro.nome):
        return None
    richiesti = (good or 0) + (scrap or 0)
    if richiesti <= 0:
        return None
    if consumi_override:
        consumi = dict(consumi_override)
    else:
        consumi, _contestuali, _legacy = _calcola_consumi_standard(o, componente_finale, componente, richiesti)
    mancanti, mancanti_mp = [], []
    for cod, qta in consumi.items():
        if not qta or qta <= 0:
            continue
        if CicloLavoroWood.query.filter_by(codice=cod).first() is None:
            # Materia prima / componente d'acquisto: NON deve andare in negativo
            # (richiesta Mauri, 07/10/2026) -> si chiama Angelo che aggiorna il magazzino.
            g = GiacenzaWood.query.get(cod)
            disp = float(g.quantita or 0) if g else 0.0
            if disp + 1e-9 < qta:
                mancanti_mp.append((cod, disp, qta))
            continue
        disp = _disponibile_semilavorato(cod)
        if disp + 1e-9 < qta:
            mancanti.append((cod, disp, qta))
    if not mancanti and not mancanti_mp:
        return None
    parti = []
    if mancanti:
        dettaglio = ' — '.join(f'{c}: disponibili {d:g}, servono {q:g}' for c, d, q in mancanti)
        nomi = ', '.join(c for c, _d, _q in mancanti)
        parti.append(f'Mancano i semilavorati. {dettaglio}. Dichiara prima {nomi} '
                     f'(o inserisci il WIP in WIP Station se i pezzi esistevano già).')
    if mancanti_mp:
        dettaglio = ' — '.join(f'{c}: a magazzino {d:g}, servono {q:g}' for c, d, q in mancanti_mp)
        parti.append(f'Materie prime insufficienti. {dettaglio}. '
                     f'CHIAMA ANGELO CHE AGGIORNI IL MAGAZZINO, ALTRIMENTI È IN NEGATIVO.')
    msg = f'{codice}: ' + ' '.join(parti)
    return {'ok': False, 'error': msg, 'wip_insufficiente': True,
            'chiama_angelo': bool(mancanti_mp),
            'semilavorati_mancanti': [{'codice': c, 'disponibili': d, 'servono': q} for c, d, q in mancanti],
            'materie_prime_mancanti': [{'codice': c, 'disponibili': d, 'servono': q} for c, d, q in mancanti_mp]}


SOGLIA_ECCEDENZA_PCT_DICHIARAZIONE = 20  # oltre questa % sopra il pianificato, blocco automatico


def _qta_necessaria_riga(o, componente):
    """Quantità pianificata per QUESTA riga (prodotto finito o componente
    specifico) — moltiplicatore di distinta × qta_pianificata dell'OP.
    None se il componente non è riconosciuto nella distinta (non blocca:
    senza un pianificato di riferimento non si può giudicare un'eccedenza)."""
    try:
        comp_list = _esplodi_componenti_op(o)
    except Exception:
        return None
    target = componente or o.codice_articolo
    match = next((c for c in comp_list if c['codice'] == target), None)
    if not match:
        return None
    return round((o.qta_pianificata or 0) * match['moltiplicatore'], 4)


def _verifica_eccedenza_dichiarazione(o, centro, componente, good):
    """
    Controlla se GOOD pezzi (sommati a quelli già dichiarati su questa
    riga) eccedono il pianificato di oltre SOGLIA_ECCEDENZA_PCT_DICHIARAZIONE.
    Ritorna None se si può procedere, altrimenti il dict di errore da
    restituire al chiamante (già pronto per jsonify).
    """
    qta_necessaria = _qta_necessaria_riga(o, componente)
    if not qta_necessaria or qta_necessaria <= 0:
        return None  # nessun pianificato di riferimento: non blocchiamo alla cieca

    # Confronto TOLLERANTE (_fasi_corrispondono), non un'uguaglianza esatta
    # — stesso bug reale già corretto altrove: MasterWork manda in 'fase'
    # un testo libero per articolo, non il nome esatto del Centro di Costo.
    eventi_riga = (EventoConsuntivoPP.query
                   .filter(EventoConsuntivoPP.op_code == o.codice,
                           EventoConsuntivoPP.componente == componente if componente
                           else EventoConsuntivoPP.componente.is_(None)).all())
    gia_fatti = sum(e.pezzi_buoni or 0 for e in eventi_riga if _fasi_corrispondono(centro.nome, e.fase))
    nuovo_totale = gia_fatti + good
    eccedenza_pct = round(max(0, (nuovo_totale - qta_necessaria) / qta_necessaria * 100), 1)
    if eccedenza_pct <= SOGLIA_ECCEDENZA_PCT_DICHIARAZIONE:
        return None

    # Un 8D approvato per ESATTAMENTE questa quantità la sblocca UNA volta.
    modulo = (ModuloNonConformita8D.query
              .filter_by(op_code=o.codice, centro_costo_id=centro.id, componente=componente,
                         stato='APPROVATO', qta_richiesta=good).order_by(ModuloNonConformita8D.id.desc()).first())
    if modulo:
        return None

    return {
        'ok': False,
        'error': (f'Dichiarazione bloccata: {good} pezzi (totale {nuovo_totale} su questa riga) '
                  f'superano il pianificato ({qta_necessaria}) del {eccedenza_pct}%, oltre la soglia '
                  f'del {SOGLIA_ECCEDENZA_PCT_DICHIARAZIONE}% — probabile scarto/errore da segnalare. '
                  f'Serve un Modulo Non Conformità 8D approvato da Angelo per procedere.'),
        'richiede_8d': True,
        'qta_necessaria': qta_necessaria, 'gia_fatti': gia_fatti,
        'qta_richiesta': good, 'eccedenza_pct': eccedenza_pct,
    }


@pp_bp.post('/api/non-conformita-8d')
def api_non_conformita_8d_crea():
    """Apre un Modulo Non Conformità 8D (semplificato) per un'eccedenza di
    produzione bloccata — va in coda per l'autorizzazione di Angelo."""
    d = request.get_json(force=True)
    o = OrdineProduzione.query.filter_by(codice=(d.get('op_code') or '').strip()).first()
    if not o:
        return jsonify(ok=False, error='Ordine di produzione non trovato'), 404
    centro = CentroCostoWood.query.get(d.get('centro_id'))
    if not centro:
        return jsonify(ok=False, error='Centro di costo non trovato'), 404
    componente = (d.get('componente') or '').strip() or None
    try:
        good = _integer(d.get('pezzi_buoni', 0), 'Pezzi buoni')
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    if good <= 0:
        return jsonify(ok=False, error='Quantità non valida'), 400

    qta_necessaria = _qta_necessaria_riga(o, componente)
    if not qta_necessaria or qta_necessaria <= 0:
        return jsonify(ok=False, error='Riga non riconosciuta nella distinta: nessun pianificato di riferimento'), 400
    # Confronto TOLLERANTE (_fasi_corrispondono), non un'uguaglianza esatta
    # — stesso bug reale già corretto altrove: MasterWork manda in 'fase'
    # un testo libero per articolo, non il nome esatto del Centro di Costo.
    eventi_riga = (EventoConsuntivoPP.query
                   .filter(EventoConsuntivoPP.op_code == o.codice,
                           EventoConsuntivoPP.componente == componente if componente
                           else EventoConsuntivoPP.componente.is_(None)).all())
    gia_fatti = sum(e.pezzi_buoni or 0 for e in eventi_riga if _fasi_corrispondono(centro.nome, e.fase))
    eccedenza_pct = round(max(0, (gia_fatti + good - qta_necessaria) / qta_necessaria * 100), 1)

    modulo = ModuloNonConformita8D(
        op_code=o.codice, centro_costo_id=centro.id, componente=componente,
        qta_pianificata_riga=qta_necessaria, qta_gia_fatta=gia_fatti, qta_richiesta=good,
        eccedenza_pct=eccedenza_pct,
        descrizione_problema=(d.get('descrizione_problema') or '').strip(),
        causa_probabile=(d.get('causa_probabile') or '').strip(),
        azione_immediata=(d.get('azione_immediata') or '').strip(),
    )
    db.session.add(modulo)
    db.session.commit()
    return jsonify(ok=True, id=modulo.id)


@pp_bp.get('/api/non-conformita-8d')
def api_non_conformita_8d_lista():
    """Coda per Angelo — SOLO PIN capo. Di default solo IN_ATTESA; ?tutti=1
    per vedere anche le decise (storico)."""
    if not _verifica_pin_capo(request.args):
        return jsonify(ok=False, error='PIN capo non valido'), 403
    q = ModuloNonConformita8D.query
    if request.args.get('tutti') != '1':
        q = q.filter_by(stato='IN_ATTESA')
    moduli = q.order_by(ModuloNonConformita8D.creato_il.desc()).limit(100).all()
    op_codes = {m.op_code for m in moduli}
    articolo_per_op = {o.codice: o.codice_articolo for o in
                       OrdineProduzione.query.filter(OrdineProduzione.codice.in_(op_codes)).all()}
    centri = {c.id: c.nome for c in CentroCostoWood.query.filter(
        CentroCostoWood.id.in_({m.centro_costo_id for m in moduli})).all()}
    return jsonify(ok=True, moduli=[{
        'id': m.id, 'op_code': m.op_code, 'codice_articolo': articolo_per_op.get(m.op_code, '—'),
        'centro_nome': centri.get(m.centro_costo_id, '—'), 'componente': m.componente,
        'qta_pianificata_riga': m.qta_pianificata_riga, 'qta_gia_fatta': m.qta_gia_fatta,
        'qta_richiesta': m.qta_richiesta, 'eccedenza_pct': m.eccedenza_pct,
        'descrizione_problema': m.descrizione_problema, 'causa_probabile': m.causa_probabile,
        'azione_immediata': m.azione_immediata, 'stato': m.stato,
        'creato_il': m.creato_il.strftime('%d/%m/%Y %H:%M'),
        'deciso_il': m.deciso_il.strftime('%d/%m/%Y %H:%M') if m.deciso_il else None,
        'nota_decisione': m.nota_decisione,
    } for m in moduli])


@pp_bp.post('/api/non-conformita-8d/<int:mid>/decidi')
def api_non_conformita_8d_decidi(mid):
    """Angelo approva o respinge — SOLO PIN capo. 'approva': true/false,
    'nota' opzionale."""
    d = request.get_json(force=True)
    if not _verifica_pin_capo(d):
        return jsonify(ok=False, error='PIN capo non valido'), 403
    m = ModuloNonConformita8D.query.get_or_404(mid)
    if m.stato != 'IN_ATTESA':
        return jsonify(ok=False, error=f'Modulo già deciso ({m.stato})'), 409
    m.stato = 'APPROVATO' if d.get('approva') else 'RESPINTO'
    m.nota_decisione = (d.get('nota') or '').strip()
    m.deciso_il = datetime.utcnow()
    db.session.commit()
    return jsonify(ok=True, stato=m.stato)



def _trova_codici_padre_immediati(codice, ordine):
    """
    Tutti i padri immediati di 'codice' — se lo stesso componente (un
    semilavorato, o una materia prima/laserato acquistato esternamente) va
    in PIÙ prodotti diversi, li mostra TUTTI invece di nasconderli per
    ambiguità: un campo vuoto non aiuta chi deve rietichettare un pezzo
    trovato in officina senza nessun contesto di commessa — sapere che
    "va in A, B o C" è comunque un indizio utile, anche se non decisivo.
    """
    if not codice:
        return []

    # Se conosciamo l'OP, percorriamo solo la sua distinta attiva: così un
    # componente riutilizzato in più prodotti non viene associato a un padre
    # che in QUESTO ordine specifico non c'entra. La radice dell'OP, per
    # definizione, non ha un padre in questo contesto anche se compare come
    # figlio in un'altra distinta.
    if ordine and ordine.codice_articolo:
        if codice == ordine.codice_articolo:
            return []
        mappa = _carica_mappa_distinta_base_wood()
        trovati = set()

        def visita(padre, percorso, profondita=0):
            if padre in percorso or profondita > 15:
                return
            percorso = percorso | {padre}
            for riga in _righe_bom_attive_wood(padre, mappa=mappa):
                if riga.codice_figlio == codice:
                    trovati.add(padre)
                else:
                    visita(riga.codice_figlio, percorso, profondita + 1)

        visita(ordine.codice_articolo, set())
        return sorted(trovati)

    # Senza OP (es. Rietichettatura): la distinta base GLOBALE, tutti i
    # padri diretti trovati, non solo quando è uno solo.
    candidati = DistintaBaseWood.query.filter_by(codice_figlio=codice).all()
    return sorted({r.codice_padre for r in candidati})


def _trova_tutte_le_radici_finali(codice, ordine):
    """
    Tutti i prodotti finiti (radice della distinta, mai a loro volta figli
    di nessuno) sotto cui compare 'codice' da qualche parte — un
    semilavorato o una materia prima/laserato acquistato esternamente può
    finire in più prodotti finiti DIVERSI, non solo uno. Mostrarli TUTTI
    (invece del solo primo trovato) è quello che serve per la
    Rietichettatura: un pezzo senza etichetta trovato in officina, senza
    nessun Ordine di Produzione a fare da contesto.
    """
    if not codice:
        return []
    if ordine and ordine.codice_articolo:
        # Con un OP il contesto è già noto e univoco: la radice è quella,
        # punto — a meno che 'codice' SIA già quella radice.
        return [] if codice == ordine.codice_articolo else [ordine.codice_articolo]

    mappa_inversa = {}
    for riga in DistintaBaseWood.query.all():
        mappa_inversa.setdefault(riga.codice_figlio, set()).add(riga.codice_padre)

    radici = set()

    def risali(c, percorso):
        if c in percorso or len(percorso) > 15:
            return
        percorso = percorso | {c}
        padri = mappa_inversa.get(c)
        if not padri:
            radici.add(c)
            return
        for p in padri:
            risali(p, percorso)

    risali(codice, set())
    radici.discard(codice)  # 'codice' non è mai padre di se stesso
    return sorted(radici)


@pp_bp.get('/scheda-materiale-stampa')
def pagina_scheda_materiale_stampa():
    """
    Scheda Identificazione Materiale in Produzione, formato A4.

    Per i codici multi-fase l'operatore sceglie esplicitamente quale fase
    stampare. Ogni scheda mostra la fase selezionata e quella successiva; se
    la selezionata è l'ultima, mostra invece il padre immediato e la prima
    lavorazione prevista dal ciclo del padre.

    Il campo "Codice padre" in cima mostra invece SEMPRE la radice finale
    della distinta — il prodotto finito che verrà venduto (il "padre dei
    padri", su richiesta esplicita). Con un OP è semplicemente
    codice_articolo dell'OP. SENZA un OP (Rietichettatura — un pezzo senza
    etichetta trovato in officina, nessuna commessa di riferimento), lo
    stesso componente può risalire a PIÙ prodotti finiti diversi: si
    mostrano TUTTI, non solo il primo trovato — un campo vuoto non aiuta
    chi deve rietichettare, sapere "va in A, B o C" è comunque un indizio
    utile. Stessa cosa per il genitore immediato (usato per dire "porta
    questo pezzo a quale assemblaggio successivo") e per i laserati
    acquistati esternamente che finiscono in più codici: si mostrano tutti.
    """
    codice = (request.args.get('codice') or '').strip()
    descrizione = (request.args.get('descrizione') or '').strip()
    quantita = (request.args.get('quantita') or '').strip()
    centro_id = request.args.get('centro_id', type=int)
    fase_sequenza = request.args.get('fase_sequenza', type=int)
    op_code = (request.args.get('op_code') or '').strip()

    ordine = OrdineProduzione.query.filter_by(codice=op_code).first() if op_code else None
    codici_padre = _trova_codici_padre_immediati(codice, ordine)
    codici_padre_finali = _trova_tutte_le_radici_finali(codice, ordine)

    fasi_ciclo = []
    fase_eseguita = None
    fase_prossima = None
    prima_fase_padre = None
    if codice:
        fasi_ciclo = (CicloLavoroWood.query.filter_by(codice=codice)
                      .order_by(CicloLavoroWood.sequenza).all())

        # Con più fasi non scegliamo implicitamente il centro da cui è stata
        # aperta la stampa: l'operatore deve indicare l'etichetta desiderata.
        if len(fasi_ciclo) > 1 and fase_sequenza is None:
            return render_template('produzione_pp/scheda_materiale_selezione_fase.html',
                codice=codice, descrizione=descrizione, quantita=quantita,
                centro_id=centro_id, op_code=op_code, fasi_ciclo=fasi_ciclo)

        if fase_sequenza is not None:
            fase_eseguita = next(
                (fase for fase in fasi_ciclo if fase.sequenza == fase_sequenza), None)
            if fase_eseguita is None and fasi_ciclo:
                return render_template(
                    'produzione_pp/scheda_materiale_selezione_fase.html',
                    codice=codice, descrizione=descrizione, quantita=quantita,
                    centro_id=centro_id, op_code=op_code, fasi_ciclo=fasi_ciclo,
                    errore_selezione='La fase richiesta non esiste: selezionare una fase valida.'), 400
        elif len(fasi_ciclo) == 1:
            fase_eseguita = fasi_ciclo[0]
        else:
            # Retrocompatibilità per codici senza selezione esplicita.
            fase_eseguita = next(
                (fase for fase in fasi_ciclo if fase.centro_costo_id == centro_id), None)

        if fase_eseguita:
            fase_prossima = next(
                (fase for fase in fasi_ciclo
                 if fase.sequenza > fase_eseguita.sequenza), None)
            # La 'prima fase del padre' si mostra in dettaglio SOLO quando il
            # padre è univoco (un solo candidato): con più padri diversi
            # mostrare la prima fase di ognuno affollerebbe l'etichetta senza
            # aiutare — meglio elencare i codici possibili e lasciare che sia
            # l'operatore, guardando il pezzo, a riconoscere quello giusto.
            if fase_prossima is None and len(codici_padre) == 1:
                prima_fase_padre = (CicloLavoroWood.query.filter_by(codice=codici_padre[0])
                                    .order_by(CicloLavoroWood.sequenza).first())

    return render_template('produzione_pp/scheda_materiale_stampa.html',
        codice=codice, codici_padre=codici_padre, codici_padre_finali=codici_padre_finali,
        descrizione=descrizione, quantita=quantita,
        fasi_ciclo=fasi_ciclo, fase_eseguita=fase_eseguita,
        fase_prossima=fase_prossima, prima_fase_padre=prima_fase_padre)


def _fmt_qta_etichetta(valore):
    """Quantità senza decimali inutili (132.0 → '132', 2.5 → '2,5')."""
    if valore is None or valore == '':
        return ''
    try:
        numero = float(str(valore).replace(',', '.'))
    except (TypeError, ValueError):
        return str(valore)
    if numero == int(numero):
        return str(int(numero))
    return f'{numero:g}'.replace('.', ',')


def _descrizione_interna_codice(codice):
    """
    Descrizione INTERNA del codice (ArticoloML, poi riserva locale
    DescrizioneCodiceWood) — sulle etichette di magazzino è meglio la
    nostra descrizione di quella scritta dal fornitore sul DDT.
    """
    if not codice:
        return ''
    try:
        a = ArticoloML.query.filter_by(sku=codice).first()
        if a and a.descrizione:
            return a.descrizione
    except Exception:
        db.session.rollback()
    d = DescrizioneCodiceWood.query.get(codice)
    return d.descrizione if d and d.descrizione else ''


def _scheda_magazzino_da_riga_ddt(riga, ddt, quantita_forzata=None):
    qta = quantita_forzata
    if qta is None:
        qta = riga.quantita_verificata if riga.quantita_verificata is not None else riga.quantita
    return {
        'codice': riga.codice,
        'descrizione': _descrizione_interna_codice(riga.codice) or riga.descrizione or '',
        'codici_padre': _trova_tutte_le_radici_finali(riga.codice, None),
        'quantita': _fmt_qta_etichetta(qta),
        'fornitore': ddt.fornitore or '',
        'numero_ddt': ddt.numero_ddt or '',
        'data_ddt': ddt.data_ddt or '',
        'rif_oa': riga.ordine_n_riferimento or '',
        'ubicazione': riga.ubicazione_allocata or '',
    }


@pp_bp.get('/scheda-magazzino-stampa')
def pagina_scheda_magazzino_stampa():
    """
    Scheda Identificazione MAGAZZINO — etichetta per merce in giacenza
    (materie prime, laserati acquistati, semilavorati a scorta), SEPARATA
    dalla Scheda Identificazione Materiale in Produzione: niente fase
    eseguita / prossima fase, massima evidenza a CODICE, DESCRIZIONE,
    CODICI PADRE e QUANTITÀ, più i riferimenti di ingresso (fornitore,
    DDT, data, rif. OA, ubicazione).

    Due modi:
      - ?ddt_id=N → UNA PAGINA PER OGNI RIGA del DDT di ingresso, tutte in
        un unico documento (Stampa → Salva come PDF = un solo PDF): si
        stampano quando arriva il bancale. Quantità = verificata se c'è,
        altrimenti dichiarata sul DDT.
      - ?codice=X[&quantita=Q] → una sola scheda; i riferimenti di
        ingresso si prendono dall'ultimo DDT in cui è arrivato quel codice
        (prima i confermati), se esiste.
    """
    schede = []
    ddt_id = request.args.get('ddt_id', type=int)
    if ddt_id:
        ddt = DDTCaricoWood.query.get_or_404(ddt_id)
        for riga in sorted(ddt.righe, key=lambda r: r.id):
            if riga.codice:
                schede.append(_scheda_magazzino_da_riga_ddt(riga, ddt))
        titolo = f'DDT {ddt.numero_ddt or ddt.filename} — {ddt.fornitore or ""}'.strip(' —')
    else:
        codice = (request.args.get('codice') or '').strip()
        descrizione = (request.args.get('descrizione') or '').strip()
        quantita = (request.args.get('quantita') or '').strip()
        if codice:
            riga = (RigaDDTCaricoWood.query.join(DDTCaricoWood)
                    .filter(db.func.upper(RigaDDTCaricoWood.codice) == codice.upper())
                    .order_by(DDTCaricoWood.confermato.desc(), DDTCaricoWood.caricato_il.desc(),
                              RigaDDTCaricoWood.id.desc())
                    .first())
            if riga:
                scheda = _scheda_magazzino_da_riga_ddt(riga, riga.ddt, quantita_forzata=quantita or '')
            else:
                scheda = {'codice': codice, 'codici_padre': _trova_tutte_le_radici_finali(codice, None),
                          'descrizione': '', 'quantita': '', 'fornitore': '', 'numero_ddt': '',
                          'data_ddt': '', 'rif_oa': '', 'ubicazione': ''}
            scheda['codice'] = codice
            scheda['descrizione'] = descrizione or scheda['descrizione'] or _descrizione_interna_codice(codice)
            scheda['quantita'] = _fmt_qta_etichetta(quantita)
            schede.append(scheda)
        titolo = codice

    return render_template('produzione_pp/scheda_magazzino_stampa.html', schede=schede, titolo=titolo)


@pp_bp.get('/api/dichiarazione-produzione/anteprima')
def api_dichiarazione_anteprima():
    """
    Maschera di anteprima pre-conferma (stesso principio di "Evasione
    articoli composti" di Zucchetti): cosa si CARICA a magazzino (il
    prodotto — finito o semilavorato, secondo il componente dichiarato,
    SOLO i pezzi buoni) e cosa si SCARICA (i suoi componenti diretti,
    quantità standard di distinta PER BUONI+SCARTO — il materiale si
    consuma per ogni pezzo tagliato, anche quello poi scartato) —
    proposti come default, modificabili prima di confermare.
    """
    op_code = (request.args.get('op_code') or '').strip()
    componente = (request.args.get('componente') or '').strip() or None
    centro_id = request.args.get('centro_id')
    try:
        good = _integer(request.args.get('pezzi_buoni', 0), 'Pezzi buoni')
        scrap = _integer(request.args.get('pezzi_scarto', 0), 'Pezzi scarto')
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    o = OrdineProduzione.query.filter_by(codice=op_code).first()
    if not o:
        return jsonify(ok=False, error='Ordine di produzione non trovato'), 404
    if good <= 0 and scrap <= 0:
        return jsonify(ok=True, carica=None, componenti=[])

    componente_finale = not componente or componente == o.codice_articolo
    codice_caricato = o.codice_articolo if componente_finale else componente

    # Se questa NON è la prima fase del Ciclo di Lavoro di questo codice
    # (es. un pezzo già piegato che passa ora in foratura), il magazzino non
    # verrà toccato — vedi _e_prima_fase_del_ciclo — quindi l'anteprima deve
    # dirlo chiaramente invece di mostrare un carico/scarico che poi non
    # avverrà davvero: mostrarlo comunque confonde e allarma inutilmente.
    centro = CentroCostoWood.query.get(centro_id) if centro_id else None
    if centro and not _e_prima_fase_del_ciclo(codice_caricato, centro.nome):
        return jsonify(ok=True, carica=None, componenti=[], gia_caricato=True,
            messaggio=(f'"{codice_caricato}" è già stato caricato a magazzino alla prima fase del suo '
                       f'ciclo di lavoro — questa è una fase successiva sullo STESSO pezzo: nessun materiale '
                       f'verrà scaricato né ricaricato, si registrano solo i pezzi fatti e il tempo.'))

    # Scarico basato su BUONI+SCARTO: il materiale grezzo si consuma per
    # ogni pezzo tagliato, anche quello poi scartato — non solo per i buoni.
    consumi, contestuali, legacy_bloccati = _calcola_consumi_standard(o, componente_finale, componente, good + scrap)

    tutti_codici = {codice_caricato} | set(consumi.keys()) | set(contestuali.keys())
    descr_map = {}
    try:
        for a in ArticoloML.query.filter(ArticoloML.sku.in_(tutti_codici)).all():
            if a.descrizione:
                descr_map[a.sku] = a.descrizione
    except Exception:
        db.session.rollback()
    codici_senza = tutti_codici - set(descr_map.keys())
    if codici_senza:
        for dsc in DescrizioneCodiceWood.query.filter(DescrizioneCodiceWood.codice.in_(codici_senza)).all():
            if dsc.descrizione:
                descr_map[dsc.codice] = dsc.descrizione

    # Il CARICO a magazzino resta SOLO sui pezzi buoni — uno scarto non
    # diventa mai scorta utilizzabile. Se good=0 (solo scarto dichiarato),
    # niente da caricare. I 'contestuali' (isole one-piece-flow, es.
    # FRONTE+RETRO) si mostrano a parte: verranno caricati E scaricati in
    # automatico alla conferma, non sono uno scarico da stock preesistente.
    # 'avviso_contestuale_legacy': codici che sarebbero contestuali ma questo
    # OP è legacy (aperto prima del flag) e non ancora evaso/autorizzato —
    # in anteprima compaiono dentro 'componenti' (scarico normale, come oggi),
    # NON in 'componenti_contestuali', finché Angelo non autorizza l'OP.
    return jsonify(ok=True,
        carica=({'codice': codice_caricato, 'descrizione': descr_map.get(codice_caricato, ''), 'quantita': good}
                if good > 0 else None),
        componenti=[{'codice': cod, 'descrizione': descr_map.get(cod, ''), 'quantita': round(qta, 4)}
                    for cod, qta in consumi.items()],
        componenti_contestuali=[{'codice': cod, 'descrizione': descr_map.get(cod, ''), 'quantita': round(qta, 4)}
                                 for cod, qta in contestuali.items()],
        avviso_contestuale_legacy=(sorted(set(legacy_bloccati)) if legacy_bloccati else None),
        op_code=o.codice)


@pp_bp.route('/api/ordini_produzione/<codice>/autorizza_contestuale', methods=['POST'])
def api_autorizza_contestuale_op(codice):
    """
    Autorizzazione esplicita di Angelo (PIN capo) per far passare un OP
    legacy (aperto prima che un componente della sua distinta diventasse
    'contestuale', e non ancora completamente evaso) al nuovo comportamento
    automatico — carico+scarico automatico del figlio, niente più suo
    Ordine di Lavoro separato. Senza questa autorizzazione, l'OP resta sul
    comportamento storico per tutte le prossime dichiarazioni (vedi
    _contestuale_attivo_per_op).
    """
    d = request.get_json(force=True) if request.is_json else request.args
    if not _verifica_pin_capo(d):
        return jsonify(ok=False, error='PIN capo non valido'), 403
    o = OrdineProduzione.query.filter_by(codice=(codice or '').strip()).first()
    if not o:
        return jsonify(ok=False, error='Ordine di produzione non trovato'), 404
    o.contestuale_autorizzato_da_angelo = True
    o.data_autorizzazione_contestuale = datetime.utcnow()
    db.session.commit()
    _audit(o, 'CONTESTUALE_AUTORIZZATO_ANGELO', 'OP autorizzato al nuovo comportamento one-piece-flow', '')
    return jsonify(ok=True, ordine=_ordine(o))


def _verifica_pin_capo(d):
    pin = (d.get('pin') or '').strip()
    return pin and pin == current_app.config.get('CAPO_PIN', '')


# PIN Direzione per l'approvazione delle Dichiarazioni di Produzione — fisso,
# separato dal PIN capo (che serve solo per storico/correzioni). La
# dichiarazione resta comunque registrata subito in OP/giacenza appena il
# capo la dichiara: l'approvazione Direzione è un controllo successivo, non
# un blocco.
PIN_DIREZIONE = os.environ.get('PIN_DIREZIONE', '1234')

def _verifica_pin_direzione(d):
    pin = (d.get('pin') or '').strip()
    return pin == PIN_DIREZIONE


@pp_bp.get('/api/dichiarazione-produzione/verifica-pin')
def api_dichiarazione_verifica_pin():
    if not _verifica_pin_capo(request.args):
        return jsonify(ok=False, error='PIN capo non valido'), 403
    return jsonify(ok=True)


@pp_bp.get('/api/dichiarazione-produzione/pin-interno')
def api_dichiarazione_pin_interno():
    """Area Capo e Area Direzione, in questa pagina, sono di fatto riservate
    a chi già ha accesso alla pagina stessa (Angelo): niente più sblocco
    manuale col PIN, la sezione resta sempre aperta. Il PIN continua però a
    essere richiesto e verificato lato server su ogni chiamata — qui viene
    solo fornito al frontend per auto-popolare le richieste successive."""
    return jsonify(ok=True, capo=current_app.config.get('CAPO_PIN', ''), direzione=PIN_DIREZIONE)


@pp_bp.get('/api/dichiarazione-produzione/<int:cid>/storico')
def api_dichiarazione_storico(cid):
    """Visibile SOLO al capo — richiede il PIN come query param."""
    if not _verifica_pin_capo(request.args):
        return jsonify(ok=False, error='PIN capo non valido'), 403
    centro = CentroCostoWood.query.get_or_404(cid)
    oggi_str = datetime.utcnow().strftime('%Y-%m-%d')
    data_da_str = request.args.get('data_da') or request.args.get('data') or oggi_str
    data_a_str = request.args.get('data_a') or data_da_str
    try:
        giorno_da = datetime.strptime(data_da_str, '%Y-%m-%d').date()
        giorno_a = datetime.strptime(data_a_str, '%Y-%m-%d').date()
    except ValueError:
        return jsonify(ok=False, error='Data non valida'), 400
    # BUG REALE TROVATO E CORRETTO (segnalato: i movimenti caricati da
    # MasterWork non comparivano mai in questo storico): il filtro
    # confrontava la fase con il nome del centro per UGUAGLIANZA ESATTA
    # (dopo lower()) — ma MasterWork manda testo discorsivo e libero
    # ('Saldatura Completa e Ripulitura'), quasi mai identico al nome
    # breve del centro ('Saldatura'). Tutto il resto del programma usa
    # _fasi_corrispondono (confronto tollerante) per questo stesso
    # identico problema — qui, da solo, usava un confronto esatto,
    # escludendo sistematicamente proprio le dichiarazioni da MasterWork
    # (quelle manuali del capo, spesso scelte da un menu con il nome
    # esatto del centro, per coincidenza passavano comunque). Filtra ora
    # per data soltanto lato SQL, poi per fase con lo stesso confronto
    # tollerante usato ovunque, lato Python.
    eventi_nel_periodo = (EventoConsuntivoPP.query
              .filter(db.func.date(EventoConsuntivoPP.timestamp_evento) >= giorno_da,
                      db.func.date(EventoConsuntivoPP.timestamp_evento) <= giorno_a)
              .order_by(EventoConsuntivoPP.timestamp_evento.desc()).all())
    eventi = [e for e in eventi_nel_periodo if _fasi_corrispondono(centro.nome, e.fase)]
    # Codice articolo (il codice padre della commessa): senza questo, la
    # riga mostra solo l'OP e non si capisce a colpo d'occhio PER COSA sia
    # — stesso pattern già usato in api_dichiarazione_approvazioni, una
    # sola query per tutti gli OP coinvolti, non una per riga.
    op_codes = {e.op_code for e in eventi}
    articolo_per_op = {o.codice: o.codice_articolo for o in
                        OrdineProduzione.query.filter(OrdineProduzione.codice.in_(op_codes)).all()}
    return jsonify(ok=True, eventi=[{
        'id': e.id, 'event_id': e.event_id, 'op_code': e.op_code, 'componente': e.componente,
        'codice_articolo': articolo_per_op.get(e.op_code, '—'),
        'timestamp': e.timestamp_evento.strftime('%d/%m/%Y %H:%M'),
        'pezzi_buoni': e.pezzi_buoni, 'pezzi_scarto': e.pezzi_scarto, 'tempo_minuti': e.tempo_minuti,
        'operatore': e.operatore or '',
        'approvato_direzione': e.approvato_direzione,
        'approvato_il': e.approvato_il.strftime('%d/%m/%Y %H:%M') if e.approvato_il else None,
    } for e in eventi])


@pp_bp.post('/api/dichiarazione-produzione/ordini/<codice>/chiudi-forzato')
def api_chiudi_commessa_forzato(codice):
    """
    Chiusura DELIBERATA di una commessa sotto target (tolleranza commerciale)
    — riservata alla Direzione (stesso PIN). A differenza della chiusura
    tecnica automatica (che scatta da sola quando qta_buona raggiunge il
    pianificato), questa serve per i casi in cui si accetta di consegnare
    meno del previsto: se lo scostamento supera il 3%, genera comunque un
    avviso — la chiusura avviene lo stesso, l'avviso è solo un controllo
    successivo, mai un blocco.
    """
    d = request.get_json(force=True)
    if not _verifica_pin_direzione(d):
        return jsonify(ok=False, error='PIN Direzione non valido'), 403
    o = OrdineProduzione.query.filter_by(codice=codice).first()
    if not o:
        return jsonify(ok=False, error='Ordine di produzione non trovato'), 404
    if o.stato == 'Tecnicamente completato':
        return jsonify(ok=False, error='Commessa già chiusa'), 400

    o.stato, o.data_completamento = 'Tecnicamente completato', datetime.utcnow()
    _audit(o, 'CHIUSURA_FORZATA_DIREZIONE', f'chiusa sotto target: qta_buona={o.qta_buona}/{o.qta_pianificata}')

    avviso_creato = False
    if o.qta_pianificata:
        pct_sotto = (o.qta_pianificata - o.qta_buona) / o.qta_pianificata * 100
        if pct_sotto > 3:
            db.session.add(AvvisoScostamentoWood(
                op_code=o.codice, codice_articolo=o.codice_articolo, tipo='SOTTO_PRODUZIONE',
                qta_pianificata=o.qta_pianificata, qta_buona=o.qta_buona, percentuale=round(pct_sotto, 1)))
            avviso_creato = True
    db.session.commit()
    return jsonify(ok=True, avviso_creato=avviso_creato)


@pp_bp.get('/api/dichiarazione-produzione/avvisi-scostamento')
def api_avvisi_scostamento():
    """Avvisi di scostamento quantità non ancora letti — richiede il PIN Direzione."""
    if not _verifica_pin_direzione(request.args):
        return jsonify(ok=False, error='PIN Direzione non valido'), 403
    avvisi = (AvvisoScostamentoWood.query.filter_by(letto=False)
              .order_by(AvvisoScostamentoWood.creato_il.desc()).all())
    return jsonify(ok=True, avvisi=[{
        'id': a.id, 'op_code': a.op_code, 'codice_articolo': a.codice_articolo, 'tipo': a.tipo,
        'qta_pianificata': a.qta_pianificata, 'qta_buona': a.qta_buona, 'percentuale': a.percentuale,
        'creato_il': a.creato_il.strftime('%d/%m/%Y %H:%M'),
    } for a in avvisi])


@pp_bp.post('/api/dichiarazione-produzione/avvisi-scostamento/<int:aid>/letto')
def api_avviso_scostamento_letto(aid):
    d = request.get_json(force=True)
    if not _verifica_pin_direzione(d):
        return jsonify(ok=False, error='PIN Direzione non valido'), 403
    a = AvvisoScostamentoWood.query.get_or_404(aid)
    a.letto = True
    db.session.commit()
    return jsonify(ok=True)


@pp_bp.get('/api/dichiarazione-produzione/verifica-pin-direzione')
def api_dichiarazione_verifica_pin_direzione():
    if not _verifica_pin_direzione(request.args):
        return jsonify(ok=False, error='PIN Direzione non valido'), 403
    return jsonify(ok=True)


@pp_bp.get('/api/dichiarazione-produzione/approvazioni')
def api_dichiarazione_approvazioni():
    """Dichiarazioni MasterWork ancora IN STAND-BY, non ancora approvate —
    richiede il PIN Direzione. Da quando esiste lo stand-by (vedi
    _registra_evento_consuntivo), NON sono ancora valide in OP e
    giacenza: quelle si muovono solo al momento dell'approvazione qui
    sotto — questa coda decide, non si limita più a controllare a
    cose fatte."""
    if not _verifica_pin_direzione(request.args):
        return jsonify(ok=False, error='PIN Direzione non valido'), 403
    # Le dichiarazioni gia' 'visionate e registrate' (Angelo le ha caricate lui a mano) NON restano in questa
    # coda: erano lo stesso elenco mostrato due volte, e un 'Approva' qui le avrebbe caricate una seconda volta
    # su OP e magazzino (Angelo, 08/10/2026: 'come se fosse una replica di quelle sotto').
    eventi = (EventoConsuntivoPP.query.filter_by(approvato_direzione=False, visionato=False)
              .order_by(EventoConsuntivoPP.timestamp_evento.desc()).limit(200).all())
    # Codice articolo: preso dall'OP collegato, così la Direzione vede COSA
    # sta approvando (prima si vedeva solo l'OP, non il prodotto). Una sola
    # query per tutti gli OP coinvolti, non una per riga.
    op_codes = {e.op_code for e in eventi}
    articolo_per_op = {o.codice: o.codice_articolo for o in
                        OrdineProduzione.query.filter(OrdineProduzione.codice.in_(op_codes)).all()}
    return jsonify(ok=True, eventi=[{
        'id': e.id, 'event_id': e.event_id, 'op_code': e.op_code, 'fase': e.fase, 'componente': e.componente,
        'codice_articolo': articolo_per_op.get(e.op_code, '—'),
        'timestamp': e.timestamp_evento.strftime('%d/%m/%Y %H:%M'),
        'pezzi_buoni': e.pezzi_buoni, 'pezzi_scarto': e.pezzi_scarto, 'tempo_minuti': e.tempo_minuti,
        'operatore': e.operatore,
    } for e in eventi])


@pp_bp.post('/api/dichiarazione-produzione/eventi/<int:eid>/approva')
def api_dichiarazione_approva(eid):
    """
    Approvazione = il momento in cui la dichiarazione MasterWork, ferma in
    stand-by da quando è arrivata, MUOVE davvero OP e magazzino per la
    prima volta (vedi _applica_effetti_evento_consuntivo) — non più un
    controllo a cose già fatte.
    """
    d = request.get_json(force=True)
    if not _verifica_pin_direzione(d):
        return jsonify(ok=False, error='PIN Direzione non valido'), 403
    e = EventoConsuntivoPP.query.get_or_404(eid)
    if e.approvato_direzione:
        return jsonify(ok=True)  # già approvata (doppio click): nessun secondo movimento
    o = OrdineProduzione.query.filter_by(codice=e.op_code).with_for_update().first()
    if not o:
        return jsonify(ok=False, error='Ordine di produzione collegato non trovato'), 404

    componente_finale = e.componente is None
    codice_lavorato = o.codice_articolo if componente_finale else e.componente
    avanza_op = componente_finale and _e_ultima_fase_del_ciclo(codice_lavorato, e.fase)
    avviso_magazzino = _applica_effetti_evento_consuntivo(
        o, e.fase, e.timestamp_evento, e.pezzi_buoni, e.pezzi_scarto, e.tempo_minuti, e.event_id,
        componente_finale, codice_lavorato, avanza_op)

    e.approvato_direzione = True
    e.approvato_il = datetime.utcnow()
    db.session.add(AuditPP(op_code=e.op_code, event_id=e.event_id, azione='APPROVAZIONE_DIREZIONE',
                            dettaglio=f'dichiarazione {e.event_id} approvata dalla Direzione — movimentazione applicata ora'
                            + (f' — ⚠️ {avviso_magazzino}' if avviso_magazzino else '')))
    # Storico Produzione Kanban: ora lo aggiorna _applica_effetti_evento_consuntivo
    # (chiamata qui sopra) — un solo punto, sia per le dichiarazioni manuali
    # sia per quelle MasterWork approvate qui.
    db.session.commit()
    return jsonify(ok=True, avviso_magazzino=avviso_magazzino)


@pp_bp.get('/api/dichiarazione-produzione/masterwork-pendenti')
def api_masterwork_pendenti():
    """
    "Produzioni dichiarate in officina" — richiesta di Mauri (30/09/2026):
    elenco delle dichiarazioni arrivate da MasterWork (/api/pp/events) non
    ancora VISIONATE (vedi EventoConsuntivoPP.visionato). Qui si legge e
    basta, nessun PIN: Angelo guarda cosa è arrivato, lo confronta con
    quello che ha davanti in officina, e carica LUI la produzione reale con
    la Dichiarazione di Produzione — poi spunta questa riga come vista
    (api_masterwork_visiona). Alimenta sia il pannello in cima alla pagina
    sia la tile lampeggiante della dashboard principale (vedi
    api_masterwork_pendenti_conteggio).

    BUG CORRETTO (01/10/2026, segnalato da Mauri): filtrava solo per
    visionato=False, che parte sempre False per QUALSIASI evento — anche
    quelli creati dalla Dichiarazione di Produzione stessa (dashboard o
    totem Alessandro), che passano dalla stessa _registra_evento_consuntivo.
    Risultato: nel pannello finivano anche dichiarazioni già fatte a mano
    da Alessandro, già affidabili e già applicate — non da "rivedere".
    Il filtro giusto è approvato_direzione=False: SOLO MasterWork
    (/api/pp/events) lo lascia False di default (stand-by, da approvare) —
    la Dichiarazione di Produzione manuale (dashboard/totem Alessandro) lo
    passa sempre True, entra già approvata (vedi _registra_evento_consuntivo
    e api_dichiarazione_crea). Così il pannello mostra solo ciò che
    arriva davvero da MasterWork.
    """
    eventi = (EventoConsuntivoPP.query.filter_by(visionato=False, approvato_direzione=False)
              .order_by(EventoConsuntivoPP.timestamp_evento.desc()).limit(300).all())
    op_codes = {e.op_code for e in eventi}
    op_per_codice = {o.codice: o for o in OrdineProduzione.query.filter(OrdineProduzione.codice.in_(op_codes)).all()} if op_codes else {}
    return jsonify(ok=True, eventi=[{
        'id': e.id, 'event_id': e.event_id, 'op_code': e.op_code,
        'codice_articolo': (op_per_codice.get(e.op_code).codice_articolo if op_per_codice.get(e.op_code) else '—'),
        'descrizione': (op_per_codice.get(e.op_code).descrizione if op_per_codice.get(e.op_code) else ''),
        'fase': e.fase, 'componente': e.componente,
        'timestamp': e.timestamp_evento.strftime('%d/%m/%Y %H:%M') if e.timestamp_evento else '',
        'pezzi_buoni': e.pezzi_buoni, 'pezzi_scarto': e.pezzi_scarto, 'tempo_minuti': e.tempo_minuti,
        'operatore': e.operatore or '',
    } for e in eventi])


@pp_bp.get('/api/dichiarazione-produzione/masterwork-pendenti/conteggio')
def api_masterwork_pendenti_conteggio():
    """Solo il numero — per la tile lampeggiante della dashboard principale,
    senza dover scaricare l'elenco completo a ogni apertura del programma.
    Stesso filtro di api_masterwork_pendenti (vedi lì per il bug corretto
    01/10/2026): solo eventi MasterWork, non quelli già dichiarati a mano."""
    n = EventoConsuntivoPP.query.filter_by(visionato=False, approvato_direzione=False).count()
    return jsonify(ok=True, n=n)


@pp_bp.post('/api/dichiarazione-produzione/eventi/<int:eid>/visiona')
def api_masterwork_visiona(eid):
    """
    "La dichiaro visionata e registrata" — SOLO bookkeeping: segna che
    Angelo ha visto questa dichiarazione MasterWork e ha GIA' caricato lui
    stesso la produzione reale altrove (Dichiarazione di Produzione). NON
    chiama _applica_effetti_evento_consuntivo, non tocca OP né magazzino —
    quella era la vecchia Approvazione Direzione (carico automatico), che
    Mauri ha chiesto di eliminare dall'uso corrente. Toggle: con
    {'visionato': false} si può anche togliere la spunta per errore.
    """
    e = EventoConsuntivoPP.query.get_or_404(eid)
    d = request.get_json(silent=True) or {}
    visiona = d.get('visionato', True)
    e.visionato = bool(visiona)
    e.visionato_da = (d.get('visionato_da') or '').strip() or None if visiona else None
    e.visionato_il = datetime.utcnow() if visiona else None
    db.session.add(AuditPP(op_code=e.op_code, event_id=e.event_id,
                            azione='MASTERWORK_VISIONATA' if visiona else 'MASTERWORK_VISIONATA_ANNULLATA',
                            dettaglio=f'dichiarazione {e.event_id}' + (f' segnata vista/registrata da {e.visionato_da}' if e.visionato_da else ' segnata vista/registrata') if visiona else f'dichiarazione {e.event_id} rimessa tra le non visionate'))
    db.session.commit()
    return jsonify(ok=True)


def _storna_evento_consuntivo(e, o):
    """
    Nucleo dello storno di UNA dichiarazione — condiviso dallo storno
    singolo (api_dichiarazione_annulla), dallo storno di massa per periodo
    (api_dichiarazione_annulla_periodo) e dalla correzione da MasterWork
    (api_evento_correggi, che storna l'originale prima di registrare la
    versione corretta). Non fa commit: il chiamante decide quando.
    Solleva eccezione se il ripristino giacenza fallisce — il chiamante
    deve rollback, mai lasciare uno storno a metà.

    BUG REALE TROVATO E CORRETTO (segnalato con un caso preciso: 15 pezzi
    dichiarati da MasterWork ancora in stand-by, poi corretti a 30 —
    qta_buona è scesa comunque di 15, pur non avendo MAI ricevuto quei 15
    pezzi): questa funzione invertiva SEMPRE gli effetti (qta_buona,
    magazzino, varianza), anche per un evento MAI approvato — che quindi
    non aveva MAI applicato nulla di quegli effetti in primo luogo (vedi
    lo stand-by in _registra_evento_consuntivo). api_dichiarazione_annulla
    aveva già il controllo giusto PRIMA di chiamare questa funzione, ma
    api_evento_correggi (la correzione da MasterWork) la chiamava diretta,
    senza quel controllo — nessuno se n'era accorto perché normalmente le
    correzioni riguardano eventi già approvati. Ora il controllo vive QUI,
    nel nucleo condiviso: protegge ogni chiamante, presente e futuro,
    invece di doverlo ricordare in ognuno separatamente.
    """
    if not e.approvato_direzione:
        # Mai approvato: non ha mai mosso nulla (qta_buona, magazzino,
        # varianza) — stornarlo significa solo cancellare la riga, un
        # NO-OP su tutto il resto, esattamente come annullare una
        # dichiarazione ancora in stand-by dalla coda di approvazione.
        db.session.delete(e)
        return

    componente_finale = not e.componente or e.componente == o.codice_articolo
    codice_lavorato = o.codice_articolo if componente_finale else e.componente
    # Stesso bug corretto in _registra_evento_consuntivo: solo l'identità di
    # codice non basta per sapere se questa dichiarazione aveva fatto
    # avanzare l'OP — doveva ANCHE essere l'ultima fase del ciclo. Stornare
    # con la sola identità di codice toglierebbe qta_buona anche da una
    # dichiarazione intermedia che (dopo la correzione) non l'aveva mai
    # aggiunta, portando l'OP sotto zero o a numeri sbagliati.
    avanza_op = componente_finale and _e_ultima_fase_del_ciclo(codice_lavorato, e.fase)

    o.tempo_consuntivo_minuti = max((o.tempo_consuntivo_minuti or 0) - e.tempo_minuti, 0)
    if avanza_op:
        o.qta_buona = max((o.qta_buona or 0) - e.pezzi_buoni, 0)
        o.qta_scarto = max((o.qta_scarto or 0) - e.pezzi_scarto, 0)
        _storico_kanban_da_grezzi_iw(o.codice_articolo, -(e.pezzi_buoni or 0), e.timestamp_evento)
        if o.stato == 'Tecnicamente completato':
            o.stato = 'In esecuzione'
    _audit(o, 'ANNULLO_CONSUNTIVO', f'storno evento {e.event_id}: componente={codice_lavorato}; '
           f'buoni={e.pezzi_buoni}; scarto={e.pezzi_scarto}; minuti={e.tempo_minuti}')

    prima_fase_originale = _e_prima_fase_del_ciclo(codice_lavorato, e.fase)
    # Stessa esclusione della dichiarazione originale: se questo evento era
    # il completamento del CODICE PADRE (avanza_op), il carico a
    # GiacenzaWood del prodotto finito non era mai avvenuto (vedi
    # carica_prodotto_finito in _registra_evento_consuntivo) — lo storno non
    # deve inventarsi uno scarico di qualcosa che non è mai stato caricato.
    carica_prodotto_finito = not (codice_lavorato == o.codice_articolo and avanza_op)
    qta_tagliata_originale = e.pezzi_buoni + e.pezzi_scarto
    if qta_tagliata_originale > 0 and prima_fase_originale:
        # Stessa identica logica di esplosione usata per dichiarare —
        # fondamentale che coincidano: se dichiaro consumando SOLO il
        # semilavorato (perché ha un ciclo proprio) ma stornassi
        # esplodendo fino alle materie prime, ripristinerei i codici
        # sbagliati, lasciando il magazzino disallineato. E se la
        # dichiarazione originale era una fase SUCCESSIVA alla prima
        # (non aveva toccato il magazzino — vedi _e_prima_fase_del_ciclo
        # nella dichiarazione), lo storno non deve inventarsi un
        # ripristino di qualcosa che non era mai stato scaricato.
        # Buoni+scarto: il materiale scaricato in dichiarazione copriva
        # ANCHE i pezzi di scarto (consumano ferro come quelli buoni),
        # quindi lo storno deve ripristinare la stessa quantità totale.
        # 'contestuali' (isole one-piece-flow) non richiedono nessun
        # ripristino: alla dichiarazione originale erano stati caricati E
        # scaricati nello stesso istante (net zero sulla giacenza) — non
        # c'è nessuno stock fantasma da restituire, lo storno riguarda
        # solo i 'consumi' normali (presunto stock preesistente).
        consumi, _contestuali_storno, _legacy_storno = _calcola_consumi_standard(o, componente_finale, e.componente, qta_tagliata_originale)
        for cod, qta_consumata in consumi.items():
            if qta_consumata:
                _registra_movimento_giacenza(cod, qta_consumata, 'rettifica_import',
                                              riferimento=o.codice, note=f'STORNO consuntivo {e.event_id}')
                _ripristina_wip_multi_fase(cod, qta_consumata)
        if carica_prodotto_finito and e.pezzi_buoni > 0:
            _registra_movimento_giacenza(codice_lavorato, -e.pezzi_buoni, 'rettifica_import',
                                          riferimento=o.codice, note=f'STORNO consuntivo {e.event_id}')

    # WIP Station: lo storno deve riportare indietro anche l'avanzamento di fase
    # automatico fatto dalla dichiarazione (vedi _storna_wip_fase_automatico).
    _storna_wip_fase_automatico(codice_lavorato, e.fase, e.pezzi_buoni or 0, e.pezzi_scarto or 0,
                                escludi_event_id=e.event_id)
    op_code_evento, fase_evento = e.op_code, e.fase
    db.session.delete(e)

    # Storno anche l'Ordine di Lavoro (NumeroListaLavoroWood) — il
    # documento numerato che Angelo manda agli operai, generato PRIMA che
    # eseguano il lavoro. Se dopo aver tolto questa dichiarazione non
    # rimane più NESSUNA dichiarazione per questo OP su questo centro, la
    # lista di lavoro non riflette più niente di realmente eseguito: va
    # tolta anche lei, non solo la dichiarazione. Se invece restano altre
    # dichiarazioni sullo stesso OP+centro (es. storno parziale), il
    # documento resta valido per quelle e non va toccato.
    centro_evento = CentroCostoWood.query.filter(
        db.func.lower(CentroCostoWood.nome) == (fase_evento or '').strip().lower()).first()
    if centro_evento:
        restano_dichiarazioni = (EventoConsuntivoPP.query
                                  .filter_by(op_code=op_code_evento, fase=fase_evento).first())
        if not restano_dichiarazioni:
            numero_lista = (NumeroListaLavoroWood.query
                             .filter_by(op_code=op_code_evento, centro_costo_id=centro_evento.id).first())
            if numero_lista:
                _audit(o, 'STORNO_ORDINE_LAVORO',
                       f'tolto Ordine di Lavoro {numero_lista.prefisso}/{numero_lista.numero:03d} '
                       f'su {centro_evento.nome} (nessuna dichiarazione rimasta)')
                db.session.delete(numero_lista)

    # Toglie anche le righe di Varianza di Produzione generate da questo
    # evento (vedi VarianzaProduzioneWood.event_id) — altrimenti restavano
    # come residuo storico che non corrisponde più a nessuna produzione
    # reale, gonfiando l'Analisi Costo di quell'OP con una varianza fantasma.
    # Righe create PRIMA che questo campo esistesse hanno event_id=NULL e
    # non vengono toccate (dato storico non recuperabile).
    varianze_da_togliere = VarianzaProduzioneWood.query.filter_by(event_id=e.event_id).all()
    if varianze_da_togliere:
        _audit(o, 'STORNO_VARIANZA_PRODUZIONE',
               f'tolte {len(varianze_da_togliere)} riga/he di varianza legate all\'evento {e.event_id}')
        for v in varianze_da_togliere:
            db.session.delete(v)


@pp_bp.post('/api/dichiarazione-produzione/eventi/<int:eid>/annulla')
def api_dichiarazione_annulla(eid):
    """
    Elimina una dichiarazione sbagliata — col PIN del capo OPPURE della
    Direzione (chi trova l'errore prima interviene: la Direzione lo vede
    tipicamente qui, nella coda di approvazione, prima ancora che il capo
    se ne accorga nello storico).

    Due casi DIVERSI, a seconda che l'evento avesse già mosso qualcosa:
    - Ancora in STAND-BY (approvato_direzione=False, mai approvato — vedi
      _registra_evento_consuntivo): non ha mai toccato OP né magazzino,
      quindi non c'è nessuno storno da fare — si cancella la riga e basta,
      esattamente come non fosse mai arrivata. Esattamente il caso che ha
      fatto nascere questo stand-by: un carico sbagliato da MasterWork
      eliminato PRIMA che movimentasse ordini e magazzino.
    - Già APPROVATA (o dichiarata dal titolare, sempre approvata
      all'origine): aveva davvero mosso quantità OP e giacenza — serve lo
      storno completo (_storna_evento_consuntivo), che inverte esattamente
      quantità OP, giacenza (ri-carica i materiali scaricati, ri-scarica
      il prodotto caricato), tempo ed eventuale Varianza di Produzione
      collegata, poi elimina l'evento.
    La correzione via MasterWork (es. il saldatore aveva segnato 100
    invece di 80) resta comunque un intervento SEPARATO che Angelo fa di
    là, per conto suo — qui si toglie solo l'errore da IronProduction.
    ⚠️ LIMITE RESIDUO: le righe di Varianza di Produzione create PRIMA che
    esistesse VarianzaProduzioneWood.event_id (dato storico) non hanno un
    collegamento diretto all'evento e non vengono rimosse dallo storno —
    quelle vecchie restano come residuo, non alterano la giacenza ma
    potrebbero mostrare una varianza in più nell'Analisi Costo di quell'OP.
    """
    d = request.get_json(force=True)
    if not (_verifica_pin_capo(d) or _verifica_pin_direzione(d)):
        return jsonify(ok=False, error='PIN capo o Direzione non valido'), 403
    e = EventoConsuntivoPP.query.get_or_404(eid)

    if not e.approvato_direzione:
        # Mai approvata: non ha mai mosso nulla, niente da stornare.
        db.session.add(AuditPP(op_code=e.op_code, event_id=e.event_id, azione='ELIMINATO_STAND_BY',
                                dettaglio=f'dichiarazione {e.event_id} eliminata prima dell\'approvazione — '
                                          f'nessun movimento da annullare, non aveva ancora mosso OP né magazzino'))
        db.session.delete(e)
        db.session.commit()
        return jsonify(ok=True)

    o = OrdineProduzione.query.filter_by(codice=e.op_code).first()
    if not o:
        return jsonify(ok=False, error='Ordine di produzione collegato non trovato'), 404
    try:
        # NESSUN except-pass qui: se il ripristino del magazzino fallisce
        # per qualunque motivo, TUTTA l'operazione deve fallire — mai
        # cancellare l'evento lasciando intendere "storno riuscito" mentre
        # in realtà la giacenza non è stata corretta. Nessun commit fatto
        # finora in questa richiesta, quindi un errore qui non lascia stato
        # parziale: il rollback che segue riporta tutto come prima.
        _storna_evento_consuntivo(e, o)
    except Exception as exc:
        db.session.rollback()
        log(f"⚠️ STORNO FALLITO per evento {e.event_id} (OP {o.codice}): {exc}")
        return jsonify(ok=False, error=f'Storno non riuscito, nessuna modifica applicata: {exc}'), 500

    db.session.commit()
    return jsonify(ok=True)


@pp_bp.post('/api/dichiarazione-produzione/eventi/azzera-periodo')
def api_dichiarazione_annulla_periodo():
    """
    Storno di MASSA: tutte le dichiarazioni (EventoConsuntivoPP) nel periodo
    indicato (data_da/data_a, default oggi), opzionalmente filtrate per
    codice — SOLO PIN capo. Ogni evento viene stornato con la STESSA logica
    esatta dello storno singolo (_storna_evento_consuntivo): quantità OP,
    tempo e giacenza tutti correttamente ripristinati, non solo i movimenti
    di magazzino "a parte" scollegati dalle dichiarazioni che li hanno
    generati (quello lo fa invece /movimenti/azzera-periodo, pensato per un
    caso diverso: pulire dati di test senza nessuna dichiarazione dietro).
    Un errore su UN evento non blocca gli altri già stornati con successo
    — ogni storno ha il proprio commit indipendente; il riepilogo finale
    dice quanti sono andati a buon fine e quali sono falliti.
    """
    d = request.get_json(force=True)
    if not _verifica_pin_capo(d):
        return jsonify(ok=False, error='PIN capo non valido'), 403
    oggi_str = datetime.utcnow().strftime('%Y-%m-%d')
    data_da_str = (d.get('data_da') or oggi_str)
    data_a_str = (d.get('data_a') or data_da_str)
    codice_filtro = (d.get('codice') or '').strip().upper()
    try:
        giorno_da = datetime.strptime(data_da_str, '%Y-%m-%d').date()
        giorno_a = datetime.strptime(data_a_str, '%Y-%m-%d').date()
    except ValueError:
        return jsonify(ok=False, error='Data non valida'), 400

    query = EventoConsuntivoPP.query.filter(
        db.func.date(EventoConsuntivoPP.timestamp_evento) >= giorno_da,
        db.func.date(EventoConsuntivoPP.timestamp_evento) <= giorno_a)
    if codice_filtro:
        query = query.join(OrdineProduzione, EventoConsuntivoPP.op_code == OrdineProduzione.codice).filter(
            db.func.upper(OrdineProduzione.codice_articolo) == codice_filtro)
    eventi = query.all()

    stornati, falliti = 0, []
    for e in eventi:
        o = OrdineProduzione.query.filter_by(codice=e.op_code).first()
        if not o:
            falliti.append({'event_id': e.event_id, 'errore': 'Ordine di produzione collegato non trovato'})
            continue
        try:
            _storna_evento_consuntivo(e, o)
            db.session.commit()
            stornati += 1
        except Exception as exc:
            db.session.rollback()
            log(f"⚠️ STORNO DI MASSA FALLITO per evento {e.event_id} (OP {o.codice}): {exc}")
            falliti.append({'event_id': e.event_id, 'op_code': e.op_code, 'errore': str(exc)})
    return jsonify(ok=True, stornati=stornati, falliti=falliti)


@pp_bp.get('/api/dichiarazione-produzione/<int:cid>/movimenti')
def api_dichiarazione_movimenti(cid):
    """
    Movimenti di carico/scarico giacenza (MovimentoGiacenzaWood, tipi
    carico_produzione/scarico_produzione) generati dalle dichiarazioni di
    QUESTO centro in QUESTO giorno — stesso PIN capo dello storico, sono la
    stessa area di correzione.
    """
    if not _verifica_pin_capo(request.args):
        return jsonify(ok=False, error='PIN capo non valido'), 403
    centro = CentroCostoWood.query.get_or_404(cid)
    oggi_str = datetime.utcnow().strftime('%Y-%m-%d')
    data_da_str = request.args.get('data_da') or request.args.get('data') or oggi_str
    data_a_str = request.args.get('data_a') or data_da_str
    try:
        giorno_da = datetime.strptime(data_da_str, '%Y-%m-%d').date()
        giorno_a = datetime.strptime(data_a_str, '%Y-%m-%d').date()
    except ValueError:
        return jsonify(ok=False, error='Data non valida'), 400
    # AuditPP (mai cancellato, nemmeno dallo storno) invece di
    # EventoConsuntivoPP (che lo storno CANCELLA): usare quest'ultimo per
    # decidere quali OP mostrare faceva sparire e poi RIAPPARIRE i movimenti
    # già stornati, appena l'OP tornava ad avere un evento attivo per un
    # altro motivo (es. una nuova dichiarazione) — il movimento vecchio non
    # era mai stato cancellato, solo temporaneamente nascosto dal filtro.
    #
    # BUG REALE TROVATO E CORRETTO (segnalato: i movimenti caricati da
    # MasterWork non comparivano mai qui): cercava il testo ESATTO
    # 'fase=NomeCentro;' dentro il dettaglio dell'audit — ma MasterWork
    # scrive lì la fase così com'è arrivata, discorsiva e libera (es.
    # 'fase=Saldatura Completa e Ripulitura;'), quasi mai identica al nome
    # breve del centro seguito subito dal punto e virgola. Ora estrae la
    # fase VERA scritta nel dettaglio (tra 'fase=' e il ';' successivo) e
    # la confronta con _fasi_corrispondono — lo stesso identico confronto
    # tollerante usato ovunque nel programma per questo stesso problema.
    righe_audit_periodo = (AuditPP.query
                   .filter(AuditPP.azione.in_(('EVENTO_CONSUNTIVO', 'ANNULLO_CONSUNTIVO')),
                           db.func.date(AuditPP.creato_il) >= giorno_da,
                           db.func.date(AuditPP.creato_il) <= giorno_a).all())
    op_codici = set()
    for a in righe_audit_periodo:
        m = re.search(r'fase=([^;]*);', a.dettaglio or '')
        if a.op_code and m and _fasi_corrispondono(centro.nome, m.group(1)):
            op_codici.add(a.op_code)
    if not op_codici:
        return jsonify(ok=True, movimenti=[])
    movimenti = (MovimentoGiacenzaWood.query
                 .filter(MovimentoGiacenzaWood.tipo.in_(('carico_produzione', 'scarico_produzione', 'rettifica_import')),
                         MovimentoGiacenzaWood.riferimento.in_(op_codici),
                         db.func.date(MovimentoGiacenzaWood.creato_il) >= giorno_da,
                         db.func.date(MovimentoGiacenzaWood.creato_il) <= giorno_a)
                 .order_by(MovimentoGiacenzaWood.creato_il.desc()).all())
    return jsonify(ok=True, movimenti=[{
        'id': m.id, 'codice': m.codice, 'tipo': m.tipo, 'quantita': m.quantita,
        'costo_unitario': m.costo_unitario, 'valore': m.valore, 'riferimento': m.riferimento,
        'note': m.note, 'timestamp': m.creato_il.strftime('%d/%m/%Y %H:%M'),
    } for m in movimenti])


@pp_bp.post('/api/dichiarazione-produzione/movimenti/<int:mid>/modifica')
def api_dichiarazione_movimento_modifica(mid):
    """
    Corregge la quantità di un movimento già registrato — SOLO PIN capo.
    La giacenza (saldo corrente) è un contatore progressivo, non ricalcolato
    dai movimenti: qui si applica solo la DIFFERENZA fra vecchia e nuova
    quantità, così il saldo resta coerente con lo storico.
    """
    d = request.get_json(force=True)
    if not _verifica_pin_capo(d):
        return jsonify(ok=False, error='PIN capo non valido'), 403
    m = MovimentoGiacenzaWood.query.get_or_404(mid)
    try:
        nuova_quantita = float(d.get('quantita'))
    except (TypeError, ValueError):
        return jsonify(ok=False, error='Quantità non valida'), 400
    vecchia_quantita = m.quantita
    diff = nuova_quantita - vecchia_quantita
    g = GiacenzaWood.query.get(m.codice)
    if g:
        g.quantita = (g.quantita or 0) + diff
        g.aggiornato_il = datetime.utcnow()
    m.quantita = nuova_quantita
    if m.costo_unitario is not None:
        m.valore = round(m.costo_unitario * abs(nuova_quantita), 4)
    if 'note' in d:
        m.note = (d.get('note') or '').strip()
    db.session.add(AuditPP(op_code=m.riferimento or '', azione='MODIFICA_MOVIMENTO_GIACENZA',
                            dettaglio=f'movimento {m.id} ({m.codice}, {m.tipo}): '
                                      f'{vecchia_quantita} → {nuova_quantita}'))
    db.session.commit()
    return jsonify(ok=True)


@pp_bp.post('/api/dichiarazione-produzione/movimenti/<int:mid>/elimina')
def api_dichiarazione_movimento_elimina(mid):
    """Elimina un movimento di carico/scarico errato — SOLO PIN capo — e ne
    riporta indietro l'effetto sulla giacenza corrente."""
    d = request.get_json(force=True)
    if not _verifica_pin_capo(d):
        return jsonify(ok=False, error='PIN capo non valido'), 403
    m = MovimentoGiacenzaWood.query.get_or_404(mid)
    # Protezione (caso OP-2026-000063, 07/10/2026): cancellare a mano i
    # movimenti generati da una dichiarazione o dal suo storno scollega
    # magazzino ed eventi (evento annullato, giacenza no -> negativi e
    # doppi carichi). Questi movimenti si tolgono SOLO annullando la
    # dichiarazione (che li ripristina in modo coerente).
    nota = (m.note or '')
    if nota.startswith('STORNO consuntivo') or (
            nota.startswith('Consuntivo') and m.riferimento
            and EventoConsuntivoPP.query.filter_by(op_code=m.riferimento).first()):
        return jsonify(ok=False, error='Questo movimento nasce da una dichiarazione di produzione: '
                       'non si elimina da qui. Usa "Annulla dichiarazione" sull\'evento sbagliato, '
                       'che corregge in automatico anche il magazzino.'), 409
    g = GiacenzaWood.query.get(m.codice)
    if g:
        g.quantita = (g.quantita or 0) - m.quantita
        g.aggiornato_il = datetime.utcnow()
    db.session.add(AuditPP(op_code=m.riferimento or '', azione='ELIMINA_MOVIMENTO_GIACENZA',
                            dettaglio=f'eliminato movimento {m.id} ({m.codice}, {m.tipo}, {m.quantita})'))
    db.session.delete(m)
    db.session.commit()
    return jsonify(ok=True)


@pp_bp.post('/api/dichiarazione-produzione/movimenti/azzera-periodo')
def api_dichiarazione_movimenti_azzera_periodo():
    """
    Azzeramento massivo dei movimenti di carico/scarico giacenza (Movimento-
    GiacenzaWood, tipi carico_produzione/scarico_produzione/rettifica_import)
    nel periodo indicato (data_da/data_a, default oggi) — SOLO PIN capo.
    Stessa identica logica dell'eliminazione singola, ripetuta riga per riga:
    ogni movimento viene riportato indietro sulla giacenza (g.quantita -=
    m.quantita) prima di essere cancellato, poi tolto. Non tocca
    EventoConsuntivoPP, OrdineProduzione, AuditPP pregresso né altro — solo
    le righe di movimento di magazzino nel range scelto.
    """
    d = request.get_json(force=True)
    if not _verifica_pin_capo(d):
        return jsonify(ok=False, error='PIN capo non valido'), 403
    oggi_str = datetime.utcnow().strftime('%Y-%m-%d')
    data_da_str = (d.get('data_da') or oggi_str)
    data_a_str = (d.get('data_a') or data_da_str)
    try:
        giorno_da = datetime.strptime(data_da_str, '%Y-%m-%d').date()
        giorno_a = datetime.strptime(data_a_str, '%Y-%m-%d').date()
    except ValueError:
        return jsonify(ok=False, error='Data non valida'), 400
    movimenti = (MovimentoGiacenzaWood.query
                 .filter(MovimentoGiacenzaWood.tipo.in_(('carico_produzione', 'scarico_produzione', 'rettifica_import')),
                         db.func.date(MovimentoGiacenzaWood.creato_il) >= giorno_da,
                         db.func.date(MovimentoGiacenzaWood.creato_il) <= giorno_a)
                 .all())
    n = len(movimenti)
    for m in movimenti:
        g = GiacenzaWood.query.get(m.codice)
        if g:
            g.quantita = (g.quantita or 0) - m.quantita
            g.aggiornato_il = datetime.utcnow()
        db.session.delete(m)
    db.session.add(AuditPP(op_code='', azione='AZZERA_MOVIMENTI_PERIODO',
                            dettaglio=f'azzerati {n} movimenti di carico/scarico dal {giorno_da.isoformat()} al {giorno_a.isoformat()}'))
    db.session.commit()
    return jsonify(ok=True, eliminati=n)


@pp_bp.get('/api/dichiarazione-produzione/diagnostica-bug-fasi')
def api_diagnostica_bug_fasi():
    """
    Trova gli Ordini di Produzione colpiti dal bug corretto in
    _registra_evento_consuntivo (vedi _e_ultima_fase_del_ciclo): un
    EventoConsuntivoPP con componente NULL (storicamente sempre trattato
    come "prodotto finito", solo per identità di codice) dichiarato su una
    fase che NON è davvero l'ultima del Ciclo di Lavoro di quel codice —
    prima della correzione, avrebbe fatto avanzare qta_buona/stato
    dell'intero OP anche se non era la fase che lo completava per davvero.
    Sola lettura: non modifica nulla, elenca solo cosa sembra colpito.
    """
    eventi_sospetti = (db.session.query(EventoConsuntivoPP, OrdineProduzione)
                       .join(OrdineProduzione, EventoConsuntivoPP.op_code == OrdineProduzione.codice)
                       .filter(EventoConsuntivoPP.componente.is_(None))
                       .all())
    per_op = {}
    for e, o in eventi_sospetti:
        if _e_ultima_fase_del_ciclo(o.codice_articolo, e.fase):
            continue  # questa era davvero l'ultima fase: dichiarazione legittima
        voce = per_op.setdefault(o.codice, {
            'op_code': o.codice, 'codice_articolo': o.codice_articolo, 'descrizione': o.descrizione,
            'commessa': o.commessa, 'stato': o.stato, 'qta_pianificata': o.qta_pianificata,
            'qta_buona': o.qta_buona, 'qta_scarto': o.qta_scarto,
            'eventi_sospetti': [], 'pezzi_buoni_sospetti': 0, 'pezzi_scarto_sospetti': 0,
        })
        voce['eventi_sospetti'].append({
            'fase': e.fase, 'timestamp': e.timestamp_evento.strftime('%d/%m/%Y %H:%M'),
            'pezzi_buoni': e.pezzi_buoni, 'pezzi_scarto': e.pezzi_scarto,
        })
        voce['pezzi_buoni_sospetti'] += e.pezzi_buoni or 0
        voce['pezzi_scarto_sospetti'] += e.pezzi_scarto or 0
    risultato = sorted(per_op.values(), key=lambda v: v['op_code'])
    return jsonify(ok=True, op_colpiti=risultato, totale=len(risultato))


@pp_bp.post('/api/dichiarazione-produzione/diagnostica-bug-fasi/azzera-movimenti')
def api_diagnostica_bug_fasi_azzera_movimenti():
    """
    Per gli OP colpiti dal bug (vedi api_diagnostica_bug_fasi): azzera SOLO
    i movimenti di magazzino (MovimentoGiacenzaWood, carico_produzione/
    scarico_produzione) legati al loro codice_articolo — stessa logica di
    reversal di api_dichiarazione_movimenti_azzera_periodo, qui filtrata
    per codice invece che per data. NON tocca EventoConsuntivoPP (restano
    per l'audit e per il tracciamento "già dichiarato" di ogni fase, es.
    Sega continua a sapere cosa è già stato fatto), NON tocca qta_buona/
    stato dell'OP — solo i movimenti di carico/scarico a magazzino.
    Richiede il PIN capo, come le altre operazioni di azzeramento massivo.
    """
    d = request.get_json(force=True)
    if not _verifica_pin_capo(d):
        return jsonify(ok=False, error='PIN capo non valido'), 403
    op_codes = d.get('op_codes')
    if not op_codes or not isinstance(op_codes, list):
        return jsonify(ok=False, error='Nessun OP indicato'), 400

    codici_articolo = {o.codice_articolo for o in
                        OrdineProduzione.query.filter(OrdineProduzione.codice.in_(op_codes)).all()}
    if not codici_articolo:
        return jsonify(ok=True, eliminati=0)

    movimenti = (MovimentoGiacenzaWood.query
                 .filter(MovimentoGiacenzaWood.codice.in_(codici_articolo),
                         MovimentoGiacenzaWood.tipo.in_(('carico_produzione', 'scarico_produzione')),
                         MovimentoGiacenzaWood.riferimento.in_(op_codes))
                 .all())
    n = len(movimenti)
    for m in movimenti:
        g = GiacenzaWood.query.get(m.codice)
        if g:
            g.quantita = (g.quantita or 0) - m.quantita
            g.aggiornato_il = datetime.utcnow()
        db.session.delete(m)
    db.session.add(AuditPP(op_code='', azione='AZZERA_MOVIMENTI_BUG_FASI',
                            dettaglio=f'azzerati {n} movimenti di magazzino su {len(op_codes)} OP colpiti dal bug fasi: {", ".join(op_codes)}'))
    db.session.commit()
    return jsonify(ok=True, eliminati=n)



# ── DIAGNOSTICA OP (sola lettura) ────────────────────────────────────────────
@pp_bp.get('/api/diagnostica/op/<op_code>')
def api_diagnostica_op(op_code):
    """
    Fotografia COMPLETA di un Ordine di Produzione, per capire perché i conti
    non tornano (richiesta Mauri, 07/10/2026 — OP-2026-000063): albero,
    dichiarazioni (approvate e in stand-by), movimenti di magazzino legati
    all'OP, giacenza e WIP di ogni componente, credito da valle, saldo
    mostrato da Lista di Lavoro e da Monitor Live per ogni reparto, e un
    elenco di ANOMALIE trovate. SOLA LETTURA: nessuna scrittura, nessun
    numero di lista assegnato. Uso: apri l'indirizzo nel browser.
    """
    from models import MovimentoGiacenzaWood, GiacenzaWood
    o = OrdineProduzione.query.filter_by(codice=op_code).first()
    if not o:
        return jsonify(errore=True, messaggio=f'{op_code} non trovato'), 404
    out = {'op': _ordine(o), 'errori_diagnostica': []}

    def sez(nome, fn):
        try:
            out[nome] = fn()
        except Exception as e:      # una sezione che fallisce non deve nascondere le altre
            db.session.rollback()
            out[nome] = None
            out['errori_diagnostica'].append(f'{nome}: {type(e).__name__}: {e}')

    mappa = _carica_mappa_distinta_base_wood()
    nodi = _esplodi_componenti_op(o, mappa_distinta=mappa)
    codici = [n['codice'] for n in nodi]
    figli_a_padri = _figli_a_padri_da_mappa(mappa)
    eventi = (EventoConsuntivoPP.query.filter_by(op_code=o.codice)
              .order_by(EventoConsuntivoPP.timestamp_evento, EventoConsuntivoPP.id).all())
    fatti_totali = _fatti_totali_per_componente([o.codice])
    codici_set = set(codici)

    def _eventi():
        return [{'event_id': e.event_id, 'quando': e.timestamp_evento.isoformat() if e.timestamp_evento else None,
                 'ricevuto_il': e.ricevuto_il.isoformat() if e.ricevuto_il else None, 'fase': e.fase,
                 'componente': e.componente or f'(finale {o.codice_articolo})', 'pezzi_buoni': e.pezzi_buoni,
                 'pezzi_scarto': e.pezzi_scarto, 'minuti': e.tempo_minuti, 'approvato': e.approvato_direzione,
                 'visionato': e.visionato, 'operatore': e.operatore} for e in eventi]
    sez('eventi', _eventi)

    def _movimenti():
        righe = (MovimentoGiacenzaWood.query.filter(MovimentoGiacenzaWood.riferimento.like(f'%{o.codice}%'))
                 .order_by(MovimentoGiacenzaWood.creato_il, MovimentoGiacenzaWood.id).all())
        return [{'quando': m.creato_il.isoformat() if m.creato_il else None, 'codice': m.codice, 'tipo': m.tipo,
                 'quantita': m.quantita, 'riferimento': m.riferimento, 'note': m.note} for m in righe]
    sez('movimenti_magazzino_dell_op', _movimenti)

    cicli = {}
    for c in (CicloLavoroWood.query.filter(CicloLavoroWood.codice.in_(codici))
              .order_by(CicloLavoroWood.codice, CicloLavoroWood.sequenza).all()) if codici else []:
        cicli.setdefault(c.codice, []).append(c)
    wip = _wip_fase_per_codice(codici) if codici else {}
    giac = {g.codice: g.quantita for g in GiacenzaWood.query.filter(GiacenzaWood.codice.in_(codici)).all()} if codici else {}

    def _componenti():
        res = []
        for n in nodi:
            cod = n['codice']
            finale = (cod == o.codice_articolo)
            ev = [e for e in eventi if (e.componente is None and finale) or e.componente == cod]
            per_fase = {}
            for e in ev:
                r = per_fase.setdefault(e.fase, {'buoni_approvati': 0, 'buoni_in_stand_by': 0, 'scarto': 0, 'minuti': 0, 'n_eventi': 0})
                r['buoni_approvati' if e.approvato_direzione else 'buoni_in_stand_by'] += e.pezzi_buoni or 0
                r['scarto'] += e.pezzi_scarto or 0
                r['minuti'] += e.tempo_minuti or 0
                r['n_eventi'] += 1
            mov = (MovimentoGiacenzaWood.query.filter(MovimentoGiacenzaWood.codice == cod.upper(),
                                                      MovimentoGiacenzaWood.riferimento.like(f'%{o.codice}%')).all())
            res.append({
                'codice': cod, 'finale': finale, 'moltiplicatore': n['moltiplicatore'],
                'qta_necessaria': round((o.qta_pianificata or 0) * n['moltiplicatore'], 4),
                'giacenza_attuale': giac.get(cod, 0),
                'wip_per_fase': {str(k): v for k, v in (wip.get(cod) or {}).items()},
                'ciclo': [{'seq': c.sequenza, 'centro': c.centro_costo.nome if c.centro_costo else None,
                           'pz_ora': c.produttivita_oraria} for c in cicli.get(cod, [])],
                'padri_nella_catena': sorted(p for p in figli_a_padri.get(cod, ()) if p in codici_set),
                'dichiarato_per_fase': per_fase,
                'carico_produzione_op': round(sum(m.quantita for m in mov if m.tipo == 'carico_produzione'), 4),
                'scarico_produzione_op': round(sum(m.quantita for m in mov if m.tipo == 'scarico_produzione'), 4),
                'credito_da_valle': _credito_da_valle(o, cod, codici_set, figli_a_padri, fatti_totali),
            })
        return res
    sez('componenti', _componenti)

    def _per_reparto():
        from blueprints.monitor.routes import _righe_macchina
        centri = {}
        for cod in codici:
            for c in cicli.get(cod, []):
                if c.centro_costo:
                    centri[c.centro_costo.id] = c.centro_costo
        res = {}
        for cid, centro in sorted(centri.items(), key=lambda kv: kv[1].nome):
            r = {}
            try:
                ll = _lista_lavoro_op(o, centro, assegna_numero=False)
                r['lista_lavoro'] = [{'codice': x['codice'], 'necessari': x['nr_pz_da_fare'], 'fatti': x['pezzi_fatti'],
                                      'saldo': x['saldo']} for g in ll['gruppi'] for x in g['righe']]
            except Exception as e:
                r['lista_lavoro'] = f'errore: {e}'
            try:
                mon = _righe_macchina(centro)
                r['monitor_live'] = [{'sezione': sez_, 'codice': x['codice_lavorato'], 'totale': x['totale'],
                                      'fatti': x['pezzi_fatti'], 'saldo': x['saldo'], 'pct': x['pct'],
                                      'producibilita': x['stato_producibilita']}
                                     for sez_, righe in mon.items() for x in righe if x['op_codice'] == o.codice]
            except Exception as e:
                db.session.rollback()
                r['monitor_live'] = f'errore: {e}'
            res[centro.nome] = r
        return res
    sez('per_reparto', _per_reparto)

    def _kpi():
        # La tabella "Avanzamento Commesse" (Taglio/Fori/Curvatura/Sgola-Sati/Saldatura): stesse % mostrate in pagina
        from blueprints.produzione_pp.avanzamento import calcola_avanzamento_commesse
        risultati, _seg = calcola_avanzamento_commesse()
        r = next((x for x in risultati if x['op_codice'] == o.codice), None)
        return None if r is None else {'zone_pct': r['zone'], 'pct_op': r['pct'], 'saldo_op': r['saldo']}
    sez('avanzamento_commesse_kpi', _kpi)

    def _audit():
        return [{'quando': a.creato_il.isoformat() if a.creato_il else None, 'azione': a.azione, 'dettaglio': a.dettaglio}
                for a in AuditPP.query.filter_by(op_code=o.codice).order_by(AuditPP.id.desc()).limit(80).all()]
    sez('audit_ultimi_80', _audit)

    # ── anomalie automatiche ──
    anomalie = []
    for e in eventi:
        nome = e.componente or o.codice_articolo
        if nome not in codici_set:
            anomalie.append(f'Evento {e.event_id[:8]} su componente «{nome}» che NON è nell\'albero dell\'OP')
        elif not any(_fasi_corrispondono(c.centro_costo.nome, e.fase) for c in cicli.get(nome, []) if c.centro_costo):
            anomalie.append(f'Evento {e.event_id[:8]}: fase «{e.fase}» non corrisponde a nessun reparto del ciclo di {nome} '
                            f'(conta pezzi ma nessun Monitor/Lista li vede)')
        if not e.approvato_direzione:
            anomalie.append(f'Evento {e.event_id[:8]} ({e.pezzi_buoni} pz, {nome}, {e.fase}) in STAND-BY: non conta nei saldi')
    visti = {}
    for e in eventi:
        k = (e.componente, e.fase, e.pezzi_buoni, e.pezzi_scarto, e.tempo_minuti)
        if visti.setdefault(k, e.event_id) != e.event_id:
            anomalie.append(f'Possibile DUPLICATO: stessi dati di {visti[k][:8]} e {e.event_id[:8]} '
                            f'({e.componente or o.codice_articolo}, {e.fase}, {e.pezzi_buoni} pz)')
    for c in (out.get('componenti') or []):
        if c['giacenza_attuale'] < 0:
            anomalie.append(f'{c["codice"]}: giacenza NEGATIVA ({c["giacenza_attuale"]})')
        # più fasi dello stesso componente (es. Segatrice poi Trapani) dichiarano gli STESSI pezzi: conta la fase più avanti, non la somma
        buoni = max((f['buoni_approvati'] for f in c['dichiarato_per_fase'].values()), default=0)
        ultima = c['ciclo'][-1]['centro'] if c['ciclo'] else None
        buoni_ultima = sum(f['buoni_approvati'] for k, f in c['dichiarato_per_fase'].items()
                           if ultima and _fasi_corrispondono(ultima, k))
        if c['carico_produzione_op'] and abs(c['carico_produzione_op'] - buoni_ultima) > 0.001:
            anomalie.append(f'{c["codice"]}: carico a magazzino per questo OP {c["carico_produzione_op"]} ≠ pezzi buoni '
                            f'approvati all\'ultima fase ({buoni_ultima})')
        for i, fase_ciclo in enumerate(c['ciclo'][1:], start=1):
            prec = c['ciclo'][i - 1]['centro']
            b_prec = sum(f['buoni_approvati'] for k, f in c['dichiarato_per_fase'].items() if _fasi_corrispondono(prec, k))
            b_qui = sum(f['buoni_approvati'] for k, f in c['dichiarato_per_fase'].items() if _fasi_corrispondono(fase_ciclo['centro'], k))
            if b_qui > b_prec:
                anomalie.append(f'{c["codice"]}: {fase_ciclo["centro"]} ha {b_qui} pz dichiarati ma la fase prima ({prec}) solo {b_prec} '
                                f'(dichiarazione annullata o saltata?)')
        if c['finale'] and (o.qta_buona or 0) != buoni_ultima:
            anomalie.append(f'OP: qta_buona {o.qta_buona} ≠ pezzi buoni approvati all\'ultima fase del finale ({buoni_ultima})')
        if buoni > c['qta_necessaria'] + 0.001:
            anomalie.append(f'{c["codice"]}: dichiarati {buoni} pz approvati, più dei {c["qta_necessaria"]} necessari')
    out['anomalie_trovate'] = anomalie or ['nessuna anomalia automatica: confronta eventi, movimenti e saldi qui sopra']
    return app_json(out)


def app_json(dati):
    """JSON leggibile nel browser (accenti veri, indentato)."""
    import json
    from flask import Response
    return Response(json.dumps(dati, ensure_ascii=False, indent=2, default=str), mimetype='application/json')



# ══════════════════════════════════════════════════════════════════════════════
#  SOSTITUZIONE MATERIALE PER COMMESSA (richiesta Mauri, 13/10/2026)
#  Cambia un materiale della distinta SOLO per un OP: la distinta base resta
#  invariata. Vedi SostituzioneMaterialeOP e sostituzioni_attive (magazzino).
# ══════════════════════════════════════════════════════════════════════════════

def _righe_distinta_originale_op(o):
    """Tutte le coppie (padre, figlio) della distinta ORIGINALE dell'OP (senza
    sostituzioni), con la quantita' — le sole righe sostituibili."""
    righe, visti = [], set()

    def walk(codice, profondita):
        if profondita > 15 or codice in visti:
            return
        visti.add(codice)
        for r in _righe_bom_attive_wood(codice):
            righe.append({'codice_padre': r.codice_padre, 'materiale': r.codice_figlio,
                          'quantita': r.quantita})
            walk(r.codice_figlio, profondita + 1)
    walk(o.codice_articolo, 0)
    for r in righe:
        r['materia_prima'] = not _righe_bom_attive_wood(r['materiale'])
    # Materie prime per prime: e' quello che di solito si sostituisce (es. T1515 -> T1515SP1)
    righe.sort(key=lambda r: (not r['materia_prima'], r['materiale']))
    return righe


def _sostituzione_dict(x):
    return {'id': x.id, 'codice_padre': x.codice_padre, 'originale': x.materiale_originale,
            'sostitutivo': x.materiale_sostitutivo, 'motivo': x.motivo,
            'creato_il': x.creato_il.strftime('%d/%m/%Y %H:%M') if x.creato_il else ''}


@pp_bp.get('/api/ordini-produzione/<int:oid>/sostituzioni-materiale')
def api_sostituzioni_materiale_op(oid):
    o = OrdineProduzione.query.get_or_404(oid)
    righe = _righe_distinta_originale_op(o)
    descr = _descrizioni_per_codici({r['materiale'] for r in righe} | {r['codice_padre'] for r in righe})
    for r in righe:
        r['descrizione'] = descr.get(r['materiale'], '')
        r['descrizione_padre'] = descr.get(r['codice_padre'], '')
    return jsonify(op={'id': o.id, 'codice': o.codice, 'commessa': o.commessa or '',
                       'codice_articolo': o.codice_articolo, 'stato': o.stato},
                   attive=[_sostituzione_dict(x) for x in sostituzioni_per_op(o.id).values()],
                   righe_distinta=righe)


@pp_bp.post('/api/ordini-produzione/<int:oid>/sostituzioni-materiale')
def api_crea_sostituzione_materiale(oid):
    d = request.get_json(force=True) or {}
    if not _verifica_pin_direzione(d):
        return jsonify(ok=False, error='PIN Direzione non valido'), 403
    o = OrdineProduzione.query.get_or_404(oid)
    if o.stato == 'Chiuso CO':
        return jsonify(ok=False, error='Ordine chiuso: non si possono piu\' cambiare i materiali'), 400
    padre = (d.get('codice_padre') or '').strip()
    originale = (d.get('originale') or '').strip()
    sostitutivo = (d.get('sostitutivo') or '').strip().upper()
    motivo = (d.get('motivo') or '').strip()
    if not motivo:
        return jsonify(ok=False, error='Il motivo e\' obbligatorio'), 400
    if not sostitutivo or sostitutivo == originale.upper():
        return jsonify(ok=False, error='Indica un materiale sostitutivo diverso dall\'originale'), 400
    if not any(r['codice_padre'] == padre and r['materiale'] == originale for r in _righe_distinta_originale_op(o)):
        return jsonify(ok=False, error=f'{originale} non e\' un materiale di {padre} nella distinta di questo ordine'), 400
    conosciuto = (GiacenzaWood.query.get(sostitutivo) is not None
                  or ArticoloApprovvigionamento.query.filter_by(codice=sostitutivo).first() is not None
                  or DistintaBaseWood.query.filter_by(codice_figlio=sostitutivo).first() is not None)
    if not conosciuto:
        return jsonify(ok=False, error=f'Codice {sostitutivo} sconosciuto: non risulta ne\' a magazzino ne\' in anagrafica acquisti. '
                                       'Controlla di averlo scritto giusto.'), 400
    for vecchia in SostituzioneMaterialeOP.query.filter_by(op_id=o.id, codice_padre=padre,
                                                           materiale_originale=originale, revocata_il=None).all():
        vecchia.revocata_il = datetime.utcnow()
    x = SostituzioneMaterialeOP(op_id=o.id, codice_padre=padre, materiale_originale=originale,
                                materiale_sostitutivo=sostitutivo, motivo=motivo)
    db.session.add(x)
    _audit(o, 'SOSTITUZIONE_MATERIALE',
           f'{padre}: {originale} -> {sostitutivo} solo per questa commessa — motivo: {motivo}')
    db.session.commit()
    return jsonify(ok=True, sostituzione=_sostituzione_dict(x))


@pp_bp.post('/api/sostituzioni-materiale/<int:sid>/revoca')
def api_revoca_sostituzione_materiale(sid):
    d = request.get_json(force=True) or {}
    if not _verifica_pin_direzione(d):
        return jsonify(ok=False, error='PIN Direzione non valido'), 403
    x = SostituzioneMaterialeOP.query.get_or_404(sid)
    if x.revocata_il is None:
        x.revocata_il = datetime.utcnow()
        o = OrdineProduzione.query.get(x.op_id)
        if o:
            _audit(o, 'SOSTITUZIONE_MATERIALE_REVOCATA',
                   f'{x.codice_padre}: torna {x.materiale_originale} (era {x.materiale_sostitutivo})')
        db.session.commit()
    return jsonify(ok=True)


@pp_bp.get('/api/sostituzioni-materiale/attive')
def api_sostituzioni_materiale_attive():
    """{op_id: n. sostituzioni attive} — per il segnale sulla lista Ordini di Produzione."""
    try:
        righe = SostituzioneMaterialeOP.query.filter_by(revocata_il=None).all()
    except Exception:
        db.session.rollback()
        righe = []
    conteggio = {}
    for x in righe:
        conteggio[str(x.op_id)] = conteggio.get(str(x.op_id), 0) + 1
    return jsonify(conteggio)


# ══════════════════════════════════════════════════════════════════════════════
#  COMPONENTE AGGIUNTO PER COMMESSA (richiesta Mauri, 20/11/2026)
#  Es. T250DT: per una commessa va saldata anche la targhetta TAVR1015, che la
#  distinta non prevede. Non si cambia un materiale: se ne AGGIUNGE uno, solo
#  per quell'OP. Viene impegnato a magazzino e scaricato alla dichiarazione del
#  padre come una riga normale di distinta (vedi AggiuntaMaterialeOP e
#  sostituzioni_attive in magazzino). La distinta base resta invariata.
# ══════════════════════════════════════════════════════════════════════════════

def _padri_aggiunta_op(o):
    """Dove si puo' aggiungere un componente: il prodotto finito dell'OP e i
    suoi semilavorati (codici della distinta che hanno a loro volta figli)."""
    padri = [o.codice_articolo]
    for r in _righe_distinta_originale_op(o):
        if not r['materia_prima'] and r['materiale'] not in padri:
            padri.append(r['materiale'])
    return padri


def _aggiunta_dict(x):
    return {'id': x.id, 'codice_padre': x.codice_padre, 'codice': x.codice_figlio, 'quantita': x.quantita,
            'motivo': x.motivo, 'creato_il': x.creato_il.strftime('%d/%m/%Y %H:%M') if x.creato_il else ''}


@pp_bp.get('/api/ordini-produzione/<int:oid>/aggiunte-materiale')
def api_aggiunte_materiale_op(oid):
    o = OrdineProduzione.query.get_or_404(oid)
    padri = _padri_aggiunta_op(o)
    descr = _descrizioni_per_codici(set(padri))
    return jsonify(op={'id': o.id, 'codice': o.codice, 'commessa': o.commessa or '',
                       'codice_articolo': o.codice_articolo, 'stato': o.stato},
                   attive=[_aggiunta_dict(x) for lista in aggiunte_per_op(o.id).values() for x in lista],
                   padri=[{'codice': p, 'descrizione': descr.get(p, ''), 'prodotto_finito': p == o.codice_articolo}
                          for p in padri])


@pp_bp.post('/api/ordini-produzione/<int:oid>/aggiunte-materiale')
def api_crea_aggiunta_materiale(oid):
    d = request.get_json(force=True) or {}
    if not _verifica_pin_direzione(d):
        return jsonify(ok=False, error='PIN Direzione non valido'), 403
    o = OrdineProduzione.query.get_or_404(oid)
    if o.stato in ('Tecnicamente completato', 'Chiuso CO'):
        return jsonify(ok=False, error='Ordine gia\' completato: non si possono piu\' aggiungere componenti'), 400
    padre = (d.get('codice_padre') or o.codice_articolo).strip()
    codice = (d.get('codice') or '').strip().upper()
    motivo = (d.get('motivo') or '').strip()
    try:
        quantita = float(str(d.get('quantita', '')).replace(',', '.'))
    except ValueError:
        quantita = 0
    if not motivo:
        return jsonify(ok=False, error='Il motivo e\' obbligatorio'), 400
    if quantita <= 0:
        return jsonify(ok=False, error='Indica quanti pezzi servono per ogni pezzo (es. 1)'), 400
    if not codice or codice == padre.upper():
        return jsonify(ok=False, error='Indica il codice del componente da aggiungere'), 400
    if padre not in _padri_aggiunta_op(o):
        return jsonify(ok=False, error=f'{padre} non fa parte di questo ordine'), 400
    conosciuto = (GiacenzaWood.query.get(codice) is not None
                  or ArticoloApprovvigionamento.query.filter_by(codice=codice).first() is not None
                  or DistintaBaseWood.query.filter_by(codice_figlio=codice).first() is not None)
    if not conosciuto:
        return jsonify(ok=False, error=f'Codice {codice} sconosciuto: non risulta ne\' a magazzino ne\' in anagrafica acquisti. '
                                       'Controlla di averlo scritto giusto.'), 400
    gia = AggiuntaMaterialeOP.query.filter_by(op_id=o.id, codice_padre=padre, codice_figlio=codice, revocata_il=None).first()
    if gia:
        return jsonify(ok=False, error=f'{codice} e\' gia\' aggiunto a {padre} su questa commessa: '
                                       'revocalo prima se vuoi cambiare la quantita\''), 400
    x = AggiuntaMaterialeOP(op_id=o.id, codice_padre=padre, codice_figlio=codice, quantita=quantita, motivo=motivo)
    db.session.add(x)
    _audit(o, 'AGGIUNTA_MATERIALE',
           f'{padre}: aggiunto {codice} x {quantita:g} solo per questa commessa — motivo: {motivo}')
    db.session.commit()
    return jsonify(ok=True, aggiunta=_aggiunta_dict(x))


@pp_bp.post('/api/aggiunte-materiale/<int:aid>/revoca')
def api_revoca_aggiunta_materiale(aid):
    d = request.get_json(force=True) or {}
    if not _verifica_pin_direzione(d):
        return jsonify(ok=False, error='PIN Direzione non valido'), 403
    x = AggiuntaMaterialeOP.query.get_or_404(aid)
    if x.revocata_il is None:
        x.revocata_il = datetime.utcnow()
        o = OrdineProduzione.query.get(x.op_id)
        if o:
            _audit(o, 'AGGIUNTA_MATERIALE_REVOCATA', f'{x.codice_padre}: tolto {x.codice_figlio} x {x.quantita:g}')
        db.session.commit()
    return jsonify(ok=True)


@pp_bp.get('/api/aggiunte-materiale/attive')
def api_aggiunte_materiale_attive():
    """{op_id: n. componenti aggiunti attivi} — per il segnale sulla lista Ordini di Produzione."""
    try:
        righe = AggiuntaMaterialeOP.query.filter_by(revocata_il=None).all()
    except Exception:
        db.session.rollback()
        righe = []
    conteggio = {}
    for x in righe:
        conteggio[str(x.op_id)] = conteggio.get(str(x.op_id), 0) + 1
    return jsonify(conteggio)


@pp_bp.get('/api/sostituzioni-materiale/cerca')
def api_cerca_materiale_sostitutivo():
    """Menu intelligente per il materiale sostitutivo (Mauri, 13/10/2026).
    Cerca tra magazzino, anagrafica acquisti e materiali di distinta. Ordine:
    1) codici 'simili' all'originale (stessa radice, es. T1515 -> T1515SP1),
    2) con giacenza disponibile, 3) gli altri. Senza testo mostra i simili."""
    q = (request.args.get('q') or '').strip().upper()
    originale = (request.args.get('originale') or '').strip().upper()
    radice = originale[:max(3, len(originale) - 2)] if originale else ''
    filtro = q or radice
    if not filtro:
        return jsonify([])
    like = f'%{filtro}%'
    codici = set()
    for (c,) in db.session.query(GiacenzaWood.codice).filter(db.func.upper(GiacenzaWood.codice).like(like)).limit(300):
        codici.add(c.upper())
    for (c,) in db.session.query(ArticoloApprovvigionamento.codice).filter(
            db.func.upper(ArticoloApprovvigionamento.codice).like(like)).limit(300):
        codici.add(c.upper())
    for (c,) in db.session.query(DistintaBaseWood.codice_figlio).filter(
            db.func.upper(DistintaBaseWood.codice_figlio).like(like)).distinct().limit(300):
        codici.add(c.upper())
    codici.discard(originale)
    if not codici:
        return jsonify([])
    giac = {g.codice.upper(): g.quantita or 0 for g in GiacenzaWood.query.filter(GiacenzaWood.codice.in_(codici)).all()}
    um = {a.codice.upper(): a.unita_misura or '' for a in
          ArticoloApprovvigionamento.query.filter(ArticoloApprovvigionamento.codice.in_(codici)).all()}
    descr = _descrizioni_per_codici(codici)
    def simile(c):
        return bool(radice) and c.startswith(radice)
    risultati = [{'codice': c, 'descrizione': descr.get(c, ''), 'giacenza': round(giac.get(c, 0), 2),
                  'unita_misura': um.get(c, ''), 'simile': simile(c)} for c in codici]
    risultati.sort(key=lambda r: (not r['simile'], r['giacenza'] <= 0, not r['codice'].startswith(q) if q else False,
                                  r['codice']))
    return jsonify(risultati[:25])


# ══ LIVE CARPENTERIA (Mauri e Angelo, 10/12/2026) ═══════════════════════════════════════════════
# Monitor d'officina come il LIVE Conto lavoro, ma per i NOSTRI prodotti: tutti gli Ordini di
# Produzione aperti in una lista unica per priorità (nessun raggruppamento), ognuno con l'ULTIMA
# fase del suo ciclo (Saldatura, ma anche Piegatura per gli archetti...). Popup del codice con
# tempi per fase (da MasterWork), foto, documenti, scheda trattamenti, distinta ed etichetta.
# Solo lettura: la stessa postazione blindata del LIVE Conto lavoro può aprirlo.
@pp_bp.get('/carpenteria/live')
def pagina_live_carpenteria():
    from blueprints.conto_lavoro.routes import COOKIE_TOTEM, angelo_attivo
    capo = angelo_attivo() or (request.args.get('capo') == '1' and request.cookies.get(COOKIE_TOTEM) != '1')
    risposta = current_app.make_response(render_template('produzione_pp/live_carpenteria.html', postazione=not capo))
    if not capo and not angelo_attivo():
        risposta.set_cookie(COOKIE_TOTEM, '1', max_age=10 * 365 * 24 * 3600, httponly=True, samesite='Lax',
                            secure=request.is_secure or request.headers.get('X-Forwarded-Proto') == 'https')
    risposta.headers['Cache-Control'] = 'no-store'
    return risposta


@pp_bp.post('/api/masterwork/fasi-prodotto')
def api_masterwork_fasi_prodotto():
    """FASI di MasterWork di ogni codice prodotto (fase A retro, B retro 2, C saldatura finale...) con tempo
    standard e PEZZI FATTI in quella fase dalla data indicata (lavori completati, /api/analytics/lavori).
    Per il LIVE Carpenteria, una riga per codice con le fasi divise (Mauri e Angelo, 10/12/2026).
    Corpo: {"codici": {"C10": "2026-11-02", ...}} -> {"ok", "fasi": {"C10": [{fase, descrizione, minuti, pezzi}]}}"""
    from concurrent.futures import ThreadPoolExecutor
    richiesta = (request.get_json(silent=True) or {}).get('codici') or {}
    if isinstance(richiesta, list):
        richiesta = {c: None for c in richiesta}
    codici = {str(c).strip(): (str(d)[:10] if d else '') for c, d in list(richiesta.items())[:300] if str(c).strip()}
    url_mw = current_app.config.get('MASTERWORK_URL', '').rstrip('/')
    if not url_mw:
        return jsonify(ok=False, error='MASTERWORK_URL non impostato', fasi={})
    anagrafica = _tempi_mw_dati()
    if anagrafica is None:
        return jsonify(ok=False, error='MasterWork non risponde', fasi={})
    _tempi_reali_mw(url_mw)
    lavori = _TEMPI_REALI_MW_CACHE.get('lavori') or []
    app = current_app._get_current_object()

    def uno(c):
        with app.app_context():
            return c, [i.strip().upper() for i in (_info_masterwork(c)['codice_interno'] or c).split(',') if i.strip()]
    with ThreadPoolExecutor(max_workers=8) as ex:
        interni = dict(ex.map(uno, codici))
    per_interno = {}
    for a in anagrafica:
        k = (a.get('codice_interno') or '').strip().upper()
        per_interno.setdefault(k, []).append(a)
    pezzi = {}
    for l in lavori:
        k = ((l.get('codice_interno') or '').strip().upper(), (l.get('fase') or '').strip().upper())
        try:
            n = float(l.get('pezzi_fatti') or 0)
        except (TypeError, ValueError):
            continue
        if n:
            pezzi.setdefault(k, []).append((str(l.get('giorno') or ''), n))
    esito = {}
    for c, dal in codici.items():
        fasi = []
        for x in interni.get(c) or []:
            for a in sorted(per_interno.get(x, []), key=lambda a: (a.get('fase') or '')):
                fase = (a.get('fase') or '').strip()
                try:
                    minuti = round(float(a.get('tempo_stimato') or 0), 2)
                except (TypeError, ValueError):
                    minuti = 0
                fatti = sum(n for g, n in pezzi.get((x, fase.upper()), []) if not dal or g >= dal)
                fasi.append({'interno': x, 'fase': fase, 'descrizione': a.get('descrizione_fase') or '',
                             'minuti': minuti, 'pezzi': int(fatti)})
        esito[c] = fasi
    return jsonify(ok=True, fasi=esito)


@pp_bp.get('/api/carpenteria/live')
def api_live_carpenteria():
    """Ordini di Produzione aperti (stati che impegnano) in ordine di priorità, con l'ultima fase del ciclo."""
    from models import FotoArticolo
    ordini = (OrdineProduzione.query.filter(OrdineProduzione.stato.in_(STATI_CHE_IMPEGNANO))
              .order_by(OrdineProduzione.priorita, *_ordine_impegno()).all())
    # ULTIMI ORDINI CHIUSI (Mauri, 11/12/2026): come nel LIVE Conto lavoro vanno in fondo, non tra i codici
    # in alto. Chiuso = tutto prodotto (fatti >= pianificati) o OP "Tecnicamente completato".
    codici = {o.codice_articolo for o in ordini}
    centri = {c.id: c.nome for c in CentroCostoWood.query.all()}
    ultima = {}
    if codici:
        for f in CicloLavoroWood.query.filter(CicloLavoroWood.codice.in_(codici)).all():
            if f.codice not in ultima or f.sequenza > ultima[f.codice].sequenza:
                ultima[f.codice] = f
    con_foto = ({c for (c,) in db.session.query(FotoArticolo.codice_articolo)
                 .filter(FotoArticolo.codice_articolo.in_(codici)).distinct().all()} if codici else set())
    righe = []
    for o in ordini:
        f = ultima.get(o.codice_articolo)
        pian, buoni = o.qta_pianificata or 0, o.qta_buona or 0
        righe.append({'op': o.codice, 'codice': o.codice_articolo, 'descrizione': o.descrizione or '',
                      'cliente': o.cliente or o.cliente_commessa_esterna or '', 'commessa': o.commessa or '',
                      'priorita': o.priorita, 'stato': o.stato,
                      'data_prevista': o.data_prevista.isoformat() if o.data_prevista else '',
                      'pianificati': pian, 'buoni': buoni, 'scarto': o.qta_scarto or 0,
                      'saldo': max(pian - buoni, 0), 'pct': round(min(100, buoni / pian * 100)) if pian else 0,
                      'ultima_fase': centri.get(f.centro_costo_id, '') if f else '',
                      'rilascio': (o.data_rilascio or o.creato_il).date().isoformat() if (o.data_rilascio or o.creato_il) else '',
                      'chiuso': o.stato == 'Tecnicamente completato' or (pian > 0 and buoni >= pian),
                      'ha_foto': o.codice_articolo in con_foto})
    return jsonify(righe)


@pp_bp.get('/api/carpenteria/op/<path:op_code>')
def api_live_carpenteria_op(op_code):
    """Dettaglio per il popup: ciclo, distinta con giacenza, foto, documenti, schede trattamento."""
    from models import FotoArticolo, DocumentoTecnicoArticolo, SchedaTrattamento
    o = OrdineProduzione.query.filter_by(codice=op_code).first_or_404()
    centri = {c.id: c.nome for c in CentroCostoWood.query.all()}
    ciclo = [{'sequenza': f.sequenza, 'centro': centri.get(f.centro_costo_id, ''),
              'pezzi_ora': f.produttivita_oraria or 0}
             for f in CicloLavoroWood.query.filter_by(codice=o.codice_articolo).order_by(CicloLavoroWood.sequenza).all()]
    distinta = []
    try:
        componenti = [c for c in _esplodi_componenti_op(o) if c['codice'] != o.codice_articolo]
    except Exception:
        componenti = []
    giac = ({g.codice: g.quantita or 0 for g in
             GiacenzaWood.query.filter(GiacenzaWood.codice.in_({c['codice'] for c in componenti})).all()}
            if componenti else {})
    saldo = max((o.qta_pianificata or 0) - (o.qta_buona or 0), 0)
    for c in componenti:
        distinta.append({'codice': c['codice'], 'descrizione': c.get('descrizione') or '',
                         'per_pezzo': c['moltiplicatore'], 'per_saldo': round(c['moltiplicatore'] * saldo, 3),
                         'giacenza': round(giac.get(c['codice'], 0), 3)})
    foto = [{'id': x.id, 'nome': x.nome_file} for x in
            FotoArticolo.query.filter_by(codice_articolo=o.codice_articolo).order_by(FotoArticolo.caricato_il.desc()).all()]
    documenti = [{'id': x.id, 'nome': x.nome_file, 'mime': x.tipo_mime} for x in
                 DocumentoTecnicoArticolo.query.filter_by(codice_articolo=o.codice_articolo)
                 .order_by(DocumentoTecnicoArticolo.caricato_il.desc()).all()]
    schede = []
    for s in (SchedaTrattamento.query.filter(db.func.upper(SchedaTrattamento.codice_articolo) == o.codice_articolo.upper())
              .order_by(SchedaTrattamento.id.desc()).limit(5).all()):
        schede.append({'id': s.id, 'numero': s.numero_scheda, 'tipo': s.info_trattamento.get('label', s.tipo_trattamento),
                       'colore': s.colore or '', 'fornitore': s.fornitore or '', 'commessa': s.commessa or '',
                       'data': s.creato_il.strftime('%d/%m/%Y') if s.creato_il else ''})
    return jsonify(ok=True, ciclo=ciclo, distinta=distinta, foto=foto, documenti=documenti, schede=schede)
