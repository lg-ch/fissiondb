/* Persistent query workspace and read-only mapping inspection. No native work
 * or JSON parameter coercion happens in the browser. Hosts own routing/API auth. */
window.FissionWorkspace = (() => {
  'use strict';
  const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const fmt = value => value == null ? '—' : Number(value).toLocaleString('fr-FR', {maximumFractionDigits: 3});
  const scoreLabel = mode => ({vector:'Similarité cosine',text:'Score BM25',hybrid:'Score RRF'}[mode] || 'Score');
  const typeLabels = {text:'Texte',keyword:'Mot-clé',boolean:'Booléen',int64:'Entier 64 bits',float64:'Décimal 64 bits',timestamp:'Date / heure'};
  const draft = {query:null,parameters:'{}',pattern:'*',busy:false,result:null,resultQuery:null,error:null,hint:null,listeners:new Set()};
  const mappingDraft = {pattern:'*'};
  let instance = 0;
  const broadcast = () => [...draft.listeners].forEach(listener => listener());
  const patternFor = entry => String(entry?.name || '*').replace(/[\x00-\x1f/\\[\]]/g, '?');
  const stateLabel = row => ({loaded:'Chargé',unloaded:'Sur disque',loading:'Chargement',creating:'Création',error:'Indisponible',flushing:row.engine==='collection'?'Publication en cours':'Fission en cours',packing:'Réorganisation',unloading:'Déchargement'}[row.state] || row.state || 'État inconnu');

  function validateOptions(options) {
    if (!options?.root || typeof options.root.querySelector !== 'function' || typeof options.api !== 'function') {
      throw new TypeError('FissionWorkspace needs root and api');
    }
  }

  function navigate(options, route, parameters={}) {
    if (typeof options.onNavigate === 'function') return options.onNavigate(route, parameters);
    const query = new URLSearchParams();
    if (parameters.pattern) query.set('pattern', parameters.pattern);
    if (parameters.indexId) query.set('index', parameters.indexId);
    if (parameters.docId != null) query.set('doc', String(parameters.docId));
    // Query text, embeddings and metadata must never be put in a URL.
    window.location.hash = route + (query.size ? '?' + query : '');
  }

  async function copy(text, element, options) {
    try {
      if (!navigator.clipboard?.writeText) throw new Error('Clipboard unavailable');
      await navigator.clipboard.writeText(text);
      options.notify?.('Copié dans le presse-papiers.');
    } catch (_) {
      element?.focus(); element?.select();
      options.notify?.('Texte sélectionné : utilisez Ctrl+C ou ⌘C.');
    }
  }

  function example(mode, pattern) {
    const clause = mode === 'text' ? 'TEXT(text=:q)' : mode === 'hybrid' ? 'HYBRID(text=:q, vector=:v)' : 'VECTOR(vector=:v)';
    const parameters = mode === 'text' ? '{"q": ""}' : mode === 'hybrid' ? '{"q": "", "v": []}' : '{"v": []}';
    return {query:`FROM ${JSON.stringify(pattern)}\nSEARCH ${clause}\nLIMIT 10`,parameters};
  }

  // Keep decimal spellings intact while converting Discover chips to DSL.
  // This checks syntax only; typed validation remains the server's job.
  function chipClause(chip) {
    if (!chip || typeof chip.field!=='string' || !/^[A-Za-z_][A-Za-z0-9_-]{0,127}$/.test(chip.field)) throw new Error('Champ de filtre invalide.');
    if(typeof chip.value_json!=='string')throw new Error('Le filtre doit conserver sa valeur JSON brute.');
    const value=chip.value_json.trim();
    const scalar='(?:"(?:[^"\\\\\\x00-\\x1f]|\\\\(?:["\\\\/bfnrt]|u[0-9a-fA-F]{4}))*"|-?(?:0|[1-9]\\d*)(?:\\.\\d+)?(?:[eE][+-]?\\d+)?|true|false)';
    if(chip.op==='exists') {
      if(value!=='true')throw new Error('EXISTS attend true.');
      return `EXISTS(${chip.field})`;
    }
    if(chip.op==='in') {
      if(!new RegExp('^\\[\\s*(?:'+scalar+'(?:\\s*,\\s*'+scalar+')*)?\\s*\\]$').test(value))throw new Error('IN attend une liste JSON de valeurs simples.');
      return `${chip.field} IN (${value.slice(1,-1)})`;
    }
    const op={eq:'=',gt:'>',gte:'>=',lt:'<',lte:'<='}[chip.op];
    if(!op||!new RegExp('^'+scalar+'$').test(value))throw new Error('Valeur de filtre JSON invalide.');
    return `${chip.field} ${op} ${value}`;
  }

  function mountConsole(options) {
    validateOptions(options);
    const {root,api} = options;
    const indexes = Array.isArray(options.indexes) ? options.indexes : [];
    const selected = typeof options.initialIndex === 'object' ? options.initialIndex : indexes.find(row => row.id === options.initialIndex || row.name === options.initialIndex);
    const key = 'fw-console-' + (++instance);
    let disposed = false;
    {
      const fresh=draft.query==null;
      const previousPattern=draft.pattern;
      if (options.initialPattern != null) draft.pattern = String(options.initialPattern);
      else if (selected) draft.pattern = patternFor(selected);
      if (options.initialQuery != null) draft.query = String(options.initialQuery);
      else if (fresh) draft.query = example('vector',draft.pattern).query;
      else if(previousPattern!==draft.pattern) draft.query=draft.query.replace(/^\s*FROM\s+(?:"(?:\\.|[^"\\])*"|'(?:''|[^'])*')/i,'FROM '+JSON.stringify(draft.pattern));
      if (options.initialParameters != null) {
        if (typeof options.initialParameters !== 'string') throw new TypeError('initialParameters must be raw JSON text');
        draft.parameters = options.initialParameters;
      } else if (fresh) draft.parameters = example('vector',draft.pattern).parameters;
      if(options.initialQuery!=null||fresh)draft.hint=null;
      if(options.initialQuery==null&&(options.initialFilter!=null||options.initialFilters!=null)) {
        try {
          const clauses=[];
          const raw=String(options.initialFilter||'').trim().replace(/^WHERE\s+/i,'');
          if(raw)clauses.push(raw);
          if(options.initialFilters!=null&&!Array.isArray(options.initialFilters))throw new Error('Les filtres doivent être une liste.');
          for(const chip of options.initialFilters||[])clauses.push(chipClause(chip));
          draft.query=`FROM ${JSON.stringify(draft.pattern)}\nSEARCH TEXT(text=:_search_text)${clauses.length?'\nWHERE '+clauses.join('\n  AND '):''}\nLIMIT 10`;
          if(options.initialParameters==null||/^\s*\{\s*\}\s*$/.test(options.initialParameters))draft.parameters='{"_search_text": ""}';
          draft.hint='Filtres repris de Discover. Renseignez le paramètre "_search_text" dans le JSON (ajoutez-le s’il est absent). Vos paramètres existants sont conservés tels quels. TEXT nécessite un champ texte déclaré ; adaptez le mode pour un index historique.';
          draft.error=null;
        } catch(error) {draft.query='';draft.error='Filtres non transférés : '+(error.message||String(error));}
      }
    }
    if (draft.query == null) {const first=example('vector',draft.pattern);draft.query=first.query;draft.parameters=first.parameters;}
    root.innerHTML = `<section class="fw-workspace">
      <div class="page-heading"><div><p class="eyebrow">REQUÊTES</p><h1>Console</h1><p class="subtitle">Une requête, vos index et des résultats réels.</p></div><div class="actions"><button class="button secondary" type="button" data-fw="discover">Parcourir dans Discover</button><button class="button secondary" type="button" data-fw="mappings">Voir les mappings</button></div></div>
      <div class="fw-console-layout"><section class="panel fw-query-panel"><form data-fw="form">
        <div class="fw-editor-toolbar"><label for="${key}-pattern">Pattern de départ</label><input id="${key}-pattern" data-fw="pattern" value="${esc(draft.pattern)}" placeholder="articles-*" autocomplete="off"><button class="button secondary" data-fw="from" type="button">Insérer FROM</button></div>
        <div class="fw-mode-row" role="group" aria-label="Exemples de recherche"><span>Exemples</span>${['vector','text','hybrid'].map(mode=>`<button type="button" class="button secondary" data-fw-example="${mode}">${{vector:'Vectorielle',text:'BM25',hybrid:'Hybride'}[mode]}</button>`).join('')}</div>
        <label class="fw-editor-label" for="${key}-query">Requête FissionDB</label><textarea id="${key}-query" data-fw="query" class="fw-code fw-query-code" spellcheck="false" required aria-describedby="${key}-help"></textarea>
        <label class="fw-editor-label" for="${key}-parameters">Paramètres JSON</label><textarea id="${key}-parameters" data-fw="parameters" class="fw-code fw-parameters-code" spellcheck="false" required aria-describedby="${key}-precision"></textarea>
        <p class="fw-editor-help" id="${key}-precision">Le JSON est envoyé tel quel. Les dates avec fuseau et les entiers 64 bits conservent leur précision.</p>
        <p class="fw-editor-help fw-draft-hint" data-fw="hint" role="status"${draft.hint?'':' hidden'}>${esc(draft.hint)}</p>
        <div class="fw-run-row"><button class="button primary" type="submit" data-fw="run">Exécuter</button><span class="fw-shortcut">Ctrl / ⌘ + Entrée</span><span data-fw="status" role="status" aria-live="polite"></span></div>
      </form></section><aside class="fw-query-aside"><section class="panel"><div class="panel-head"><h2>Avant d’exécuter</h2></div><div class="panel-body"><p id="${key}-help">Les index sélectionnés doivent être chargés. VECTOR et HYBRID demandent un vecteur du modèle déclaré ; aucun embedding n’est généré ici.</p><p>Les index historiques restent vectoriels : leur modèle et leurs types ne sont pas déclarés par un mapping.</p><dl class="fw-mini-list"><div><dt>VECTOR</dt><dd>Similarité cosine après reranking.</dd></div><div><dt>TEXT</dt><dd>Score BM25 avec statistiques communes pour les index sélectionnés.</dd></div><div><dt>HYBRID</dt><dd>Fusion RRF des rangs ; le score n’est pas un pourcentage.</dd></div></dl></div></section>
        <section class="panel fw-reference"><div class="panel-head"><h2>Filtres typés</h2></div><div class="panel-body"><pre class="fw-snippet">WHERE category = :category
  AND published_at &gt;= :since</pre><p>Adaptez les champs à vos mappings. Exemple de date : <code>2026-01-01T00:00:00Z</code>. Opérateurs : AND, IN, EXISTS, =, &lt;, &lt;=, &gt;, &gt;=.</p></div></section>
      </aside></div>
      <div class="banner fw-inline-error" data-fw="error" role="alert" hidden></div>
      <section class="panel fw-response" data-fw="response" aria-live="polite"></section>
    </section>`;
    const get = name => root.querySelector(`[data-fw="${name}"]`);
    get('query').value = draft.query;
    get('parameters').value = draft.parameters;
    const remember = () => {draft.query=get('query').value;draft.parameters=get('parameters').value;draft.pattern=get('pattern').value;};
    const route = (name, extra={}) => {remember();navigate(options,name,{pattern:draft.pattern,...extra});};
    get('query').oninput=remember;get('parameters').oninput=remember;get('pattern').oninput=remember;
    get('discover').onclick=()=>route('discover');get('mappings').onclick=()=>route('mappings');
    get('from').onclick=()=>{
      const from='FROM '+JSON.stringify(get('pattern').value||'*');
      const query=get('query').value;
      get('query').value=/^\s*FROM\s+(?:"(?:\\.|[^"\\])*"|'(?:''|[^'])*')/i.test(query)
        ? query.replace(/^\s*FROM\s+(?:"(?:\\.|[^"\\])*"|'(?:''|[^'])*')/i,from) : from+'\n'+query;
      remember();get('query').focus();
    };
    root.querySelectorAll('[data-fw-example]').forEach(button=>button.onclick=()=>{
      const next=example(button.dataset.fwExample,get('pattern').value||'*');
      get('query').value=next.query;get('parameters').value=next.parameters;draft.hint=null;get('hint').hidden=true;remember();get('parameters').focus();
    });

    function renderResponse() {
      if (disposed) return;
      get('run').disabled=draft.busy;
      get('form').setAttribute('aria-busy',String(draft.busy));
      get('status').innerHTML=draft.busy?'<span class="spinner" aria-hidden="true"></span> Recherche en cours…':'';
      get('error').hidden=!draft.error;get('error').textContent=draft.error||'';
      const result=draft.result;
      if (!result) {
        get('response').innerHTML='<div class="fw-response-empty"><span aria-hidden="true">⌕</span><h2>La réponse apparaîtra ici</h2><p>Écrivez votre requête et ses paramètres, puis exécutez-la.</p></div>';
        return;
      }
      const hits=Array.isArray(result.hits)?result.hits:[];
      get('response').innerHTML=`<div class="fw-response-heading"><div><h2>${fmt(hits.length)} résultat${hits.length===1?'':'s'}</h2><p>Dernière exécution réussie · ${esc(scoreLabel(result.mode||result.stats?.mode))} · ${fmt(result.wall_ms??result.total_ms??result.stats?.total_ms)} ms</p></div><button class="button secondary" type="button" data-fw="copy-result">Copier le JSON affiché</button></div>
        <div class="table-scroll"><table class="fw-hits"><thead><tr><th>Index</th><th>Document</th><th>${esc(scoreLabel(result.mode||result.stats?.mode))}</th><th><span class="fw-visually-hidden">Ouvrir</span></th></tr></thead><tbody>${hits.map((hit,i)=>`<tr><td>${esc(hit.index??hit.collection??hit.index_id??'—')}</td><td class="mono">${esc(hit.id??hit.doc_id)}</td><td class="mono">${esc(hit.score)}</td><td><button class="button text" type="button" data-fw-hit="${i}">Discover →</button></td></tr>`).join('')||'<tr><td colspan="4" class="no-data">Aucun résultat pour cette requête et ces filtres.</td></tr>'}</tbody></table></div>
        <details class="fw-json-details"><summary>Requête exécutée</summary><pre class="fw-executed-query">${esc(draft.resultQuery)}</pre></details>
        <details class="fw-json-details"><summary>Réponse JSON et statistiques</summary><p>Les grands entiers sont affichés comme chaînes décimales exactes ; ce panneau ne réécrit pas vos paramètres.</p><textarea class="fw-code fw-json-output" data-fw="json" aria-label="Réponse JSON" readonly spellcheck="false"></textarea></details>`;
      get('json').value=JSON.stringify(result,null,2);
      get('copy-result').onclick=()=>copy(get('json').value,get('json'),options);
      root.querySelectorAll('[data-fw-hit]').forEach(button=>button.onclick=()=>{
        const hit=hits[Number(button.dataset.fwHit)];
        route('discover',{indexId:hit.index_id,pattern:hit.index??draft.pattern,docId:hit.id??hit.doc_id});
      });
    }
    async function run(event) {
      event?.preventDefault();
      if (draft.busy || disposed) return;
      remember();
      if (!draft.query.trim()) {draft.error='Saisissez une requête.';broadcast();return;}
      draft.busy=true;draft.error=null;broadcast();
      const request={query:draft.query,parameters_json:draft.parameters};
      try {draft.result=await api('/api/query',request);draft.resultQuery=request.query;}
      catch (error) {draft.error=error.message||String(error);}
      finally {draft.busy=false;broadcast();}
    }
    get('form').onsubmit=run;
    const shortcut=event=>{if((event.ctrlKey||event.metaKey)&&event.key==='Enter'){event.preventDefault();run();}};
    root.addEventListener('keydown',shortcut);
    draft.listeners.add(renderResponse);renderResponse();
    return {dispose(){if(disposed)return;remember();disposed=true;draft.listeners.delete(renderResponse);root.removeEventListener('keydown',shortcut);}};
  }

  function fieldsOf(mapping) {
    return Object.entries(mapping?.fields||{}).map(([name,value])=>({name,...(typeof value==='string'?{type:value}:value)}));
  }

  function encodingDescription(row) {
    if (!row.encoding_verified || !row.encoding) return '<p class="fw-notice">Format vectoriel non vérifié. Aucune déduction à partir de la dimension.</p>';
    const labels={dimensions:'Dimension',transform_dim:'Transformation',prefix_bits:'Préfixe',total_bits:'Résidu total',quantization_bits:'Bits par coordonnée',format_version:'Version du format',documents:'Vecteurs de base',cells:'Cellules'};
    return `<dl class="fw-encoding">${Object.entries(row.encoding).filter(([,value])=>value!==null&&typeof value!=='object').map(([name,value])=>`<div><dt>${esc(labels[name]||name)}</dt><dd>${esc(value)}</dd></div>`).join('')}</dl><p class="fw-notice">Format vérifié dans l’en-tête ; cette lecture ne charge pas le corpus.</p>`;
  }

  function mountMappings(options) {
    validateOptions(options);
    const {root,api}=options;
    const key='fw-mappings-'+(++instance);
    let disposed=false,sequence=0,current=null;
    if(options.initialPattern!=null)mappingDraft.pattern=String(options.initialPattern);
    else if(options.initialIndex){const selected=typeof options.initialIndex==='object'?options.initialIndex:(options.indexes||[]).find(row=>row.id===options.initialIndex||row.name===options.initialIndex);if(selected)mappingDraft.pattern=patternFor(selected);}
    root.innerHTML=`<section class="fw-workspace"><div class="page-heading"><div><p class="eyebrow">SCHÉMAS</p><h1>Mappings</h1><p class="subtitle">Les champs et contrats réellement déclarés par vos index.</p></div><div class="actions"><button class="button secondary" type="button" data-fw="console">Ouvrir la console</button><button class="button secondary" type="button" data-fw="discover">Discover</button></div></div>
      <form class="fw-mapping-filter panel" data-fw="form"><label for="${key}-pattern">Pattern des index</label><input id="${key}-pattern" data-fw="pattern" value="${esc(mappingDraft.pattern)}" placeholder="articles-*" autocomplete="off"><button class="button primary" type="submit">Afficher les mappings</button><span data-fw="status" role="status" aria-live="polite"></span></form>
      <div class="banner fw-inline-error" role="alert" data-fw="error" hidden></div><div data-fw="results"></div>
    </section>`;
    const get=name=>root.querySelector(`[data-fw="${name}"]`);
    const route=name=>navigate(options,name,{pattern:get('pattern').value||'*'});
    get('console').onclick=()=>route('console');get('discover').onclick=()=>route('discover');

    function render(result) {
      const indexes=Array.isArray(result.indexes)?result.indexes:[];
      const fields=Array.isArray(result.fields)?result.fields:[];
      const mapped=indexes.filter(row=>row.mapping);
      const contracts=new Set(mapped.map(row=>{const v=row.mapping.vector||{};return JSON.stringify([v.dimensions,v.model,v.metric]);}));
      const comparable=indexes.length>0&&mapped.length===indexes.length&&contracts.size===1;
      const contractLabel=!indexes.length?'Aucun index':mapped.length!==indexes.length?'Contrats incomplets':comparable?'Contrat vectoriel identique':'Contrats vectoriels différents';
      get('results').innerHTML=`<div class="fw-mapping-summary"><div><span>Index sélectionnés</span><strong>${fmt(indexes.length)}</strong></div><div><span>Mappings déclarés</span><strong>${fmt(mapped.length)}</strong></div><div><span>Champs observés</span><strong>${fmt(fields.length)}</strong></div><div><span>Comparaison vectorielle</span><strong class="fw-contract-label">${esc(contractLabel)}</strong></div></div>
        <p class="fw-notice">La compatibilité des champs ne garantit pas celle des embeddings. La recherche vérifie aussi le modèle, la dimension, les champs texte et l’état chargé des index.</p>
        ${fields.length?`<section class="panel fw-field-panel"><div class="panel-head"><h2>Champs de la sélection</h2></div><div class="table-scroll"><table><thead><tr><th>Champ</th><th>Type</th><th>Présent dans</th><th>Compatibilité</th></tr></thead><tbody>${fields.map(field=>`<tr><td class="mono">${esc(field.name)}</td><td>${esc(field.type?typeLabels[field.type]||field.type:(field.types||[]).join(' / '))}</td><td>${fmt(field.indexes?.length||0)} / ${fmt(indexes.length)}</td><td><span class="badge ${field.compatible?'':'unloaded'}">${field.compatible?'Identique partout':'Absent ou différent'}</span></td></tr>`).join('')}</tbody></table></div></section>`:''}
        <div class="fw-mapping-cards">${indexes.map((row,i)=>{
          const mapping=row.mapping;
          const declared=fieldsOf(mapping);
          return `<article class="panel fw-mapping-card"><div class="fw-card-heading"><div><h2>${esc(row.name)}</h2><p>${esc(stateLabel(row))} · ${esc(mapping?'Collection avec mapping':'Index historique')}</p></div><button class="button secondary" type="button" data-fw-inspect="${i}">Discover →</button></div>
            <dl class="fw-vector-contract"><div><dt>Dimension</dt><dd>${fmt(row.dimensions??mapping?.vector?.dimensions)}</dd></div><div><dt>Modèle</dt><dd>${esc(row.model??mapping?.vector?.model??'Inconnu · non déclaré')}</dd></div><div><dt>Métrique</dt><dd>${esc(mapping?.vector?.metric??'Non déclarée')}</dd></div></dl>
            ${mapping?`<div class="table-scroll"><table><thead><tr><th>Champ</th><th>Type</th><th>Obligatoire</th><th>Valeurs</th></tr></thead><tbody>${declared.map(field=>`<tr><td class="mono">${esc(field.name)}</td><td>${esc(typeLabels[field.type]||field.type)}</td><td>${field.required?'Oui':'Non'}</td><td>${field.multi?'Multiples':'Scalaire'}</td></tr>`).join('')||'<tr><td colspan="4" class="no-data">Aucun champ de document déclaré.</td></tr>'}</tbody></table></div><details class="fw-json-details"><summary>Mapping JSON</summary><button class="button secondary fw-copy-mapping" type="button" data-fw-copy="${i}">Copier le mapping</button><textarea class="fw-code fw-json-output" data-fw-mapping-json="${i}" aria-label="Mapping JSON de ${esc(row.name)}" readonly spellcheck="false"></textarea></details>`:'<div class="fw-legacy-notice"><b>Aucun mapping typé</b><p>Les tags historiques ne prouvent ni le type d’origine ni le modèle d’embedding. Cette vue ne crée pas de schéma et ne convertit pas l’index.</p></div>'}
            <details class="fw-json-details fw-format"><summary>Format vectoriel ${row.encoding_verified?'vérifié':'non vérifié'}</summary>${encodingDescription(row)}</details>
          </article>`;
        }).join('')||'<section class="panel fw-response-empty"><h2>Aucun index correspondant</h2><p>Modifiez le pattern ou ajoutez une collection au catalogue.</p></section>'}</div>`;
      root.querySelectorAll('[data-fw-mapping-json]').forEach(element=>{element.value=JSON.stringify(indexes[Number(element.dataset.fwMappingJson)].mapping,null,2);});
      root.querySelectorAll('[data-fw-copy]').forEach(button=>button.onclick=()=>{const i=Number(button.dataset.fwCopy);const element=root.querySelector(`[data-fw-mapping-json="${i}"]`);copy(element.value,element,options);});
      root.querySelectorAll('[data-fw-inspect]').forEach(button=>button.onclick=()=>{const row=indexes[Number(button.dataset.fwInspect)];navigate(options,'discover',{indexId:row.id,pattern:patternFor(row)});});
    }
    async function load(event) {
      event?.preventDefault();
      if(disposed)return;
      mappingDraft.pattern=get('pattern').value||'*';
      const own=++sequence;
      get('form').setAttribute('aria-busy','true');get('error').hidden=true;
      get('status').innerHTML='<span class="spinner" aria-hidden="true"></span> Lecture des mappings…';
      try {
        const result=await api('/api/mappings?pattern='+encodeURIComponent(mappingDraft.pattern));
        if(disposed||own!==sequence)return;
        current=result;render(current);
      } catch(error) {
        if(disposed||own!==sequence)return;
        get('error').textContent=error.message||String(error);get('error').hidden=false;
        // Do not present an earlier selection as though it matched this pattern.
        get('results').innerHTML='';
      } finally {
        if(!disposed&&own===sequence){get('form').setAttribute('aria-busy','false');get('status').textContent='';}
      }
    }
    get('form').onsubmit=load;load();
    return {refresh:()=>load(),dispose(){disposed=true;sequence++;mappingDraft.pattern=get('pattern').value||'*';}};
  }

  return {mountConsole,mountMappings};
})();
