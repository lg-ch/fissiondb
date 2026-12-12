/* UI contracts use a small DOM adapter; real browser evidence is separate. */
'use strict';
const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const source=fs.readFileSync(__dirname+'/../scripts/fissiondb/web/vectors.js','utf8');
class Element {
  constructor(attrs={}){this.attrs=attrs;this.children=[];this.value='';this.dataset={};for(const [k,v] of Object.entries(attrs))if(k.startsWith('data-'))this.dataset[k.slice(5).replace(/-([a-z])/g,(_,x)=>x.toUpperCase())]=v;}
  set innerHTML(html){this._html=html;this.children=[];for(const tag of html.match(/<[a-z][^>]*>/g)||[]){const attrs={};for(const match of tag.matchAll(/([\w-]+)(?:="([^"]*)")?/g))attrs[match[1]]=match[2]||'';if(Object.keys(attrs).some(k=>k.startsWith('data-fv')))this.children.push(new Element(attrs));}}
  get innerHTML(){return this._html||'';}
  querySelectorAll(selector){const out=[];const m=/^\[([^=\]]+)(?:="([^"]*)")?\]$/.exec(selector);const visit=e=>{for(const child of e.children){if(!m||(m[1] in child.attrs&&(m[2]==null||child.attrs[m[1]]===m[2])))out.push(child);visit(child);}};visit(this);return out;}
  querySelector(selector){return this.querySelectorAll(selector)[0]||null;}
  focus(){}
}
const $=(root,name)=>root.querySelector('[data-fv="'+name+'"]');
const fixture=()=>{let id=0;const context={window:{},crypto:{randomUUID:()=>`token-${++id}`},console};vm.createContext(context);new vm.Script(source).runInContext(context);return context.window.FissionVectors;};
const event={preventDefault(){}};
async function run(){
 const page=fixture(),root=new Element(),calls=[];let fail=true;
 const indexes=[{id:'a',name:'live-a',dim:2,state:'loaded',engine:'anchor'},{id:'b',name:'mapped-b',dim:2,state:'loaded',engine:'collection'}];
 const api=async(path,body)=>{calls.push({path,body});if(path.endsWith('/insert')&&fail){fail=false;throw Error('Transport lost');}return path==='/api/search'?{hits:[],wall_ms:2}:path.endsWith('/insert')?{ids:[7],visible:true,durable:true}:{visible:false,durable:true};};
 const mounted=page.mount({root,api,indexes});
 $(root,'vector').value='[1,0]';$(root,'document').value='{"sequence":9223372036854775807}';$(root,'write-category').value='science';
 await $(root,'write-form').onsubmit(event);
 assert.equal(calls[0].body.metadata_json,'[{"sequence":9223372036854775807,"category":"science"}]');
 assert.match($(root,'error').textContent,/Transport/);
 await $(root,'write-form').onsubmit(event);
 assert.equal(calls[1].body.idempotency_keys[0],calls[0].body.idempotency_keys[0]);
 assert.equal($(root,'id').value,'7');assert.equal($(root,'operation').value,'update');
 $(root,'operation').value='delete';$(root,'operation').onchange();$(root,'confirmation').value='8';
 await $(root,'write-form').onsubmit(event);assert.equal(calls.length,2);
 $(root,'confirmation').value='7';await $(root,'write-form').onsubmit(event);assert.equal(calls[2].path,'/api/indexes/a/delete');assert.equal(calls[2].body.doc_id,7);
 // Pattern budgets follow the searched engine, independent of the write target.
 $(root,'pattern').value='mapped-*';$(root,'query').value='[1,0]';$(root,'where').value='{}';
 await $(root,'search-form').onsubmit(event);assert.equal(calls[3].path,'/api/search');assert.ok(!('nprobe' in calls[3].body));
 $(root,'index').value='b';$(root,'index').onchange();$(root,'id').value='12';$(root,'vector').value='[0,1]';$(root,'document').value='{}';
 await $(root,'write-form').onsubmit(event);assert.equal(calls[4].path,'/api/indexes/b/upsert');assert.ok(calls[4].body.operation_id);
 $(root,'index').value='a';$(root,'index').onchange();assert.equal($(root,'id').value,'7');
 mounted.updateIndexes([indexes[1]]);assert.equal($(root,'id').value,'12');assert.equal($(root,'vector').value,'[0,1]');mounted.dispose();
 assert.equal(page.filters('{"sequence":9223372036854775807}',{categoryField:'category',category:'x',dateField:'at',since:'2026-01-01T00:00:00Z'}),'{"sequence":9223372036854775807,"category":"x","at":{"gte":"2026-01-01T00:00:00Z"}}');
 assert.throws(()=>page.objectWith('{"category":"x"}',[['category','y']]));
 // A remount during an HTTP request cannot submit the same mutation twice.
 const pendingPage=fixture(),r1=new Element(),r2=new Element();let resolve,n=0;const waiting=new Promise(r=>resolve=r);
 const a=pendingPage.mount({root:r1,indexes,api:()=>{n++;return waiting;}});$(r1,'vector').value='[1,0]';
 const job=$(r1,'write-form').onsubmit(event);a.dispose();const b=pendingPage.mount({root:r2,indexes,api:()=>{n++;return waiting;}});
 assert.equal($(r2,'write').disabled,true);await $(r2,'write-form').onsubmit(event);assert.equal(n,1);
 resolve({ids:[0],visible:true});await job;assert.equal($(r2,'write').disabled,false);b.dispose();
 return 'vectors UI: precision, typed filters, stable retries, delete confirmation, draft targets, pattern budgets, pending remount passed';
}
module.exports=run();
if(require.main===module)module.exports.then(console.log,error=>{console.error(error);process.exitCode=1;});
