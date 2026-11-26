/* Bounded document browsing. Exact filter literals travel as raw JSON strings;
 * no document count, facet or index load is inferred by the browser. */
(function (global) {
  'use strict';
  const escape = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const own = (object, key) => Object.prototype.hasOwnProperty.call(object || {}, key);
  const labels = {eq:'est égal à', in:'est parmi', gt:'est supérieur à', gte:'est au moins', lt:'est inférieur à', lte:'est au plus', exists:'est présent'};
  const symbols = {keyword:'T', text:'¶', timestamp:'◷', int64:'#', float64:'#', boolean:'◐'};
  const systemFields = [{name:'_index',type:'system',label:'Index'}, {name:'_id',type:'system',label:'Identifiant'}, {name:'text',type:'system',label:'Texte enregistré'}];

  function operators(field, legacy = false) {
    if (!field || field.compatible === false || field.missing_indexes?.length) return [];
    if (legacy) return ['eq','in','exists'];
    if (['keyword','boolean'].includes(field.type)) return ['eq','in','exists'];
    if (['int64','float64','timestamp'].includes(field.type)) return ['eq','gt','gte','lt','lte','exists'];
    return [];
  }

  function filterLiteral(type, op, input, advanced = false) {
    const raw = String(input).trim();
    if (op === 'exists') {
      if (raw !== 'true') throw Error('Seule la présence du champ est prise en charge.');
      return 'true';
    }
    if (advanced) {
      if (!raw) throw Error('Saisissez une valeur JSON.');
      JSON.parse(raw); // Syntax check only: return the untouched literal below.
      return raw;
    }
    if (type === 'boolean' && op !== 'in') {
      if (!['true','false'].includes(raw)) throw Error('Choisissez vrai ou faux.');
      return raw;
    }
    if (op === 'in') {
      const values = String(input).split(/\r?\n/).filter(value => value.length);
      if (!values.length) throw Error('Saisissez au moins une valeur, une par ligne.');
      if (type === 'boolean') {
        if (values.some(value => !['true','false'].includes(value.trim()))) throw Error('Utilisez true ou false, une valeur par ligne.');
        return '[' + values.map(value => value.trim()).join(',') + ']';
      }
      return JSON.stringify(values);
    }
    if (type === 'int64' || type === 'timestamp' && /^-?\d+$/.test(raw)) {
      if (!/^-?(?:0|[1-9]\d*)$/.test(raw)) throw Error('Saisissez un entier décimal, sans séparateur.');
      const integer = BigInt(raw);
      if (integer < -(1n << 63n) || integer > (1n << 63n)-1n) throw Error('Cet entier dépasse les limites int64.');
      return raw;
    }
    if (type === 'float64') {
      if (!/^-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?$/.test(raw) || !Number.isFinite(Number(raw))) throw Error('Saisissez un nombre fini avec un point décimal.');
      return raw;
    }
    if (type === 'timestamp') {
      if (!raw) throw Error('Saisissez une date ISO 8601 avec son fuseau horaire.');
      return JSON.stringify(raw); // Do not pass through Date: microseconds matter.
    }
    return JSON.stringify(String(input));
  }

  function exactValue(row, field) {
    const typed = row.typed_metadata && typeof row.typed_metadata === 'object' ? row.typed_metadata[field] : null;
    const literal = typeof typed?.value_json === 'string' ? typed.value_json : row.filter_values?.[field];
    if (typeof literal !== 'string') return null;
    return {value_json:literal, display:typed?.display ?? literal, type:typed?.type};
  }

  function editorValue(type, op, literal) {
    if (op === 'exists') return {value:literal, advanced:false};
    if (literal.startsWith('"')) {
      try { return {value:JSON.parse(literal),advanced:false}; } catch (_) { /* show raw editor */ }
    }
    if (op === 'in') {
      try {
        const values = JSON.parse(literal);
        if (Array.isArray(values) && values.every(value => typeof value === 'string' && !value.includes('\n'))) return {value:values.join('\n'),advanced:false};
        if (type === 'boolean' && Array.isArray(values) && values.every(value => typeof value === 'boolean')) return {value:values.join('\n'),advanced:false};
      } catch (_) { /* show raw editor */ }
      return {value:literal,advanced:true};
    }
    return {value:literal,advanced:!['int64','float64','timestamp','boolean'].includes(type)};
  }

  function mount(options) {
    const {root, api, notify = () => {}} = options;
    if (!root || typeof api !== 'function') throw Error('Discover needs a root element and API helper.');
    let indexes = Array.isArray(options.indexes) ? options.indexes : options.indexes?.indexes || [];
    const initial = typeof options.initialIndex === 'object' ? options.initialIndex : indexes.find(index => index.id === options.initialIndex);
    const state = {pattern:options.initialPattern || initial?.name || options.initialIndex || '*', fields:[], selected:[],
      columns:['_index','_id','text'], filters:[], page:null, cursor:null, history:[], limit:50,
      fieldSearch:'', filter:'', parameters:'{}', scope:null, busy:false, initializedColumns:false};
    let disposed = false, requestId = 0, inspectorId = 0, timer = null, loading = new Set(), lastFocus = null;
    let initialDocument = options.initialDocId == null ? null : String(options.initialDocId);
    const $ = selector => root.querySelector(selector);
    const $$ = selector => [...root.querySelectorAll(selector)];
    const active = () => !disposed && root.contains($('.fd-discover'));
    const legacy = () => state.selected.length === 1 && state.selected[0].engine === 'legacy';
    const field = name => state.fields.find(item => item.name === name);
    const error = message => { if (!active()) return; $('[data-role="error"]').hidden = !message; $('[data-role="error"]').textContent = message || ''; };
    const format = value => typeof value === 'number' ? value.toLocaleString('fr-FR',{maximumFractionDigits:2}) : String(value ?? '—');

    root.innerHTML = `<section class="fd-discover" aria-label="Exploration des documents">
      <div class="fd-heading"><div><p class="eyebrow">DOCUMENT WORKSPACE</p><h1>Discover</h1><p class="subtitle">Parcourez vos documents. Affinez la sélection avec leurs métadonnées.</p></div><div class="actions"><button class="button secondary" data-action="mappings">Mappings ↗</button><button class="button secondary" data-action="console">Ouvrir dans Console ↗</button></div></div>
      <form class="fd-query" data-role="query-form">
        <div class="fd-query-row"><label class="fd-index-label"><span>Index ou pattern</span><input data-role="pattern" aria-label="Index ou pattern" list="fd-index-suggestions" value="${escape(state.pattern)}" placeholder="articles-*" autocomplete="off" required><datalist id="fd-index-suggestions"></datalist></label>
        <label class="fd-filter-label"><span>Filtrer les documents <small>· WHERE</small></span><input data-role="filter" aria-label="Expression de filtre WHERE" placeholder='category = "news" AND published_at >= :since' autocomplete="off" spellcheck="false"></label><button class="button primary" data-role="apply" type="submit">Appliquer</button><button class="button secondary" data-action="refresh" type="button" aria-label="Actualiser les documents">↻</button></div>
        <details class="fd-parameters"><summary>Paramètres de la requête <span>facultatif</span></summary><label><span>Objet JSON · les nombres sont transmis sans conversion</span><textarea data-role="parameters" aria-label="Paramètres JSON de la requête" spellcheck="false">{}</textarea></label><p>Exemple : <code>{"since":"2026-01-01T00:00:00Z"}</code>. Le filtre accepte aussi des valeurs directement.</p></details>
      </form>
      <div class="fd-chip-row"><button class="button text" data-action="add-filter">＋ Ajouter un filtre</button><div data-role="chips" class="fd-chips" aria-label="Filtres actifs"></div><button class="fd-clear" data-action="clear" hidden>Tout effacer</button></div>
      <div data-role="index-status" class="fd-index-status"></div><div data-role="error" class="banner" role="alert" hidden></div>
      <div class="fd-layout"><aside class="panel fd-fields"><div class="fd-fields-heading"><h2>Champs</h2><span data-role="field-count"></span></div><label class="fd-field-search"><span class="fd-sr-only">Rechercher un champ</span><input data-role="field-search" placeholder="Rechercher un champ…" autocomplete="off"></label><div data-role="field-list" class="fd-field-list"></div><p class="fd-field-note" data-role="field-note">Types issus des mappings. Présence observée uniquement sur la page affichée.</p></aside>
      <section class="panel fd-results" aria-label="Documents"><div data-role="summary" class="fd-summary" role="status" aria-live="polite">Sélectionnez un index pour commencer.</div><div data-role="table" class="fd-table-scroll"></div><div class="fd-pagination"><label>Par page <select data-role="limit" aria-label="Documents par page">${[25,50,100,200].map(n => `<option ${n === 50 ? 'selected' : ''}>${n}</option>`).join('')}</select></label><span data-role="page-label"></span><div class="actions"><button class="button secondary" data-action="previous" disabled>← Précédente</button><button class="button secondary" data-action="next" disabled>Suivante →</button></div></div></section></div>
      <p data-role="scope" class="fd-scope">Pagination par index puis identifiant. La vue est renouvelée à chaque page ; aucun total global n’est calculé.</p>
      <dialog data-role="filter-dialog" class="fd-dialog" aria-labelledby="fd-filter-title"></dialog>
      <dialog data-role="inspector" class="fd-inspector" aria-labelledby="fd-inspector-title"></dialog>
    </section>`;

    function suggestions() {
      $('[id="fd-index-suggestions"]').innerHTML = indexes.map(index => `<option value="${escape(index.name)}">${escape(index.state === 'loaded' ? 'Chargé' : 'Sur disque')}</option>`).join('');
    }

    function status() {
      if (!active()) return;
      const selected = state.selected;
      $('[data-role="index-status"]').innerHTML = selected.map(index => {
        const pending = loading.has(index.id) || ['loading','creating','flushing','packing','unloading'].includes(index.state);
        return `<span class="fd-index-token"><span class="fd-status-dot ${index.state === 'loaded' ? 'is-loaded' : ''}"></span><b>${escape(index.name)}</b><span>${index.state === 'loaded' ? 'chargé' : pending ? 'chargement…' : 'sur disque'}</span>${index.state !== 'loaded' ? `<button data-load-index="${escape(index.id)}" ${pending ? 'disabled' : ''}>Charger</button>` : ''}</span>`;
      }).join('') || '<span>Aucun index ne correspond à ce pattern.</span>';
      if (legacy()) $('[data-role="index-status"]').insertAdjacentHTML('beforeend', '<span class="fd-legacy-note">Tags historiques : égalité et appartenance. <button data-action="old-documents">Ouvrir Documents ↗</button></span>');
      $('[data-role="filter"]').placeholder = legacy() ? 'category = "news"' : 'category = "news" AND published_at >= :since';
      const unavailable = selected.some(index => index.state !== 'loaded');
      if (!state.page && !state.busy) {
        $('[data-role="table"]').innerHTML = `<div class="fd-empty"><span>▤</span><h2>${unavailable ? 'Chargez les index sélectionnés' : 'Votre sélection de documents'}</h2><p>${unavailable ? 'Utilisez les boutons Charger ci-dessus, puis appliquez votre filtre.' : selected.length ? 'Appliquez un filtre ou parcourez les premiers documents.' : 'Choisissez un nom d’index ou un pattern, par exemple articles-*.'}</p></div>`;
      }
      $('[data-action="add-filter"]').disabled = !state.fields.some(item => operators(item,legacy()).length);
    }

    function renderFields() {
      $('[data-action="add-filter"]').disabled = !state.fields.some(item => operators(item,legacy()).length);
      $('[data-role="field-note"]').textContent = legacy()
        ? 'Tags observés ; types d’origine inconnus. Présence limitée à la page affichée.'
        : 'Types issus des mappings. Présence observée uniquement sur la page affichée.';
      const fields = [...systemFields, ...state.fields.filter(item => !systemFields.some(system => system.name === item.name))];
      $('[data-role="field-count"]').textContent = String(state.fields.length);
      const search = state.fieldSearch.toLocaleLowerCase();
      $('[data-role="field-list"]').innerHTML = fields.filter(item => (item.name + ' ' + (item.type || item.types?.join(' '))).toLocaleLowerCase().includes(search)).map(item => {
        const isSystem = item.type === 'system', isText = item.type === 'text';
        const count = (state.page?.rows || []).filter(row => own(row.metadata,item.name) || exactValue(row,item.name)).length;
        const unavailable = item.compatible === false ? 'Types différents entre les index' : item.missing_indexes?.length ? 'Champ absent de certains index' : item.type === 'text' ? 'Texte recherché dans Console' : 'Ajouter un filtre sur ce champ';
        return `<div class="fd-field"><label ${isText ? 'title="Le texte enregistré est affiché dans la colonne Texte ; les champs textuels ne sont pas exposés séparément."' : ''}><input type="checkbox" data-column="${escape(item.name)}" ${state.columns.includes(item.name) ? 'checked' : ''} ${isText ? 'disabled' : ''}><span class="fd-field-symbol">${escape(symbols[item.type] || '·')}</span><span class="fd-field-name" title="${escape(item.name)}">${escape(item.label || item.name)}<small>${escape(isSystem ? 'document' : item.type || item.types?.join(' / ') || 'type inconnu')}</small></span></label>${!isSystem ? `<span class="fd-field-presence" title="${isText ? 'Texte enregistré hors métadonnées ; recherchez-le dans Console.' : `Présent dans ${count} documents de cette page`}">${isText ? 'texte' : state.page ? count : '—'}</span><button data-add-field="${escape(item.name)}" aria-label="Filtrer ${escape(item.name)}" title="${escape(unavailable)}" ${operators(item,legacy()).length ? '' : 'disabled'}>＋</button>` : ''}</div>`;
      }).join('') || '<p class="fd-field-note">Aucun champ correspondant.</p>';
    }

    function chips() {
      $('[data-role="chips"]').innerHTML = (state.filter ? `<div class="fd-chip fd-dsl-chip"><button data-action="edit-expression" title="Modifier l’expression">WHERE ${escape(state.filter)}</button><button data-action="remove-expression" aria-label="Retirer l’expression WHERE">×</button></div>` : '') + state.filters.map((filter,index) => `<div class="fd-chip"><button data-edit-filter="${index}" title="Modifier ce filtre"><b>${escape(filter.field)}</b> ${escape(labels[filter.op] || filter.op)} <span>${escape(filter.display ?? filter.value_json)}</span></button><button data-remove-filter="${index}" aria-label="Supprimer le filtre sur ${escape(filter.field)}">×</button></div>`).join('');
      $('[data-action="clear"]').hidden = !state.filters.length && !state.filter;
    }

    function table() {
      if (!state.page) return;
      const rows = state.page.rows || [];
      $('[data-role="summary"]').innerHTML = `<span><b>${rows.length}</b> document${rows.length > 1 ? 's' : ''} affiché${rows.length > 1 ? 's' : ''}</span><span>${state.selected.length} index · ${format(state.page.wall_ms)} ms</span>`;
      $('[data-role="table"]').innerHTML = `<table class="fd-table"><thead><tr><th><span class="fd-sr-only">Inspecter</span></th>${state.columns.map(name => `<th scope="col">${escape(name === 'text' ? 'Texte' : name)}</th>`).join('')}</tr></thead><tbody>${rows.map((row,index) => `<tr><td><button class="fd-inspect-button" data-inspect="${index}" aria-label="Inspecter ${escape(row.index)} document ${escape(row.id)}">↗</button></td>${state.columns.map(name => {
        if (name === '_index') return `<td class="fd-index-cell">${escape(row.index)}</td>`;
        if (name === '_id') return `<td><button class="fd-id-button" data-inspect="${index}">${escape(row.id)}</button></td>`;
        if (name === 'text') return `<td class="fd-text-cell"><button data-inspect="${index}" title="Inspecter le texte complet">${escape(row.text || '—')}</button></td>`;
        const exact = exactValue(row,name), value = exact?.display ?? (own(row.metadata,name) ? row.metadata[name] : undefined);
        const shown = typeof value === 'object' && value !== null ? JSON.stringify(value) : value;
        if (shown === undefined) return '<td><span class="muted">—</span></td>';
        const clickable = exact && operators(field(name),legacy()).length;
        return `<td>${clickable ? `<button class="fd-value-button" data-value-row="${index}" data-value-field="${escape(name)}" title="Ajouter un filtre : ${escape(name)} = ${escape(shown)}">${escape(shown)}</button>` : `<span class="fd-cell-value" title="${escape(shown)}">${escape(shown)}</span>`}</td>`;
      }).join('')}</tr>`).join('') || `<tr><td colspan="${state.columns.length+1}"><div class="fd-empty"><span>⌕</span><h2>Aucun document sur cette page</h2><p>Modifiez vos filtres ou actualisez la sélection.</p></div></td></tr>`}</tbody></table>`;
      $('[data-role="page-label"]').textContent = `Page ${state.history.length + 1}`;
      $('[data-action="previous"]').disabled = state.busy || !state.history.length;
      $('[data-action="next"]').disabled = state.busy || state.page.next_cursor == null;
      $('[data-role="scope"]').textContent = 'Ordre : index, puis identifiant. Chaque page reflète un état publié ; la pagination n’est pas un snapshot global. Les nombres de présence des champs concernent uniquement cette page.';
    }

    function setBusy(value) {
      state.busy = value;
      $('[data-role="apply"]').disabled = value;
      $('[data-action="refresh"]').disabled = value;
      $('[data-role="limit"]').disabled = value;
      $('[data-action="previous"]').disabled = value || !state.history.length;
      $('[data-action="next"]').disabled = value || state.page?.next_cursor == null;
      $('[data-role="table"]').setAttribute('aria-busy',String(value));
    }

    async function mappings(token) {
      const data = await api('/api/mappings?pattern=' + encodeURIComponent(state.pattern));
      if (!active() || token !== requestId) return false;
      state.selected = data.indexes || [];
      state.fields = data.fields || [];
      state.scope = data.scope;
      if (!state.initializedColumns && state.fields.length) {
        state.columns.push(...state.fields.filter(item => item.type !== 'text' && !state.columns.includes(item.name)).slice(0,2).map(item => item.name));
        state.initializedColumns = true;
      }
      status(); renderFields(); return true;
    }

    async function load({reset = false, refreshMappings = false} = {}) {
      if (!active()) return;
      const token = ++requestId;
      if (reset) { state.cursor = null; state.history = []; }
      state.page = null; setBusy(true); error(null);
      $('[data-role="summary"]').innerHTML = '<span><i class="spinner"></i> Lecture des documents…</span>';
      $('[data-role="table"]').innerHTML = '<div class="fd-empty fd-loading">Lecture de la page demandée…</div>';
      try {
        if (refreshMappings && !await mappings(token)) return;
        if (!state.selected.length || state.selected.some(index => index.state !== 'loaded')) {
          $('[data-role="summary"]').textContent = 'Aucun document lu.';
          return;
        }
        const page = await api('/api/documents/query',{index_pattern:state.pattern,filter:state.filter,
          parameters_json:state.parameters || '{}',filters:state.filters.map(({field,op,value_json}) => ({field,op,value_json})),
          cursor:state.cursor,limit:state.limit});
        if (!active() || token !== requestId) return;
        state.page = page; state.fields = page.fields || state.fields;
        if (legacy() && !state.initializedColumns && page.rows?.length) {
          const observed = state.fields.filter(item => page.rows.some(row => own(row.metadata,item.name) || exactValue(row,item.name)));
          state.columns = ['_index','_id', ...(page.rows.some(row => row.text) ? ['text'] : [])];
          state.columns.push(...observed.filter(item => !state.columns.includes(item.name)).slice(0,2).map(item => item.name));
          state.initializedColumns = true;
        }
        renderFields(); table(); openInitialDocument();
      } catch (cause) {
        if (active() && token === requestId) {
          error(cause.message); $('[data-role="summary"]').textContent = 'La page n’a pas pu être lue.';
          $('[data-role="table"]').innerHTML = '<div class="fd-empty"><h2>Vérifiez la sélection et les filtres</h2><p>Si les index ont changé, utilisez Actualiser pour repartir de la première page.</p></div>';
        }
      } finally {
        if (active() && token === requestId) { setBusy(false); if (state.page) table(); else status(); }
      }
    }

    function apply() {
      const pattern = $('[data-role="pattern"]').value.trim() || '*';
      const changed = pattern !== state.pattern;
      state.pattern = pattern;
      state.filter = $('[data-role="filter"]').value.trim();
      state.parameters = $('[data-role="parameters"]').value || '{}';
      if (changed) { state.fields = []; state.selected = []; state.initializedColumns = false; state.columns = ['_index','_id','text']; }
      chips(); return load({reset:true,refreshMappings:true});
    }

    function closeDialog(dialog) {
      if (dialog.open) dialog.close();
      lastFocus?.isConnected && lastFocus.focus();
    }

    function editFilter(name, editing = -1) {
      const available = state.fields.filter(item => operators(item,legacy()).length);
      if (!available.length) { notify('Aucun champ filtrable commun dans cette sélection.'); return; }
      const current = editing >= 0 ? state.filters[editing] : null;
      const selected = available.find(item => item.name === (current?.field || name)) || available[0];
      const dialog = $('[data-role="filter-dialog"]');
      lastFocus = document.activeElement;
      dialog.innerHTML = `<form class="fd-filter-editor"><header><div><p class="eyebrow">AFFINER LA SÉLECTION</p><h2 id="fd-filter-title">${current ? 'Modifier le filtre' : 'Ajouter un filtre'}</h2></div><button type="button" class="icon-button" data-close-filter aria-label="Fermer le filtre">×</button></header><div class="fd-editor-body"><label class="fd-editor-label">Champ<select data-editor-field>${available.map(item => `<option value="${escape(item.name)}" ${item.name === selected.name ? 'selected' : ''}>${escape(item.name)} · ${escape(item.type || 'tag')}</option>`).join('')}</select></label><label class="fd-editor-label">Condition<select data-editor-op></select></label><div data-editor-value></div><label class="fd-advanced-toggle"><input type="checkbox" data-editor-advanced> Saisir une valeur JSON exacte</label><p class="fd-editor-help" data-editor-help></p><p class="fd-editor-error" data-editor-error role="alert" hidden></p></div><footer><button type="button" class="button secondary" data-close-filter>Annuler</button><button class="button primary" type="submit">${current ? 'Enregistrer' : 'Ajouter et appliquer'}</button></footer></form>`;
      const element = selector => dialog.querySelector(selector);
      let saved = current ? editorValue(selected.type,current.op,current.value_json) : {value:'',advanced:false};
      function valueInput(value = '') {
        const item = field(element('[data-editor-field]').value), op = element('[data-editor-op]').value;
        const advanced = element('[data-editor-advanced]').checked;
        const bool = !advanced && (op === 'exists' || item?.type === 'boolean' && op !== 'in');
        element('[data-editor-value]').innerHTML = `<label class="fd-editor-label">${op === 'exists' ? 'Présence du champ' : advanced ? 'Valeur JSON' : op === 'in' ? 'Valeurs · une par ligne' : 'Valeur'}${bool ? `<select data-editor-input><option value="true" ${value !== 'false' ? 'selected' : ''}>${op === 'exists' ? 'Présent' : 'Vrai'}</option>${op !== 'exists' ? `<option value="false" ${value === 'false' ? 'selected' : ''}>Faux</option>` : ''}</select>` : advanced || op === 'in' ? `<textarea data-editor-input rows="4" spellcheck="false">${escape(value)}</textarea>` : `<input data-editor-input type="text" value="${escape(value)}" autocomplete="off" ${item?.type === 'int64' || item?.type === 'float64' ? 'inputmode="decimal"' : ''} placeholder="${item?.type === 'timestamp' ? '2026-01-01T00:00:00.000001Z' : item?.type === 'int64' ? '9007199254740993' : 'Valeur à rechercher'}">`}</label>`;
        element('[data-editor-help]').textContent = advanced ? 'Le JSON est transmis tel quel. Les entiers int64 et dates ne passent pas par un nombre JavaScript.' : item?.type === 'timestamp' ? 'Date ISO 8601 avec fuseau (Z ou +02:00), ou entier en microsecondes UTC. Les fractions de seconde sont conservées.' : item?.type === 'int64' ? 'Entier décimal exact, sans espace ni séparateur.' : op === 'in' ? 'Chaque ligne représente une valeur distincte.' : 'La valeur est comparée selon le type déclaré dans le mapping.';
      }
      function conditions(preferred) {
        const ops = operators(field(element('[data-editor-field]').value),legacy());
        element('[data-editor-op]').innerHTML = ops.map(op => `<option value="${op}" ${op === preferred ? 'selected' : ''}>${labels[op]}</option>`).join('');
      }
      conditions(current?.op);
      element('[data-editor-advanced]').checked = saved.advanced;
      valueInput(saved.value);
      element('[data-editor-field]').onchange = () => { conditions(); element('[data-editor-advanced]').checked = false; valueInput(); };
      element('[data-editor-op]').onchange = () => { element('[data-editor-advanced]').checked = false; valueInput(); };
      element('[data-editor-advanced]').onchange = () => {
        const item = field(element('[data-editor-field]').value), op = element('[data-editor-op]').value;
        let value = element('[data-editor-input]').value;
        if (element('[data-editor-advanced]').checked) { try { value = filterLiteral(item.type,op,value); } catch (_) { /* keep draft */ } }
        else { const parsed = editorValue(item.type,op,value); if (parsed.advanced) { element('[data-editor-advanced]').checked = true; return; } value = parsed.value; }
        valueInput(value);
      };
      dialog.querySelectorAll('[data-close-filter]').forEach(button => button.onclick = () => closeDialog(dialog));
      element('form').onsubmit = event => {
        event.preventDefault();
        try {
          const item = field(element('[data-editor-field]').value), op = element('[data-editor-op]').value;
          const value_json = filterLiteral(item.type,op,element('[data-editor-input]').value,element('[data-editor-advanced]').checked);
          const next = {field:item.name,op,value_json};
          if (editing >= 0) state.filters[editing] = next; else state.filters.push(next);
          closeDialog(dialog); apply();
        } catch (cause) { element('[data-editor-error]').hidden = false; element('[data-editor-error]').textContent = cause.message; }
      };
      dialog.showModal(); element('[data-editor-input]').focus();
    }

    function addExact(row, name) {
      const value = exactValue(row,name);
      if (!value) { notify('La valeur typée exacte n’est pas disponible.'); return; }
      const op = value.value_json.trim().startsWith('[') ? 'in' : 'eq';
      if (!operators(field(name),legacy()).includes(op)) { notify('Cette valeur ne peut pas être utilisée comme filtre dans la sélection.'); return; }
      if (state.filters.some(item => item.field === name && item.op === op && item.value_json === value.value_json)) { notify('Ce filtre est déjà actif.'); return; }
      state.filters.push({field:name,op,value_json:value.value_json,display:value.display}); chips(); apply();
    }

    function openInitialDocument() {
      if (initialDocument == null) return;
      const id = typeof options.initialIndex === 'object' ? options.initialIndex?.id : options.initialIndex;
      const index = state.selected.find(item => item.id === id) || (!id && state.selected.length === 1 ? state.selected[0] : null);
      if (!index || index.state !== 'loaded') return;
      const docId = initialDocument; initialDocument = null;
      const row = state.page?.rows?.find(item => item.index_id === index.id && String(item.id) === docId);
      inspect(row || {index:index.name,index_id:index.id,id:docId,text:'',metadata:{}});
    }

    async function inspect(row) {
      const dialog = $('[data-role="inspector"]'), token = ++inspectorId;
      lastFocus = document.activeElement;
      function render(documentRow, loading = false, message = '') {
        const metadata = documentRow.metadata || {};
        const rawMetadata = '{\n' + Object.entries(metadata).map(([name,value]) => '  ' + JSON.stringify(name) + ': ' + (exactValue(documentRow,name)?.value_json ?? JSON.stringify(value))).join(',\n') + '\n}';
        dialog.innerHTML = `<header><div><p class="eyebrow">DOCUMENT INSPECTOR</p><h2 id="fd-inspector-title">Document ${escape(documentRow.id)}</h2><p>${escape(row.index)}</p></div><button class="icon-button" data-close-inspector aria-label="Fermer le document">×</button></header><div class="fd-inspector-body">${loading ? '<p class="fd-inspector-status"><i class="spinner"></i> Lecture du document complet…</p>' : ''}${message ? `<p class="fd-inspector-status" role="status">${escape(message)}</p>` : ''}<h3>Texte enregistré</h3><pre class="fd-document-text">${escape(documentRow.text || 'Aucun texte enregistré.')}</pre><h3>Métadonnées</h3><dl class="fd-properties">${Object.entries(metadata).map(([name,value]) => { const exact = exactValue(documentRow,name); return `<div><dt>${escape(name)}<small>${escape(exact?.type || field(name)?.type || 'tag')}</small></dt><dd>${escape(exact?.display ?? (typeof value === 'object' ? JSON.stringify(value) : value))}${exact && operators(field(name),legacy()).length ? `<button data-inspector-filter="${escape(name)}" aria-label="Filtrer sur ${escape(name)}">＋ Filtrer</button>` : ''}</dd></div>`; }).join('') || '<p class="muted">Aucune métadonnée enregistrée.</p>'}</dl><details><summary>JSON des métadonnées · valeurs exactes</summary><pre>${escape(rawMetadata)}</pre></details>${documentRow.vector_preview ? `<details><summary>Aperçu du vecteur</summary><pre>${escape(JSON.stringify(documentRow.vector_preview))}</pre></details>` : ''}</div>`;
        dialog.querySelector('[data-close-inspector]').onclick = () => { inspectorId++; closeDialog(dialog); };
        dialog.querySelectorAll('[data-inspector-filter]').forEach(button => button.onclick = () => { addExact(documentRow,button.dataset.inspectorFilter); inspectorId++; closeDialog(dialog); });
      }
      render(row,true); dialog.showModal(); dialog.querySelector('[data-close-inspector]').focus();
      try {
        const documentRow = await api(`/api/indexes/${encodeURIComponent(row.index_id)}/documents/${encodeURIComponent(row.id)}`);
        if (!active() || token !== inspectorId || !dialog.open) return;
        render({...row,...documentRow,typed_metadata:typeof documentRow.typed_metadata === 'object' ? documentRow.typed_metadata : row.typed_metadata,filter_values:documentRow.filter_values || row.filter_values});
      } catch (cause) { if (active() && token === inspectorId && dialog.open) render(row,false,'Aperçu de la page conservé : '+cause.message); }
    }

    async function loadIndex(id) {
      if (loading.has(id)) return;
      loading.add(id); status(); error(null);
      try { await api(`/api/indexes/${encodeURIComponent(id)}/load`,{}); if (!active()) return; notify('Chargement demandé.'); scheduleLoadPoll(); }
      catch (cause) { if (active()) { loading.delete(id); error(cause.message); status(); } }
    }

    function scheduleLoadPoll() {
      clearTimeout(timer);
      timer = setTimeout(async () => {
        if (!active()) return;
        try {
          const data = await api('/api/indexes?pattern=' + encodeURIComponent(state.pattern));
          if (!active()) return;
          updateIndexes(data.indexes || []);
          let done = false;
          for (const id of [...loading]) {
            const entry = indexes.find(index => index.id === id);
            const job = (data.jobs || []).filter(job => job.index_id === id && job.action === 'load').at(-1);
            if (entry?.state === 'loaded') { loading.delete(id); done = true; }
            else if (job?.state === 'failed' || entry?.state === 'error') { loading.delete(id); error(job?.error || entry?.error || 'Le chargement a échoué.'); }
          }
          status();
          if (loading.size) scheduleLoadPoll();
          else if (done) await load({reset:true,refreshMappings:true});
        } catch (cause) { if (active()) { error(cause.message); loading.clear(); status(); } }
      },1500);
    }

    function navigate(destination) {
      let payload = {index_pattern:$('[data-role="pattern"]').value.trim() || '*',filter:$('[data-role="filter"]').value.trim(),parameters_json:$('[data-role="parameters"]').value || '{}',filters:state.filters.map(({field,op,value_json}) => ({field,op,value_json}))};
      if (destination === 'console') {
        if (!state.page || typeof state.page.canonical_filter !== 'string' || state.busy ||
            payload.index_pattern !== state.pattern || payload.filter !== state.filter || payload.parameters_json !== state.parameters) {
          notify('Appliquez d’abord les filtres pour ouvrir leur sélection exacte dans Console.');
          return;
        }
        // The server intersects chips and DSL before serializing the predicate.
        // Replaying raw clauses could duplicate a field or lose an intersection.
        payload = {index_pattern:state.pattern,filter:state.page.canonical_filter,parameters_json:'{}',filters:[]};
      }
      if (destination === 'console' && options.onConsole) options.onConsole(payload);
      else if (options.onNavigate) options.onNavigate(destination,{pattern:payload.index_pattern,indexId:state.selected[0]?.id,...payload});
      else if (destination === 'mappings') global.location.hash = '#mappings?pattern=' + encodeURIComponent(payload.index_pattern);
      else root.dispatchEvent(new CustomEvent('fission:open-console',{bubbles:true,detail:payload}));
    }

    function onClick(event) {
      const target = event.target.closest('button'); if (!target || !root.contains(target)) return;
      const action = target.dataset.action;
      if (target.dataset.loadIndex !== undefined) return loadIndex(target.dataset.loadIndex);
      if (target.dataset.addField !== undefined) return editFilter(target.dataset.addField);
      if (target.dataset.editFilter !== undefined) return editFilter(null,Number(target.dataset.editFilter));
      if (target.dataset.removeFilter !== undefined) { state.filters.splice(Number(target.dataset.removeFilter),1); chips(); return apply(); }
      if (target.dataset.inspect !== undefined && state.page) return inspect(state.page.rows[Number(target.dataset.inspect)]);
      if (target.dataset.valueRow !== undefined && state.page) return addExact(state.page.rows[Number(target.dataset.valueRow)],target.dataset.valueField);
      if (action === 'add-filter') return editFilter();
      if (action === 'refresh') return apply();
      if (action === 'mappings' || action === 'console') return navigate(action);
      if (action === 'old-documents' && state.selected[0]) return options.onNavigate ? options.onNavigate('documents',{indexId:state.selected[0].id}) : (global.location.hash = '#index/'+encodeURIComponent(state.selected[0].id)+'/documents');
      if (action === 'edit-expression') return $('[data-role="filter"]').focus();
      if (action === 'remove-expression') { $('[data-role="filter"]').value = ''; return apply(); }
      if (action === 'clear') { state.filters = []; $('[data-role="filter"]').value = ''; $('[data-role="parameters"]').value = '{}'; return apply(); }
      if (action === 'next' && state.page?.next_cursor != null) { state.history.push(state.cursor); state.cursor = state.page.next_cursor; return load(); }
      if (action === 'previous' && state.history.length) { state.cursor = state.history.pop(); return load(); }
    }

    root.addEventListener('click',onClick);
    $('[data-role="query-form"]').onsubmit = event => { event.preventDefault(); apply(); };
    $('[data-role="field-search"]').oninput = event => { state.fieldSearch = event.target.value; renderFields(); };
    $('[data-role="limit"]').onchange = event => { state.limit = Number(event.target.value); load({reset:true}); };
    const onChange = event => {
      const input = event.target;
      if (!input.matches('[data-column]')) return;
      state.initializedColumns = true; // Preserve deliberate choices when a page arrives.
      const name = input.dataset.column;
      if (input.checked) { if (state.columns.length >= 10) { input.checked = false; notify('Affichez au maximum 10 colonnes.'); return; } state.columns.push(name); }
      else { if (state.columns.length === 1) { input.checked = true; notify('Conservez au moins une colonne.'); return; } state.columns = state.columns.filter(column => column !== name); }
      table();
    };
    root.addEventListener('change',onChange);
    $('[data-role="inspector"]').addEventListener('cancel',() => { inspectorId++; });
    suggestions(); chips(); renderFields(); load({reset:true,refreshMappings:true});

    function updateIndexes(next) {
      if (!active()) return;
      indexes = Array.isArray(next) ? next : next?.indexes || [];
      // Inventory describes engine internals; mapping's collection/legacy
      // distinction remains authoritative for filter operators.
      state.selected = state.selected.map(selected => ({...selected,...indexes.find(index => index.id === selected.id),engine:selected.engine}));
      suggestions(); status();
    }

    function dispose() {
      disposed = true; requestId++; inspectorId++; clearTimeout(timer);
      $$('dialog[open]').forEach(dialog => dialog.close());
      root.removeEventListener('click',onClick); root.removeEventListener('change',onChange);
    }
    return {dispose, refresh:apply, updateIndexes};
  }

  global.FissionDiscover = {mount};
  if (typeof module !== 'undefined' && module.exports) module.exports = {filterLiteral,exactValue,editorValue,operators};
})(typeof window !== 'undefined' ? window : globalThis);
