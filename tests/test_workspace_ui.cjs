/* Lightweight controller regressions: node tests/test_workspace_ui.cjs.
 * A small DOM adapter tests events/payloads/lifecycle, not browser layout. */
'use strict';
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const source = fs.readFileSync(__dirname + '/../scripts/fissiondb/web/workspace.js','utf8');
const decode = s => String(s).replace(/&quot;/g,'"').replace(/&#39;/g,"'").replace(/&lt;/g,'<').replace(/&gt;/g,'>').replace(/&amp;/g,'&');

class Element {
  constructor(attrs={}) {this.attrs=attrs;this.children=[];this.dataset={};this.value=decode(attrs.value||'');this.hidden='hidden' in attrs;this.events={};this._html='';this._text='';for(const [k,v] of Object.entries(attrs))if(k.startsWith('data-'))this.dataset[k.slice(5).replace(/-([a-z])/g,(_,c)=>c.toUpperCase())]=v;}
  set innerHTML(html) {this._html=html;this.children=[];for(const tag of html.match(/<[a-z][^>]*>/g)||[]){const attrs={};for(const match of tag.matchAll(/([\w-]+)(?:="([^"]*)")?/g))attrs[match[1]]=decode(match[2]||'');if(Object.keys(attrs).some(k=>k.startsWith('data-fw')))this.children.push(new Element(attrs));}}
  get innerHTML(){return this._html;}
  set textContent(text){this._text=text;this.children=[];this._html='';}
  get textContent(){return this._text;}
  setAttribute(key,value){this.attrs[key]=value;}
  querySelectorAll(selector){const match=/^\[([^=\]]+)(?:="([^"]*)")?\]$/.exec(selector);if(!match)throw Error('Unsupported test selector '+selector);const out=[];const visit=e=>{for(const child of e.children){if(match[1] in child.attrs&&(match[2]==null||child.attrs[match[1]]===match[2]))out.push(child);visit(child);}};visit(this);return out;}
  querySelector(selector){return this.querySelectorAll(selector)[0]||null;}
  addEventListener(name,callback){this.events[name]=callback;}
  removeEventListener(name,callback){if(this.events[name]===callback)delete this.events[name];}
  focus(){this.focused=true;} select(){this.selected=true;}
}
const element=(root,name)=>root.querySelector(`[data-fw="${name}"]`);
const tick=()=>Promise.resolve().then(()=>Promise.resolve());
const deferred=()=>{let resolve,reject;const promise=new Promise((a,b)=>{resolve=a;reject=b;});return {promise,resolve,reject};};
const fixture=()=>{const context={window:{location:{hash:''}},navigator:{},URLSearchParams,console};vm.createContext(context);new vm.Script(source).runInContext(context);return context.window.FissionWorkspace;};

async function run(){
  let assertions=0;const check=(value,message)=>{assert.ok(value,message);assertions++;};
  const page=fixture(),root=new Element();const requests=[],navigation=[];
  const api=async(path,body)=>{requests.push({path,body});return {mode:'vector',wall_ms:1.25,hits:[{index:'<img src=x>',index_id:'abc',id:'9223372036854775807',score:.95}]};};
  let mounted=page.mountConsole({root,api,onNavigate:(...args)=>navigation.push(args)});
  check(element(root,'parameters').value==='{"v": []}','first mount has a vector parameter');
  const raw=' {"v": [0.5], "max": 9223372036854775807} ';
  element(root,'query').value='FROM "docs *" SEARCH VECTOR(vector=:v) WHERE sequence<=:max LIMIT 10';
  element(root,'parameters').value=raw;element(root,'pattern').value='docs *';
  await element(root,'form').onsubmit();
  check(requests.length===1&&requests[0].path==='/api/query','query endpoint');
  check(requests[0].body.parameters_json===raw,'raw int64 JSON preserved byte for byte');
  check(!('parameters' in requests[0].body),'no lossy parsed parameters');
  check(element(root,'response').innerHTML.includes('&lt;img src=x&gt;'),'result names escaped');
  check(element(root,'response').innerHTML.includes('9223372036854775807'),'exact result IDs displayed');
  check(element(root,'response').innerHTML.includes('Similarité cosine'),'actual mode labels scores');
  root.querySelector('[data-fw-hit="0"]').onclick();
  check(navigation[0][0]==='discover'&&navigation[0][1].docId==='9223372036854775807','Discover receives exact document ID');
  const saved=element(root,'query').value;mounted.dispose();
  mounted=page.mountConsole({root,api,initialPattern:'docs *'});
  check(element(root,'query').value===saved&&element(root,'parameters').value===raw,'same pattern remount preserves editor and parameters');
  mounted.dispose();mounted=page.mountConsole({root,api,initialPattern:'other *'});
  check(element(root,'query').value.includes('FROM "other *"')&&element(root,'query').value.includes('sequence<=:max')&&element(root,'parameters').value===raw,'new pattern keeps existing filters and exact parameters');
  mounted.dispose();

  const asyncPage=fixture(),wait=deferred(),r1=new Element(),r2=new Element();let calls=0;
  const first=asyncPage.mountConsole({root:r1,api:()=>{calls++;return wait.promise;}});
  const running=element(r1,'form').onsubmit();await element(r1,'form').onsubmit();
  check(calls===1&&element(r1,'run').disabled,'duplicate submissions blocked while request pending');
  first.dispose();const second=asyncPage.mountConsole({root:r2,api,initialFilter:'sequence=9223372036854775807',initialFilters:[],initialParameters:'{}'});
  check(element(r2,'run').disabled,'pending request remains visible after remount');
  check(element(r2,'query').value.includes('sequence=9223372036854775807')&&element(r2,'parameters').value==='{"_search_text": ""}','new canonical handoff accepted while prior request is pending');
  wait.resolve({mode:'text',hits:[],wall_ms:3});await running;
  check(!element(r2,'run').disabled&&element(r2,'response').innerHTML.includes('Score BM25'),'late response updates only active mount');
  second.dispose();check(!r2.events.keydown,'keyboard handler removed on disposal');

  const chips=fixture(),r3=new Element();
  const filterParams='{"min": 9223372036854775806}';
  const third=chips.mountConsole({root:r3,api,initialPattern:'Qdrant ·10M',initialFilter:'WHERE sequence>=:min',initialParameters:filterParams,initialFilters:[
    {field:'sequence',op:'lte',value_json:'9223372036854775807'},
    {field:'language',op:'in',value_json:'["fr", "en"]'},
    {field:'category',op:'eq',value_json:JSON.stringify('quoted "word"')},
    {field:'published_at',op:'gte',value_json:'"2026-01-01T00:00:00Z"'},
    {field:'active',op:'exists',value_json:'true'}]});
  check(element(r3,'query').value.includes('9223372036854775807'),'Discover int64 chip retains all digits');
  check(element(r3,'query').value.includes('language IN ("fr", "en")'),'IN chip translated without parsing values');
  check(element(r3,'query').value.includes('EXISTS(active)')&&element(r3,'query').value.includes('sequence>=:min'),'raw predicate and chips retained');
  check(element(r3,'parameters').value===filterParams,'Discover JSON remains verbatim');
  check(element(r3,'query').value.includes('TEXT(text=:_search_text)'),'Discover handoff chooses explicit text parameter');
  check(r3.innerHTML.includes('_search_text')&&r3.innerHTML.includes('ajoutez-le'),'missing text parameter explained');
  const handoffQuery=element(r3,'query').value;
  third.dispose();
  const invalid=fixture(),r4=new Element();
  invalid.mountConsole({root:r4,api,initialFilters:[{field:'x',op:'eq',value_json:'1 LIMIT 999'}]});
  check(element(r4,'query').value===''&&!element(r4,'error').hidden,'invalid chip cannot silently become an unfiltered query');

  const mapped={id:'a',name:'docs-a',state:'loaded',engine:'collection',dimensions:768,model:'m',mapping:{vector:{model:'m',metric:'cosine',dimensions:768},fields:{body:'text',sequence:{type:'int64',required:true}}},encoding_verified:true,encoding:{dimensions:768,total_bits:512}};
  const legacy={id:'b',name:'legacy',state:'loading',engine:'legacy',dimensions:768,mapping:null,encoding_verified:false,encoding:{format:'MUST_NOT_RENDER'}};
  const schema=fixture(),r5=new Element();let getPath;
  const fifth=schema.mountMappings({root:r5,initialPattern:'docs *',api:async path=>{getPath=path;return {indexes:[mapped,legacy],fields:[{name:'sequence',type:'int64',indexes:['a'],compatible:false}]};}});
  await tick();const html=element(r5,'results').innerHTML;
  check(getPath==='/api/mappings?pattern=docs%20*','mapping pattern encoded in read-only endpoint');
  check(html.includes('Aucun mapping typé')&&html.includes('Inconnu · non déclaré'),'legacy types and model explicitly unknown');
  check(html.includes('Chargement')&&html.includes('Absent ou différent'),'actual load state and field incompatibility displayed');
  check(!html.includes('MUST_NOT_RENDER')&&html.includes('Format vectoriel non vérifié'),'unverified encoding is never inferred or rendered');
  check(html.includes('Entier 64 bits')&&html.includes('<td>Oui</td>'),'required typed fields rendered');
  check(r5.querySelector('[data-fw-mapping-json="0"]').value.includes('"int64"'),'declared mapping available as copyable JSON');
  element(r5,'pattern').value='refreshed *';await fifth.refresh();
  check(getPath==='/api/mappings?pattern=refreshed%20*','global refresh uses current mapping selection');
  fifth.dispose();
  const schema2=fixture(),r6=new Element();schema2.mountMappings({root:r6,api:async()=>({indexes:[mapped,{...mapped,id:'c',mapping:{vector:{dimensions:768,metric:'cosine',model:'m'},fields:{}}}],fields:[]})});await tick();
  check(element(r6,'results').innerHTML.includes('Contrat vectoriel identique'),'vector compatibility independent of JSON key order');
  const pending=deferred(),r7=new Element(),schema3=fixture();const seventh=schema3.mountMappings({root:r7,api:()=>pending.promise});seventh.dispose();pending.resolve({indexes:[mapped],fields:[]});await tick();
  check(element(r7,'results').innerHTML==='','disposed mapping request cannot paint stale content');
  const r8=new Element();fixture().mountMappings({root:r8,api:async()=>{throw Error('Forbidden');}});await tick();
  check(!element(r8,'error').hidden&&element(r8,'error').textContent==='Forbidden','mapping failures are inline, no stale selection');
  console.log(JSON.stringify({passed:assertions,handoffQuery},null,2));
  return {passed:assertions,handoffQuery};
}
globalThis.workspaceTestPromise=run();
