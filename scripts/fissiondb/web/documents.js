/* Cell-independent document browsing: a bounded native page, never a client-side
 * download of the entire corpus. Original text is shown only if it was stored. */
window.FissionDocuments=(()=>{
  const stores=new Map();
  let generation=0;
  let cleanup=()=>{};
  const $=selector=>document.querySelector(selector);
  const escape=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const fmt=value=>Number(value).toLocaleString('fr-FR');
  function store(id){if(!stores.has(id))stores.set(id,{cursor:0,history:[],limit:50,where:'',selected:[],fields:[],page:null,selectedID:null});return stores.get(id);}
  function render(entry){
    cleanup();cleanup=()=>{};
    const s=store(entry.id);
    if(entry.state!=='loaded')return '<section class="panel empty-state"><div class="empty-icon document-empty">▤</div><h2>Parcourir les documents</h2><p>Chargez cet index pour consulter ses éléments et leurs métadonnées.<br>Le catalogue seul ne charge pas le journal en mémoire.</p></section>';
    return `<div class="documents-title"><div><h2>Documents</h2><p class="subtitle">Explorez les éléments et leurs métadonnées, sans lire tous les vecteurs.</p></div><span class="badge">LECTURE LIVE</span></div>
      <form class="document-query" id="document-filter-form"><span class="document-filter-icon">⌕</span><input id="document-filter" aria-label="Filtre JSON des documents" value="${escape(s.where)}" placeholder='Filtrer les métadonnées · {"topic":"science"}' autocomplete="off"><button class="button secondary" id="document-clear" type="button">Effacer</button><button class="button primary" type="submit">Appliquer</button></form>
      <div class="document-controls"><form id="document-jump-form"><label>À partir de l’ID <input id="document-start" aria-label="Premier ID de document" type="number" min="0" step="1" value="${s.cursor}" required></label><button class="button secondary" type="submit">Aller</button></form><label>Par page <select id="document-limit" aria-label="Documents par page">${[25,50,100,200].map(n=>`<option ${s.limit===n?'selected':''}>${n}</option>`).join('')}</select></label></div>
      <div id="document-error" class="banner" role="alert" hidden></div><div class="documents-layout"><aside class="panel document-fields"><div class="document-fields-head"><h3>Champs disponibles</h3><small>Observés dans les pages lues</small></div><input id="document-field-search" aria-label="Rechercher un champ" placeholder="⌕ Rechercher un champ"><div id="document-field-list"></div></aside><section class="panel document-results"><div id="document-summary" class="document-summary"><span class="spinner"></span> Lecture des documents…</div><div id="document-table" class="table-scroll"></div><div id="document-pagination" class="table-foot"></div></section></div>
      <p class="subtle-note">${entry.engine==='collection'?'Métadonnées typées selon le mapping ; dates en microsecondes UTC. Les grands entiers sont affichés comme chaînes décimales exactes.':'Valeurs reconstruites depuis les tags natifs : le type JSON d’origine n’est pas conservé.'} Un vecteur sans métadonnées reste affiché. Pagination par ID croissant ; les pages ne constituent pas un snapshot transactionnel.</p>
      <div id="document-drawer-backdrop" class="document-drawer-backdrop" hidden><section class="document-drawer" role="dialog" aria-modal="true" aria-labelledby="document-drawer-title"><div class="document-drawer-header"><div><p class="eyebrow">DOCUMENT INSPECTOR</p><h2 id="document-drawer-title"></h2></div><button id="document-drawer-close" class="icon-button" aria-label="Fermer le document">×</button></div><div id="document-drawer-content"></div></section></div>`;
  }
  function bind(entry,helpers){
    if(entry.state!=='loaded')return;
    const s=store(entry.id),own=++generation;
    let requesting=false;
    const err=message=>{if(!$('#document-error'))return;$('#document-error').hidden=!message;$('#document-error').textContent=message||'';};
    const active=()=>own===generation&&Boolean($('#document-table'))&&location.hash.includes(entry.id);
    function fields(){
      const search=($('#document-field-search')?.value||'').toLowerCase();
      $('#document-field-list').innerHTML=s.fields.filter(f=>f.toLowerCase().includes(search)).map(f=>`<label class="document-field"><input type="checkbox" data-field="${escape(f)}" ${s.selected.includes(f)?'checked':''}><span class="document-field-symbol">T</span><span title="${escape(f)}">${escape(f)}</span></label>`).join('')||'<p class="document-field-empty">Aucun champ sur ces pages.</p>';
      document.querySelectorAll('[data-field]').forEach(input=>input.onchange=()=>{
        if(input.checked){if(s.selected.length>=8){input.checked=false;helpers.toast('Affichez au maximum 8 champs à la fois.');return;}s.selected.push(input.dataset.field);}
        else s.selected=s.selected.filter(f=>f!==input.dataset.field);
        table();
      });
    }
    function cell(value){
      if(value===undefined)return '<span class="muted">—</span>';
      const text=Array.isArray(value)?JSON.stringify(value):String(value);
      return `<span class="document-cell-text" title="${escape(text)}">${escape(text)}</span>`;
    }
    function table(){
      if(!active()||!s.page)return;
      const p=s.page;
      $('#document-summary').innerHTML=`<span><b>${fmt(p.total)}</b> document${p.total>1?'s':''} correspondant${p.total>1?'s':''}</span><span>${fmt(p.rows.length)} affichés · ${p.elapsed_ms.toLocaleString('fr-FR',{maximumFractionDigits:2})} ms</span>`;
      $('#document-table').innerHTML=`<table class="documents-table"><thead><tr><th></th><th>ID document</th>${s.selected.map(f=>`<th title="${escape(f)}"><span class="document-field-symbol">T</span> ${escape(f)}</th>`).join('')}<th>${s.selected.length?'Métadonnées restantes':'Métadonnées'}</th></tr></thead><tbody>${p.rows.map(row=>{
        const extra=Object.entries(row.metadata).filter(([field])=>!s.selected.includes(field));
        return `<tr data-document="${row.id}" tabindex="0" aria-label="Inspecter le document ${row.id}" aria-haspopup="dialog"><td class="document-expand">›</td><td class="mono document-id">#${row.id}</td>${s.selected.map(f=>`<td>${cell(Object.prototype.hasOwnProperty.call(row.metadata,f)?row.metadata[f]:undefined)}</td>`).join('')}<td class="document-source">${extra.length?extra.map(([f,v])=>`<span><b>${escape(f)}</b>: ${escape(Array.isArray(v)?JSON.stringify(v):v)}</span>`).join(' '):'<span class="muted">'+(Object.keys(row.metadata).length?'—':'Aucune métadonnée enregistrée')+'</span>'}</td></tr>`;
      }).join('')||`<tr><td colspan="${s.selected.length+3}"><div class="empty-state"><h3>Aucun document correspondant</h3><p>Modifiez le filtre ou revenez à l’ID 0.</p></div></td></tr>`}</tbody></table>`;
      $('#document-pagination').innerHTML=`<span>${p.rows.length?`IDs ${fmt(p.rows[0].id)}–${fmt(p.rows.at(-1).id)}`:'Aucun ID'} · Ordre croissant</span><div class="pagination"><button id="documents-prev" aria-label="Documents précédents" ${s.history.length?'':'disabled'}>‹</button><button id="documents-next" aria-label="Documents suivants" ${p.has_more?'':'disabled'}>›</button></div>`;
      $('#documents-prev').onclick=()=>{s.cursor=s.history.pop()??0;load();};
      $('#documents-next').onclick=()=>{s.history.push(s.cursor);s.cursor=p.next_cursor;load();};
      document.querySelectorAll('[data-document]').forEach(row=>{row.onclick=()=>inspect(Number(row.dataset.document));row.onkeydown=event=>{if(event.key==='Enter')inspect(Number(row.dataset.document));};});
    }
    async function load(){
      if(requesting)return;
      let where;
      try{where=s.where.trim()?JSON.parse(s.where):undefined;if(where!=null&&(Array.isArray(where)||typeof where!=='object'))throw Error('Utilisez un objet JSON de filtres, par exemple {"topic":"science"}.');}
      catch(e){err(e.message);return;}
      requesting=true;err(null);
      document.querySelectorAll('#document-filter-form input,#document-filter-form button,#document-jump-form input,#document-jump-form button,#document-limit,.document-results .pagination button').forEach(el=>el.disabled=true);
      if($('#document-summary'))$('#document-summary').innerHTML='<span class="spinner"></span> Lecture des documents…';
      try{
        const page=await helpers.api(`/api/indexes/${entry.id}/documents`,{start_id:s.cursor,limit:s.limit,where_json:s.where.trim()||undefined});
        if(!active())return;
        s.page=page;
        const oldFields=s.fields.length;s.fields=[...new Set([...s.fields,...page.fields])].sort().slice(0,200);
        if(!oldFields&&!s.selected.length)s.selected=s.fields.slice(0,4);
        $('#document-start').value=s.cursor;
        fields();table();
      }catch(e){if(active()){err(e.message);$('#document-summary').textContent='Lecture impossible';$('#document-table').innerHTML='';}}
      finally{requesting=false;if(active())document.querySelectorAll('#document-filter-form input,#document-filter-form button,#document-jump-form input,#document-jump-form button,#document-limit').forEach(el=>el.disabled=false);}
    }
    async function inspect(id){
      s.selectedID=id;s.lastSelected=id;
      const backdrop=$('#document-drawer-backdrop'),content=$('#document-drawer-content');
      backdrop.hidden=false;$('#document-drawer-title').textContent=`Document #${id}`;content.innerHTML='<p class="skeleton">Lecture du document…</p>';
      $('#document-drawer-close').focus();
      try{
        const row=await helpers.api(`/api/indexes/${entry.id}/documents/${id}`);
        if(!active()||s.selectedID!==id)return;
        content.innerHTML=`<div class="document-detail-meta"><span>ID</span><b class="mono">${row.id}</b><span>Dimensions</span><b class="mono">${row.dimension}</b></div><h3>Métadonnées</h3><div class="document-property-list">${Object.entries(row.metadata).map(([field,value])=>`<div><b>${escape(field)}</b><span>${escape(Array.isArray(value)?JSON.stringify(value):value)}</span></div>`).join('')||'<p class="subtle-note">Aucune métadonnée enregistrée pour cet élément.</p>'}</div><details open><summary>JSON du document</summary><pre>${escape(JSON.stringify({id:row.id,text:row.text,metadata:row.metadata},null,2))}</pre></details><details><summary>Tags natifs · représentation stockée</summary><pre>${escape(JSON.stringify(row.raw_tags,null,2))}</pre></details><details><summary>Aperçu du vecteur · ${Math.min(16,row.dimension)} / ${row.dimension} dimensions</summary><pre>${escape(JSON.stringify(row.vector_preview,null,2))}</pre></details><p class="subtle-note">${row.typed_metadata?'Texte enregistré et métadonnées typées du snapshot publié.':'Les valeurs ci-dessus sont les chaînes encodées par le moteur historique.'}</p>`;
      }catch(e){if(active())content.innerHTML=`<p class="inline-error">${escape(e.message)}</p>`;}
    }
    function close(){s.selectedID=null;$('#document-drawer-backdrop').hidden=true;document.querySelector(`[data-document="${s.lastSelected??''}"]`)?.focus();}
    $('#document-drawer-close').onclick=close;
    $('#document-drawer-backdrop').onclick=e=>{if(e.target.id==='document-drawer-backdrop')close();};
    const onKey=e=>{if(!active()){document.removeEventListener('keydown',onKey);return;}if(e.key==='Escape')close();if(e.key==='Tab'&&!$('#document-drawer-backdrop').hidden){const controls=[...document.querySelectorAll('.document-drawer button,.document-drawer summary')];const first=controls[0],last=controls.at(-1);if(e.shiftKey&&document.activeElement===first){e.preventDefault();last.focus();}else if(!e.shiftKey&&document.activeElement===last){e.preventDefault();first.focus();}}};
    document.addEventListener('keydown',onKey);cleanup=()=>document.removeEventListener('keydown',onKey);
    $('#document-filter-form').onsubmit=e=>{e.preventDefault();s.where=$('#document-filter').value;s.cursor=0;s.history=[];load();};
    $('#document-clear').onclick=()=>{s.where='';$('#document-filter').value='';s.cursor=0;s.history=[];load();};
    $('#document-jump-form').onsubmit=e=>{e.preventDefault();s.cursor=Number($('#document-start').value);s.history=[];load();};
    $('#document-limit').onchange=()=>{s.limit=Number($('#document-limit').value);s.cursor=0;s.history=[];load();};
    $('#document-field-search').oninput=fields;
    fields();load();
  }
  return {render,bind};
})();
