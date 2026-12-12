/* Vector operations: explicit write target, pattern search, exact JSON metadata.
 * Drafts stay in memory only. Transport retries retain the native operation key. */
window.FissionVectors=(()=>{
  'use strict';
  const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const drafts=new Map(),listeners=new Set();let sequence=0,pending=false;
  const integer=(value,label)=>{if(!/^\d+$/.test(String(value)))throw Error(label+' doit être un entier positif.');const n=Number(value);if(!Number.isSafeInteger(n)||n>=4294967295)throw Error(label+' dépasse la capacité des IDs.');return n;};
  function objectWith(raw, additions){
    const value=raw.trim()||'{}';
    const parsed=JSON.parse(value); // Validate only: keep the original spelling, including int64.
    if(!parsed||Array.isArray(parsed)||typeof parsed!=='object')throw Error('Les métadonnées doivent être un objet JSON.');
    const pairs=[];
    for(const [key,item] of additions){if(item==='')continue;if(!key.trim())throw Error('Renseignez le nom du champ.');if(Object.prototype.hasOwnProperty.call(parsed,key)||pairs.some(p=>p[0]===key))throw Error('Le champ '+key+' est déjà présent. Modifiez le JSON ou le champ guidé.');pairs.push([key,item]);}
    return value.slice(0,-1)+(Object.keys(parsed).length&&pairs.length?',':'')+pairs.map(([k,v])=>JSON.stringify(k)+':'+JSON.stringify(v)).join(',')+'}';
  }
  function filters(raw,fields){
    const additions=[];
    if(fields.category)additions.push([fields.categoryField,fields.category]);
    const date={};if(fields.since)date.gte=fields.since;if(fields.until)date.lt=fields.until;
    // Date bounds use explicit ISO-8601 offsets; no browser timezone conversion.
    if(Object.keys(date).length)additions.push([fields.dateField,date]);
    return objectWith(raw,additions);
  }
  function matches(name,pattern){return new RegExp('^'+pattern.split('*').map(part=>part.split('?').map(piece=>piece.replace(/[.*+?^${}()|[\]\\]/g,'\\$&')).join('.')).join('.*')+'$').test(name);}
  function mount(options){
    const {root,api}=options;let indexes=options.indexes||[],disposed=false,busy=pending;
    let selected=options.initialIndex?.id||indexes.find(e=>e.state==='loaded')?.id||indexes[0]?.id||'';
    const key='fv-'+(++sequence),$=name=>root.querySelector('[data-fv="'+name+'"]');
    const draft=id=>{if(!drafts.has(id))drafts.set(id,{vector:'',document:'{}',id:'',operation:'insert',token:null,fingerprint:null,requiresReplacement:false});return drafts.get(id);};
    let current=draft(selected);
    const entry=()=>indexes.find(e=>e.id===selected);
    const field=(name,label,placeholder='',type='text')=>`<label class="form-group"><span>${label}</span><input data-fv="${name}" type="${type}" placeholder="${placeholder}"></label>`;
    root.innerHTML=`<section class="fw-workspace fv-workspace" id="${key}"><div class="page-heading"><div><p class="eyebrow">VECTOR WORKSPACE</p><h1>Rechercher. Écrire. Vérifier.</h1><p class="subtitle">Des vecteurs, leurs catégories et leurs dates, dans le moteur que vous avez choisi.</p></div><button class="button secondary" data-fv="catalog">Gérer les index ↗</button></div>
      <div class="fv-scope panel"><label class="form-group"><span>Index pour les écritures et l’inspection</span><select data-fv="index"></select></label><div data-fv="contract" class="fv-contract" aria-live="polite"></div></div>
      <div data-fv="error" class="banner" role="alert" hidden></div>
      <div class="fv-grid"><section class="panel"><div class="panel-head"><h2>Recherche vectorielle</h2><span class="badge unloaded">INDEX OU PATTERN</span></div><form data-fv="search-form" class="panel-body">
      ${field('pattern','Index à interroger','articles-*')}<label class="form-group"><span>Vecteur de requête · JSON</span><textarea data-fv="query" class="fv-vector" placeholder="[0.12, -0.04, …]" required></textarea><small>Utilisez le modèle d’embedding des index sélectionnés.</small></label>
      <div class="form-row">${field('category-field','Champ catégorie','category')}${field('category','Catégorie','Toutes')}</div>
      <div class="form-row">${field('date-field','Champ date','published_at')}${field('top','Résultats','10','number')}</div>
      <div class="form-row">${field('since','À partir de · inclus','2026-01-01T00:00:00Z')}${field('until','Jusqu’au · exclu','2027-01-01T00:00:00Z')}</div>
      <details class="fv-advanced"><summary>Filtres et budgets avancés</summary><label class="form-group"><span>Filtres supplémentaires · JSON</span><textarea data-fv="where">{}</textarea></label><div class="form-row">${field('probes','Cellules explorées · Fission','12288','number')}${field('rerank','Candidats rerankés · Fission','400','number')}</div></details>
      <div class="actions"><button class="button primary" data-fv="search" type="submit">⌕ Rechercher</button><button class="button secondary" data-fv="use-vector" type="button">Utiliser le vecteur de l’éditeur</button></div></form></section>
      <section class="panel"><div class="panel-head"><h2>Éditeur de vecteurs</h2><span class="badge unloaded">UN INDEX CIBLÉ</span></div><form data-fv="write-form" class="panel-body"><div class="form-row"><label class="form-group"><span>Opération</span><select data-fv="operation"><option value="insert">Insérer</option><option value="update">Modifier / remplacer</option><option value="delete">Supprimer</option></select></label>${field('id','ID du document','Attribué par Fission','number')}</div><div class="actions fv-fetch"><button class="button secondary" data-fv="fetch" type="button">Charger le document</button><button class="button text" data-fv="clear" type="button">Nouveau document</button></div>
      <div data-fv="editor"><label class="form-group"><span>Vecteur · JSON</span><textarea data-fv="vector" class="fv-vector" placeholder="[0.12, -0.04, …]"></textarea></label><div class="form-row">${field('write-category','Catégorie · facultatif','science')}${field('write-date','Date · facultatif','2026-12-06T12:00:00Z')}</div><label class="form-group"><span>Métadonnées complètes · JSON</span><textarea data-fv="document" class="fv-metadata">{}</textarea><small>Les champs guidés utilisent les noms catégorie/date à gauche. Une modification remplace toutes les métadonnées.</small></label></div>
      <div data-fv="delete-confirm" class="fv-delete" hidden><p data-fv="delete-target"></p><label class="form-group"><span>Retapez l’ID pour confirmer la suppression</span><input data-fv="confirmation" inputmode="numeric" autocomplete="off"></label></div>
      <p data-fv="write-note" class="fv-note"></p><div class="actions"><button class="button primary" data-fv="write" type="submit">Insérer</button><button class="button secondary" data-fv="publish" type="button" hidden>Publier les modifications</button></div></form><div data-fv="receipt" class="fv-receipt" role="status" aria-live="polite"></div></section></div>
      <section class="panel fv-results" data-fv="results"><div class="explorer-empty"><div class="empty-icon">⌕</div><h3>Les résultats apparaîtront ici.</h3><p>Chaque résultat conserve son index et son identifiant.</p></div></section></section>`;
    $('catalog').onclick=()=>options.onNavigate?.('indexes');
    function error(message){if(disposed)return;$('error').hidden=!message;$('error').textContent=message||'';}
    function stash(){current.vector=$('vector').value;current.document=$('document').value;current.id=$('id').value;current.operation=$('operation').value;}
    function restore(){current=draft(selected);for(const n of ['vector','document','id','operation'])$(n).value=current[n];$('confirmation').value='';$('write-category').value='';$('write-date').value='';update();}
    function update(){
      const e=entry(),mapped=e?.engine==='collection',ready=e?.state==='loaded',op=$('operation').value;
      $('contract').innerHTML=e?`<b>${esc(e.name)}</b><span>${esc(e.dim??'—')} dimensions · ${esc(mapped?'Collection mapped':'Fission live')} · ${esc(e.state==='loaded'?'chargé':'à charger dans le catalogue')}</span><span>${mapped?'Accepté puis publié : les recherches voient la version publiée.':'Écritures visibles dans cette vue après acceptation durable.'}</span>`:'Ajoutez puis chargez un index pour commencer.';
      $('id').required=mapped||op!=='insert';$('id').disabled=busy||(!mapped&&op==='insert');
      $('id').placeholder=mapped?'ID stable requis':op==='insert'?'ID attribué automatiquement':'ID existant';
      $('editor').hidden=op==='delete';$('delete-confirm').hidden=op!=='delete';
      $('delete-target').textContent='Supprimer le document #'+($('id').value||'…')+' de '+(e?.name||'cet index')+' ?';
      $('confirmation').required=op==='delete';$('vector').required=op!=='delete';
      $('write').textContent=op==='delete'?'Supprimer ce document':op==='update'?'Enregistrer le remplacement':mapped?'Insérer / remplacer':'Insérer le vecteur';
      $('write-note').textContent=mapped?'Un même ID remplace le document existant. La publication rend la mutation visible.':op==='delete'?'La suppression retire le document des recherches ; l’ID n’est pas réutilisé.':op==='insert'?'Fission attribue un ID. Le même reçu de transport est réutilisé après une erreur pour éviter une double insertion.':'L’ID est conservé. Un ID supprimé ne peut pas être réactivé par une modification.';
      $('write').disabled=busy||!ready;$('fetch').disabled=busy||!ready;$('publish').hidden=!mapped;$('publish').disabled=busy||!ready;
      const targets=indexes.filter(row=>matches(row.name,$('pattern').value||'*'));const budgets=targets.length>0&&targets.every(row=>row.engine!=='collection');
      $('probes').disabled=busy||!budgets;$('rerank').disabled=busy||!budgets;
    }
    function lock(value){busy=value;root.querySelectorAll('input,textarea,select,button').forEach(el=>el.disabled=value);update();}
    function optionsList(){const previous=selected;$('index').innerHTML=indexes.map(e=>`<option value="${esc(e.id)}">${esc(e.name)}${e.state==='loaded'?'':' · non chargé'}</option>`).join('');selected=indexes.some(e=>e.id===previous)?previous:indexes[0]?.id||'';$('index').value=selected;}
    optionsList();restore();$('pattern').value=options.initialPattern||entry()?.name||'*';$('category-field').value='category';$('date-field').value='published_at';$('top').value='10';$('probes').value='12288';$('rerank').value='400';
    $('index').onchange=()=>{stash();selected=$('index').value;restore();error(null);$('receipt').textContent='';};
    $('pattern').oninput=update;
    $('operation').onchange=()=>{current.token=null;current.fingerprint=null;update();};$('id').oninput=update;
    $('clear').onclick=()=>{current.vector='';current.document='{}';current.id='';current.operation='insert';current.token=null;current.requiresReplacement=false;restore();$('receipt').textContent='';error(null);};
    $('use-vector').onclick=()=>{$('query').value=$('vector').value;$('query').focus();};
    const onPending=()=>{if(!disposed)lock(pending);};listeners.add(onPending);onPending();
    async function perform(fn){if(pending)return;error(null);pending=true;listeners.forEach(notify=>notify());try{await fn();}catch(e){error(e.message||String(e));}finally{pending=false;listeners.forEach(notify=>notify());}}
    async function fetchDocument(id,indexId=selected){
      const row=await api(`/api/indexes/${indexId}/documents/${id}?vector=full`);if(disposed)return;
      if(indexId!==selected){stash();selected=indexId;optionsList();restore();}
      $('id').value=String(row.id);$('vector').value=JSON.stringify(row.vector);$('document').value=row.document_json||'';current.requiresReplacement=!row.editable_document;$('operation').value='update';$('write-category').value='';$('write-date').value='';current.token=null;
      if(!row.editable_document)error(row.edit_note||'Fournissez les métadonnées complètes avant de remplacer ce document.');
      stash();update();$('vector').focus();
    }
    $('fetch').onclick=()=>perform(()=>fetchDocument(integer($('id').value,'ID')));
    $('write-form').onsubmit=event=>{event?.preventDefault();return perform(async()=>{
      const e=entry();if(!e||e.state!=='loaded')throw Error('Chargez un index cible.');
      const op=$('operation').value,mapped=e.engine==='collection';let body={},route;
      if(op==='delete'){
        const id=integer($('id').value,'ID');if($('confirmation').value!==String(id))throw Error('La confirmation doit être exactement l’ID ciblé.');
        route='delete';body={doc_id:id};
      }else{
        const raw=$('vector').value.trim(),v=JSON.parse(raw);if(!Array.isArray(v)||v.length!==e.dim||v.some(x=>typeof x!=='number'||!Number.isFinite(x))||!v.some(x=>x!==0))throw Error(`Le vecteur doit contenir ${e.dim} nombres finis et être non nul.`);
        if(current.requiresReplacement&&!$('document').value.trim())throw Error('Fournissez les métadonnées complètes pour remplacer ce document.');
        const document=objectWith($('document').value,[[$('category-field').value,$('write-category').value],[$('date-field').value,$('write-date').value]]);
        if(mapped){route='upsert';body={doc_id:integer($('id').value,'ID'),vector_json:raw,document_json:document};}
        else if(op==='update'){route='update';body={doc_id:integer($('id').value,'ID'),vector_json:raw,document_json:document};}
        else{route='insert';body={vectors:[v],metadata_json:'['+document+']'};}
      }
      const fingerprint=JSON.stringify([e.id,route,body]);if(current.fingerprint!==fingerprint){current.token=crypto.randomUUID();current.fingerprint=fingerprint;}
      if(mapped)body.operation_id=current.token;else if(route==='insert')body.idempotency_keys=[current.token];
      const receipt=await api(`/api/indexes/${e.id}/${route}`,body);if(disposed)return;
      current.token=null;current.fingerprint=null;current.requiresReplacement=false;
      $('receipt').innerHTML=`<b>${receipt.visible===true?'Accepté et visible dans cette vue':'Accepté · publication requise'}</b><pre>${esc(JSON.stringify(receipt,null,2))}</pre>`;
      if(receipt.ids?.length){$('id').value=String(receipt.ids[0]);$('operation').value='update';}
      $('confirmation').value='';stash();options.notify?.('Mutation acceptée par le moteur.');
    });};
    $('publish').onclick=()=>perform(async()=>{const r=await api(`/api/indexes/${selected}/flush`,{});if(disposed)return;$('receipt').innerHTML='<b>Publication demandée</b><p>Attendez la fin du travail dans le catalogue avant de vérifier la recherche.</p><pre>'+esc(JSON.stringify(r,null,2))+'</pre>';});
    $('search-form').onsubmit=event=>{event?.preventDefault();return perform(async()=>{
      const e=entry(),body={pattern:$('pattern').value||'*',mode:'vector',vector_json:$('query').value,top_k:integer($('top').value,'Top K'),where_json:filters($('where').value,{categoryField:$('category-field').value,category:$('category').value,dateField:$('date-field').value,since:$('since').value,until:$('until').value})};
      const targets=indexes.filter(row=>matches(row.name,body.pattern));if(targets.length&&targets.every(row=>row.engine!=='collection')){body.nprobe=integer($('probes').value,'Cellules');body.rerank=integer($('rerank').value,'Reranking');}
      const result=await api('/api/search',body);if(disposed)return;
      const ms=result.wall_ms??result.total_ms??result.stats?.total_ms;
      $('results').innerHTML=`<div class="panel-head"><h2>${(result.hits||[]).length} résultats</h2><span>${ms==null?'':Number(ms).toLocaleString('fr-FR',{maximumFractionDigits:2})+' ms'}</span></div><div class="table-scroll"><table><thead><tr><th>Index</th><th>ID</th><th>Similarité cosine</th><th></th></tr></thead><tbody>${(result.hits||[]).map((h,i)=>`<tr><td>${esc(h.index??h.index_id)}</td><td class="mono">${esc(h.id)}</td><td class="mono">${Number(h.score).toLocaleString('fr-FR',{maximumFractionDigits:6})}</td><td><button type="button" class="button text" data-fv-hit="${i}">Ouvrir ↗</button></td></tr>`).join('')||'<tr><td colspan="4">Aucun résultat pour cette sélection.</td></tr>'}</tbody></table></div><p class="fv-note">Latence interactive avec le cache disponible. Aucun embedding n’est calculé par la console.</p><details class="fv-advanced"><summary>Réponse et statistiques</summary><pre>${esc(JSON.stringify(result,null,2))}</pre></details>`;
      root.querySelectorAll('[data-fv-hit]').forEach(button=>button.onclick=()=>perform(()=>{const h=result.hits[Number(button.dataset.fvHit)];return fetchDocument(h.id,h.index_id);}));
    });};
    function updateIndexes(rows){if(disposed)return;stash();const previous=selected;indexes=rows;optionsList();if(previous!==selected){restore();$('receipt').textContent='';}update();}
    return {dispose(){stash();disposed=true;listeners.delete(onPending);},updateIndexes,refresh:async()=>{const r=await api('/api/indexes');updateIndexes(r.indexes);}};
  }
  return {mount,objectWith,filters};
})();
