// ── Anomalie del Conto Lavoro: funzioni comuni (Mauri, 28/11/2026) ──────────
// Incluso con include in LIVE, Riepilogo ordini, Magazzino e pagina Anomalie.
// Due fonti, una sola lista:
//   - OPERAIO: segnalate dal cellulare in MasterWork (letta via IronProduction),
//     chiuse in cl_anomalia_risolta;
//   - ANGELO:  segnalate dal pulsante ⚠️ su un codice (cl_anomalia).
const CLA = {aperte: [], perCodice: {}, avviso: ''};
// Le segnalazioni LIBERE degli operai su MasterWork (es. "e' mancata la corrente") restano SOLO su MasterWork: nel Conto lavoro
// entrano solo le anomalie di TEMPO/PREZZO inserite da Angelo (es. fase registrata 2 ore, in realta' 3) — Mauri, 02/12/2026.
// Per riattivare la fonte operai basta mettere true.
const CLA_FONTE_OPERAI = false;
// Le segnalazioni di TEMPO dell'operaio (tasto «Segnala anomalia tempi» sul cellulare: previsto contro reale + motivo)
// invece entrano: sono anomalie di tempo vere. Id offsettati per non scontrarsi con quelli delle segnalazioni libere.
const CLA_OFFSET_TEMPI = 1000000;
const claEsc = t => String(t ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const claData = iso => {
  if(!iso) return '';
  const d = new Date(/[zZ]|[+-]\d\d:?\d\d$/.test(iso) ? iso : iso + 'Z');
  return isNaN(d) ? iso : d.toLocaleString('it-IT', {timeZone:'Europe/Rome', day:'2-digit', month:'2-digit',
                                                       year:'2-digit', hour:'2-digit', minute:'2-digit'});
};
async function claJson(url, opzioni){
  try{ const r = await fetch(url, opzioni); return await r.json(); }catch(e){ return null; }
}
const claPost = (url, corpo) => claJson(url, {method:'POST', headers:{'Content-Type':'application/json'},
                                              body: JSON.stringify(corpo || {})});

// genere: TEMPO = problema di produzione (operai e anomalie di tempo di Angelo) → compare nel LIVE;
//         PREZZO = tempi già ottimizzati, si tratta solo col cliente → NON compare nel LIVE.
const CLA_GENERI = {TEMPO: '⏱ Tempo', PREZZO: '💶 Prezzo'};
// Carica le anomalie APERTE delle due fonti. codici = codici cliente da controllare per MasterWork.
async function claCarica(codici){
  const avvisi = [];
  const [risolte, mw, angelo, mwTempi] = await Promise.all([
    claJson('/conto-lavoro/api/anomalie-risolte'),
    CLA_FONTE_OPERAI && codici && codici.length ? claPost('/api/masterwork/anomalie', {codici}) : Promise.resolve({anomalie: []}),
    claJson('/conto-lavoro/api/anomalie-angelo?stato=aperte'),
    codici && codici.length ? claPost('/api/masterwork/anomalie-tempi', {codici}) : Promise.resolve({anomalie: []}),
  ]);
  const giaRisolte = new Set(Array.isArray(risolte) ? risolte.map(x => x.mw_id) : []);
  if(!Array.isArray(risolte) && risolte && risolte.error) avvisi.push(risolte.error);
  if(mw && mw.ok === false && mw.error) avvisi.push('MasterWork: ' + mw.error);
  if(!Array.isArray(angelo) && angelo && angelo.error) avvisi.push(angelo.error);
  const lista = [];
  const fmtN = n => (Math.round(Number(n) * 10) / 10).toLocaleString('it-IT');
  ((mwTempi && mwTempi.anomalie) || []).filter(a => !giaRisolte.has(CLA_OFFSET_TEMPI + a.id)).forEach(a => {
    const scost = a.scostamento_pct == null ? '' : ` (${a.scostamento_pct > 0 ? '+' : ''}${fmtN(a.scostamento_pct)}%)`;
    const testo = `Previsto ${a.tempo_previsto_min ? fmtN(a.tempo_previsto_min) : '?'} min/pz, reale ${fmtN(a.tempo_reale_min)} min/pz${scost}`
      + (a.fase ? ` · fase ${a.fase}` : '') + ` — ${a.motivo || ''}${a.nota ? ': ' + a.nota : ''}`;
    lista.push({chiave: 'mt-' + a.id, tipo: 'mwt', id: a.id, fonte: 'OPERAIO', genere: 'TEMPO', codici: a.codici || [],
      chi: a.operaio || '', descrizione: testo, quando: a.creato_il || '', fase: a.fase || '',
      codice_interno: a.codice_interno || '', azione: 'TEMPI', grezza: a});
  });
  ((mw && mw.anomalie) || []).filter(a => !giaRisolte.has(a.id)).forEach(a => lista.push({
    chiave: 'mw-' + a.id, tipo: 'mw', id: a.id, fonte: 'OPERAIO', genere: 'TEMPO', codici: a.codici || [],
    chi: a.operaio || '', descrizione: a.motivo || '', quando: a.creato_il || '', fase: a.fase || '',
    codice_interno: a.codice_interno || '', azione: a.azione || '', grezza: a}));
  (Array.isArray(angelo) ? angelo : []).forEach(a => lista.push({
    chiave: 'an-' + a.id, tipo: 'angelo', id: a.id, fonte: 'ANGELO', genere: a.tipo || 'TEMPO', codici: [a.codice],
    chi: a.segnalata_da || '', descrizione: a.descrizione || '', quando: a.segnalata_il || '',
    numero_ordine: a.numero_ordine || '', cliente: a.cliente || '', grezza: a}));
  lista.sort((x, y) => String(y.quando).localeCompare(String(x.quando)));
  CLA.aperte = lista;
  CLA.perCodice = {};
  lista.forEach(a => a.codici.forEach(c => (CLA.perCodice[c] = CLA.perCodice[c] || []).push(a)));
  CLA.avviso = avvisi.join(' · ');
  return lista;
}

// Etichette cliccabili separate (Mauri, 05/12/2026): ⏱ TEMPO = produzione, 💶 PREZZO = da trattare col cliente.
// Portano alla pagina Anomalie e aprono il popup di quel codice per quel tipo.
function claBadge(codice, grande){
  const voci = CLA.perCodice[codice] || [];
  return ['TEMPO', 'PREZZO'].map(genere => {
    const n = voci.filter(a => (a.genere || 'TEMPO') === genere).length;
    if(!n) return '';
    const testo = genere === 'TEMPO' ? `⏱ ${n} tempi/produzione` : `💶 ${n} prezzo`;
    return `<a href="/conto-lavoro/${genere === 'PREZZO' ? 'trattative-prezzi' : 'anomalie'}?codice=${encodeURIComponent(codice)}&genere=${genere}" target="_blank"
               class="cla-badge ${genere}${grande ? ' grande' : ''}" onclick="event.stopPropagation()"
               title="Anomalie di ${genere === 'TEMPO' ? 'TEMPO (produzione)' : 'PREZZO (col cliente)'} da risolvere: clicca">${testo}</a>`;
  }).join(' ');
}
// Il codice: se ha anomalie aperte diventa rosso e cliccabile (porta alla pagina Anomalie)
function claCodice(codice){
  if(!(CLA.perCodice[codice] || []).length) return `<b>${claEsc(codice)}</b>`;
  return `<a href="/conto-lavoro/anomalie?codice=${encodeURIComponent(codice)}" target="_blank" onclick="event.stopPropagation()"
             style="color:#ff6b6b;font-weight:900;text-decoration:underline" title="Anomalie da risolvere: clicca">⚠️ ${claEsc(codice)}</a>`;
}
// Pulsante per segnalare un'anomalia su un codice (Riepilogo ordini)
function claPulsanteSegnala(articolo_id, codice, ordine_id, descr){
  return `<button type="button" class="cla-btn-segnala" title="Segnala un'anomalia (tempo o prezzo) su questo codice"
            onclick='event.stopPropagation(); claSegnala(${JSON.stringify({articolo_id, codice, ordine_id: ordine_id || null, descr: descr || ''}).replace(/'/g, "&#39;")})'>⚠️ Segnala</button>`;
}

// ── finestre (stile proprio: funzionano sia nelle pagine normali sia nel LIVE)
(function(){
  const st = document.createElement('style');
  st.textContent = `
  .cla-badge{display:inline-block;margin-top:3px;padding:2px 7px;border-radius:5px;background:#5a1010;color:#fff !important;
    border:1px solid #ff4d4d;font-size:10px;font-weight:800;text-decoration:none;white-space:nowrap;animation:claLamp 1.4s infinite;cursor:pointer}
  .cla-badge.grande{font-size:12px;padding:4px 10px}
  .cla-badge.PREZZO{background:#2a1a48;border-color:#a970ff;animation:none}
  @keyframes claLamp{50%{opacity:.6}}
  .cla-btn-segnala{background:transparent;color:#ff8a8a;border:1px solid #c0392b;border-radius:6px;padding:3px 8px;
    font-size:11px;font-weight:700;cursor:pointer;white-space:nowrap}
  .cla-btn-segnala:hover{background:#5a1010;color:#fff}
  .cla-overlay{position:fixed;inset:0;background:rgba(2,8,18,.8);display:flex;align-items:center;justify-content:center;z-index:9999;padding:16px}
  .cla-box{background:#0a1623;color:#eaf4ff;border:2px solid #1e6fa5;border-radius:12px;padding:20px;width:min(560px,96vw);
    font-family:'Segoe UI',Arial,sans-serif;box-shadow:0 10px 40px rgba(0,0,0,.6)}
  .cla-box.verde{border-color:#1a9e5c}.cla-box.rossa{border-color:#ff4d4d}
  .cla-tit{font-size:20px;font-weight:900;margin-bottom:6px}
  .cla-sub{font-size:12px;color:#9fb8d0;margin-bottom:10px}
  .cla-cit{font-size:15px;color:#ffd6d6;margin:6px 0}
  .cla-lab{display:block;font-size:12px;color:#6b8aaa;margin:10px 0 4px}
  .cla-box textarea,.cla-box input{width:100%;box-sizing:border-box;background:#0f2237;color:#fff;border:1px solid #1e6fa5;
    border-radius:8px;padding:10px;font:inherit;font-size:14px}
  .cla-box textarea{min-height:110px}
  .cla-err{color:#ff6b6b;font-size:12px;min-height:16px;margin-top:6px}
  .cla-azioni{display:flex;gap:8px;margin-top:12px}
  .cla-azioni button{border:0;border-radius:8px;padding:10px;font-weight:800;cursor:pointer;font-size:14px;color:#fff}
  .cla-tipi{display:flex;gap:8px}
  .cla-tipo{flex:1;text-align:left;background:#0f2237;color:#fff;border:2px solid #33475e;border-radius:10px;padding:10px;
    font-weight:900;font-size:15px;cursor:pointer}
  .cla-tipo small{display:block;font-size:11px;font-weight:400;color:#9fb8d0;margin-top:4px}
  .cla-tipo[data-tipo="TEMPO"].scelto{border-color:#e0a800;background:#2a2000}
  .cla-tipo[data-tipo="PREZZO"].scelto{border-color:#a970ff;background:#1e1235}
  .cla-genere{display:inline-block;padding:1px 6px;border-radius:4px;font-size:10px;font-weight:800}
  .cla-genere.TEMPO{background:#3d2a00;color:#ffc94d}.cla-genere.PREZZO{background:#2a1a48;color:#c9a5ff}
  .cla-annulla{background:#33475e;flex:1}.cla-ok{background:#1a9e5c;flex:2}.cla-ok.rosso{background:#c0392b}`;
  document.head.appendChild(st);
})();
function claChiudi(){ document.querySelectorAll('.cla-overlay').forEach(e => e.remove()); }
function claFinestra(html){
  claChiudi();
  const o = document.createElement('div');
  o.className = 'cla-overlay';
  o.innerHTML = html;
  o.addEventListener('click', e => { if(e.target === o) claChiudi(); });
  document.body.appendChild(o);
  const primo = o.querySelector('textarea');
  if(primo) setTimeout(() => primo.focus(), 50);
  return o;
}
document.addEventListener('keydown', e => { if(e.key === 'Escape') claChiudi(); });
const claNome = () => { try{ return localStorage.getItem('cla_nome') || 'Angelo'; }catch(e){ return 'Angelo'; } };
const claSalvaNome = n => { try{ localStorage.setItem('cla_nome', n); }catch(e){} };

// Angelo segnala un'anomalia su un codice: di TEMPO o di PREZZO
function claSegnala(info){
  claFinestra(`<div class="cla-box rossa">
    <div class="cla-tit">⚠️ Segnala anomalia</div>
    <div class="cla-sub"><b>${claEsc(info.codice)}</b> ${claEsc(info.descr)}</div>
    <label class="cla-lab">Tipo di anomalia *</label>
    <div class="cla-tipi">
      <button type="button" class="cla-tipo" data-tipo="TEMPO" onclick="claScegliTipo(this)">⏱ TEMPO
        <small>problema di produzione: tempi, fasi, pezzo — la vedono plant manager e operai nel LIVE</small></button>
      <button type="button" class="cla-tipo" data-tipo="PREZZO" onclick="claScegliTipo(this)">💶 PREZZO
        <small>tempi già ottimizzati: si parla solo col cliente — NON compare nel LIVE</small></button>
    </div>
    <label class="cla-lab">Descrizione dell'anomalia *</label>
    <textarea id="cla-descr" placeholder="es. tempi della fase di saldatura da rivedere / prezzo non più remunerativo…"></textarea>
    <label class="cla-lab">Segnalata da</label>
    <input id="cla-chi" value="${claEsc(claNome())}">
    <div class="cla-err" id="cla-err"></div>
    <div class="cla-azioni"><button class="cla-annulla" onclick="claChiudi()">Annulla</button>
      <button class="cla-ok rosso" id="cla-conferma">⚠️ Segnala</button></div></div>`);
  document.getElementById('cla-conferma').onclick = async () => {
    const scelto = document.querySelector('.cla-tipo.scelto');
    const descrizione = document.getElementById('cla-descr').value.trim();
    const chi = document.getElementById('cla-chi').value.trim() || 'Angelo';
    if(!scelto){ document.getElementById('cla-err').textContent = 'Scegli il tipo: TEMPO o PREZZO.'; return; }
    if(!descrizione){ document.getElementById('cla-err').textContent = "Descrivi l'anomalia."; return; }
    const d = await claPost('/conto-lavoro/api/anomalie-angelo', {articolo_id: info.articolo_id, ordine_id: info.ordine_id,
                            tipo: scelto.dataset.tipo, descrizione, segnalata_da: chi});
    if(!d || !d.ok){ document.getElementById('cla-err').textContent = (d && d.error) || 'Errore di rete'; return; }
    claSalvaNome(chi);
    claChiudi();
    if(typeof claDopoModifica === 'function') claDopoModifica();
  };
}
function claScegliTipo(b){
  document.querySelectorAll('.cla-tipo').forEach(x => x.classList.toggle('scelto', x === b));
}

// "È stato risolto" con nota — vale per tutte e due le fonti
function claRisolvi(chiave){
  const a = CLA.aperte.find(x => x.chiave === chiave);
  if(!a) return;
  claFinestra(`<div class="cla-box verde">
    <div class="cla-tit">✅ Anomalia risolta</div>
    <div class="cla-cit">“${claEsc(a.descrizione)}”</div>
    <div class="cla-sub"><span class="cla-genere ${a.genere}">${CLA_GENERI[a.genere] || ''}</span> ${a.fonte === 'OPERAIO' ? '👷' : '🧑‍💼'} ${claEsc(a.chi)} · ${claEsc(a.codici.join(', '))} · ${claEsc(claData(a.quando))}</div>
    <label class="cla-lab">Nota: come è stata risolta *</label>
    <textarea id="cla-nota" placeholder="es. ripresi i tempi, aggiunta la fase di sbavatura…"></textarea>
    <label class="cla-lab">Risolta da</label>
    <input id="cla-chi" value="${claEsc(claNome())}">
    <div class="cla-err" id="cla-err"></div>
    <div class="cla-azioni"><button class="cla-annulla" onclick="claChiudi()">Annulla</button>
      <button class="cla-ok" id="cla-conferma">✅ Conferma: è stato risolto</button></div></div>`);
  document.getElementById('cla-conferma').onclick = async () => {
    const nota = document.getElementById('cla-nota').value.trim();
    const chi = document.getElementById('cla-chi').value.trim() || 'Angelo';
    if(!nota){ document.getElementById('cla-err').textContent = 'Scrivi una nota su come è stata risolta.'; return; }
    let d;
    if(a.tipo === 'mwt'){
      d = await claPost('/conto-lavoro/api/anomalie-risolte', {mw_id: CLA_OFFSET_TEMPI + a.id, nota, risolta_da: chi, operaio: a.chi,
            codice_interno: a.codice_interno, motivo: a.descrizione, segnalata_il: a.quando});
      if(d && d.ok) claPost('/api/masterwork/anomalie-tempi/segna-lette', {ids: [a.id]});
    } else if(a.tipo === 'mw'){
      d = await claPost('/conto-lavoro/api/anomalie-risolte', {mw_id: a.id, nota, risolta_da: chi, operaio: a.chi,
            codice_interno: a.codice_interno, motivo: a.descrizione, segnalata_il: a.quando});
      if(d && d.ok) claPost('/api/masterwork/anomalie/segna-lette', {ids: [a.id]});
    } else {
      d = await claPost(`/conto-lavoro/api/anomalie-angelo/${a.id}/risolvi`, {nota, risolta_da: chi});
    }
    if(!d || !d.ok){ document.getElementById('cla-err').textContent = (d && d.error) || 'Errore di rete'; return; }
    claSalvaNome(chi);
    CLA.aperte = CLA.aperte.filter(x => x.chiave !== chiave);
    Object.keys(CLA.perCodice).forEach(c => { CLA.perCodice[c] = CLA.perCodice[c].filter(x => x.chiave !== chiave);
                                             if(!CLA.perCodice[c].length) delete CLA.perCodice[c]; });
    claChiudi();
    if(typeof claDopoModifica === 'function') claDopoModifica();
  };
}

// 🗑 Elimina un'anomalia inserita per errore — solo Angelo, con PIN (Mauri, 05/12/2026)
function claElimina(chiave){
  const a = CLA.aperte.find(x => x.chiave === chiave);
  if(!a) return;
  claFinestra(`<div class="cla-box rossa">
    <div class="cla-tit">🗑 Elimina anomalia</div>
    <div class="cla-cit">“${claEsc(a.descrizione)}”</div>
    <div class="cla-sub"><span class="cla-genere ${a.genere}">${CLA_GENERI[a.genere] || ''}</span> ${a.fonte === 'OPERAIO' ? '👷' : '🧑‍💼'} ${claEsc(a.chi)} · ${claEsc(a.codici.join(', '))} · ${claEsc(claData(a.quando))}</div>
    <div class="cla-sub">Solo se è stata <b>inserita per errore</b>: sparisce dalle aperte e dalle risolte. Serve il PIN di Angelo.</div>
    <label class="cla-lab">PIN di Angelo *</label>
    <input id="cla-pin" type="password" inputmode="numeric" autocomplete="off" placeholder="PIN">
    <div class="cla-err" id="cla-err"></div>
    <div class="cla-azioni"><button class="cla-annulla" onclick="claChiudi()">Annulla</button>
      <button class="cla-ok rosso" id="cla-conferma">🗑 Elimina</button></div></div>`);
  const campo = document.getElementById('cla-pin');
  setTimeout(() => campo.focus(), 50);
  const conferma = async () => {
    const pin = campo.value.trim();
    if(!pin){ document.getElementById('cla-err').textContent = 'Inserisci il PIN di Angelo.'; return; }
    let d;
    if(a.tipo === 'mwt' || a.tipo === 'mw'){
      const mw_id = a.tipo === 'mwt' ? CLA_OFFSET_TEMPI + a.id : a.id;
      d = await claPost('/conto-lavoro/api/anomalie-risolte/elimina', {mw_id, pin, operaio: a.chi,
            codice_interno: a.codice_interno, motivo: a.descrizione, segnalata_il: a.quando});
      if(d && d.ok) claPost(a.tipo === 'mwt' ? '/api/masterwork/anomalie-tempi/segna-lette' : '/api/masterwork/anomalie/segna-lette', {ids: [a.id]});
    } else {
      d = await claPost(`/conto-lavoro/api/anomalie-angelo/${a.id}/elimina`, {pin});
    }
    if(!d || !d.ok){ document.getElementById('cla-err').textContent = (d && d.error) || 'Errore di rete'; campo.select(); return; }
    CLA.aperte = CLA.aperte.filter(x => x.chiave !== chiave);
    Object.keys(CLA.perCodice).forEach(c => { CLA.perCodice[c] = CLA.perCodice[c].filter(x => x.chiave !== chiave);
                                             if(!CLA.perCodice[c].length) delete CLA.perCodice[c]; });
    claChiudi();
    if(typeof claDopoModifica === 'function') claDopoModifica();
  };
  document.getElementById('cla-conferma').onclick = conferma;
  campo.addEventListener('keydown', e => { if(e.key === 'Enter') conferma(); });
}
