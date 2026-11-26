/* Precision regressions: node tests/test_discover_ui.cjs.
 * Browser layout/lifecycle is exercised separately against the real console. */
'use strict';
const assert = require('node:assert/strict');
const {filterLiteral,exactValue,editorValue,operators} = require('../scripts/fissiondb/web/discover.js');
let passed = 0;
function equal(actual,expected) { assert.deepEqual(actual,expected); passed++; }
function rejects(fn) { assert.throws(fn); passed++; }

equal(filterLiteral('int64','eq','9007199254740993'),'9007199254740993');
equal(filterLiteral('int64','gte','9223372036854775807'),'9223372036854775807');
equal(filterLiteral('int64','lt','-9223372036854775808'),'-9223372036854775808');
for (const value of ['9223372036854775808','-9223372036854775809','01','1e6','1.0','NaN','']) {
  rejects(()=>filterLiteral('int64','eq',value));
}
const iso='2026-11-26T11:12:13.999999+02:00';
equal(filterLiteral('timestamp','gte',iso),JSON.stringify(iso));
equal(filterLiteral('timestamp','lt','9007199254740993'),'9007199254740993');
equal(filterLiteral('keyword','eq','  "雪"  '),'"  \\"雪\\"  "'.replace(/\\\\/g,'\\'));
equal(filterLiteral('keyword','in','first\nsecond'), '["first","second"]');
equal(filterLiteral('boolean','in','true\nfalse'),'[true,false]');
equal(filterLiteral('keyword','exists','true'),'true');
rejects(()=>filterLiteral('keyword','exists','false'));
rejects(()=>filterLiteral('boolean','eq','yes'));
equal(filterLiteral('float64','gte','1.2345678901234567e-200'),'1.2345678901234567e-200');
for (const value of ['NaN','Infinity','1e999','0x12','1,25']) rejects(()=>filterLiteral('float64','eq',value));

const advanced='[9223372036854775807, -9223372036854775808]';
equal(filterLiteral('int64','in',advanced,true),advanced);
rejects(()=>filterLiteral('keyword','eq','"x" LIMIT 999',true));
equal(editorValue('int64','eq','9223372036854775807'),{value:'9223372036854775807',advanced:false});
equal(editorValue('timestamp','gte',JSON.stringify(iso)),{value:iso,advanced:false});
equal(editorValue('keyword','in','["a","b"]'),{value:'a\nb',advanced:false});
equal(editorValue('keyword','in','["a\\nb"]'),{value:'["a\\nb"]',advanced:true});
equal(editorValue('int64','in',advanced),{value:advanced,advanced:true});

const row={metadata:{counter:9007199254740992},typed_metadata:{counter:{type:'int64',value_json:'9007199254740993',display:'9007199254740993'}},filter_values:{counter:'0'}};
equal(exactValue(row,'counter'),{type:'int64',value_json:'9007199254740993',display:'9007199254740993'});
equal(exactValue({metadata:{counter:9007199254740992}},'counter'),null);
equal(exactValue({typed_metadata:false,filter_values:{tags:'["a","b"]'}},'tags'),{value_json:'["a","b"]',display:'["a","b"]',type:undefined});
equal(operators({type:'keyword',compatible:true}),['eq','in','exists']);
equal(operators({type:'timestamp',compatible:true}),['eq','gt','gte','lt','lte','exists']);
equal(operators({type:'text',compatible:true}),[]);
equal(operators({type:'int64',compatible:false}),[]);
equal(operators({type:'int64',compatible:true,missing_indexes:['other']}),[]);
equal(operators({type:'legacy_tag'},true),['eq','in','exists']);
module.exports={passed,scope:'Discover exact literals and supported filter operators'};
console.log(JSON.stringify(module.exports));
