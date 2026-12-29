const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const source=fs.readFileSync(__dirname+'/../static/app.js','utf8');

function setup(batch){
  const elements=new Map(),timers=[];
  const element=key=>{
    if(!elements.has(key))elements.set(key,{hidden:true,textContent:'',dataset:{},attributes:{},
      classList:{toggle(){}},addEventListener(){},append(){},replaceChildren(){},
      querySelector:child=>element(key+' '+child),getAttribute(name){return this.attributes[name]??null;},
      setAttribute(name,value){this.attributes[name]=value;},removeAttribute(name){delete this[name];delete this.attributes[name];}});
    return elements.get(key);
  };
  const body=element('body');body.dataset.appRoot='';
  const context=vm.createContext({document:{body,querySelector:element,querySelectorAll:()=>[],createElement:element},
    fetch:()=>new Promise(()=>{}),setTimeout:fn=>timers.push(fn),clearTimeout(){},URL,location:{href:'http://localhost/'}});
  vm.runInContext(source,context);
  const run=code=>vm.runInContext(code,context);
  run('state.batch='+JSON.stringify(batch));
  return {element,run,timers};
}

function saved(){
  return {state:'saved',revision:5,error:'',updated_at:'2026-11-25T02:16:13Z',summary:{invoice_count:2},invoices:[],
    sheet_result:{verified:true,spreadsheet_id:'example',targets:{'청구 입력(내가 입력)':{count:2,rows:[2389,2395],added_rows:[],sheet_id:1907300321}}}};
}

test('review order number opens Jungpan and the 1688 button copies the raw identifier',async()=>{
  const r=setup({id:'batch'}),linkSlot=r.element('#review-order'),numberSlot=r.element('#review-shop-orders');
  for(const slot of [linkSlot,numberSlot])slot.replaceChildren=(...children)=>{slot.children=children;};
  r.run('let copied; globalThis.navigator={clipboard:{writeText: async value=>{copied=value;}}};');
  r.run(`state.order={id:'1',jungpan_order:'168830704295',jungpan_url:'https://www.jungpan.com/?shOrdNo=168830704295',
    shop_orders:['3316584363210002998']}; renderReviewOrder(state.order);`);
  assert.equal(linkSlot.children[0].target,'_blank');
  assert.match(linkSlot.children[0].href,/shOrdNo=168830704295$/);
  await numberSlot.children[0].onclick();
  assert.equal(r.run('copied'),'3316584363210002998');
  assert.equal(r.element('#review-copy-status').textContent,'오더넘버를 복사했어요');
  r.timers.at(-1)();
  assert.equal(r.element('#review-copy-status').textContent,'');
});

test('customer invoice prefers confirmed SourcingLife numbers and keeps the 1688 fallback',async()=>{
  const order={id:'order',shop_orders:['3300000000000000001'],
    customer:'예시 고객',calculation:{total:'41250'},
    message:'안녕하세요.\n\n1688 오더넘버 3300000000000000001 청구 내역을 안내드립니다.\n- 최종 청구금액 41,250원'};
  const r=setup({...saved(),id:'batch',invoices:[order]});
  const clipboard=[],list=r.element('#invoices');
  list.replaceChildren=function(){this.children=[];};
  list.append=function(child){this.children.push(child);};
  r.run(`document.createElement=()=>({children:[],append(...items){this.children.push(...items)},
    replaceChildren(...items){this.children=items},setAttribute(){}})`);
  r.run('globalThis.navigator={clipboard:{}}').clipboard.writeText=async value=>clipboard.push(value);
  r.run('renderInvoices()');
  const [header,,tools]=list.children[0].children;
  const info=header.children[0].children[1];
  const [details,actions]=tools.children;
  const message=details.children[1],copy=actions.children[0];
  const [label,number]=info.children;
  assert.equal(label.textContent,'1688 오더넘버');
  assert.equal(number.children[0].textContent,order.shop_orders[0]);
  await number.children[0].onclick();
  assert.deepEqual(clipboard,order.shop_orders);
  assert.equal(number.children[1].textContent,'오더넘버를 복사했어요');
  r.timers.at(-1)();
  assert.equal(number.children[1].textContent,'');
  assert.equal(message.value,order.message);
  await copy.onclick();
  assert.equal(clipboard.at(-1),message.value);
  const sourcingNumber='20261119000000001';
  const updatedMessage=order.message.replace('1688 오더넘버 '+order.shop_orders[0],'소싱라이프 주문번호 '+sourcingNumber);
  const response={revision:5,invoices:{order:{order_numbers:[{label:'소싱라이프 주문번호',numbers:[sourcingNumber]}],message:updatedMessage}}};
  r.run(`state.batch.sourcinglife_configured=true;
    fetch=async()=>({ok:true,json:async()=>(${JSON.stringify(response)})}); renderInvoices();`);
  const [pendingHeader,,pendingTools]=list.children[0].children;
  const updatedInfo=pendingHeader.children[0].children[1],updatedCopy=pendingTools.children[1].children[0];
  assert.equal(updatedCopy.disabled,true);
  await r.run('invoiceReferenceLookup.result');
  assert.equal(updatedInfo.children[0].textContent,'소싱라이프 주문번호');
  await updatedInfo.children[1].children[0].onclick();
  assert.equal(clipboard.at(-1),sourcingNumber);
  await updatedCopy.onclick();
  assert.equal(clipboard.at(-1),updatedMessage);
});

test('legacy verified saves link to the updated rows instead of claiming new inserts',()=>{
  const r=setup(saved());r.run('renderSheetReceipt()');
  assert.equal(r.element('#sheet-receipt').hidden,false);
  assert.match(r.element('#sheet-receipt').textContent,/청구 입력 2건 저장 · 신규 0건 \/ 기존 2건 갱신/);
  assert.equal(r.element('#sheet-record-link').href,'https://docs.google.com/spreadsheets/d/example/edit#gid=1907300321&range=A2389:AD2395');
});

test('mixed updates and additions report the actual saved counts and range',()=>{
  const b=saved(),t=b.sheet_result.targets['청구 입력(내가 입력)'];t.added_rows=[2396];t.rows=[2396,2389];
  b.sheet_result.synced_revision=b.revision;
  const r=setup(b);r.run('renderSheetReceipt()');
  assert.match(r.element('#sheet-receipt').textContent,/신규 1건 \/ 기존 1건 갱신/);
  assert.match(r.element('#sheet-record-link').href,/range=A2389:AD2396$/);
});

test('stale, failed and still-processing saves never show a successful receipt',()=>{
  for(const changes of [{state:'saving'},{error:'연결 실패'},{sheet_result:{...saved().sheet_result,synced_revision:4}}]){
    const r=setup({...saved(),...changes});r.run('renderSheetReceipt()');
    assert.equal(r.element('#sheet-receipt').hidden,true);
    assert.equal(r.element('#sheet-record-link').hidden,true);
  }
});

test('no-charge collections do not claim that billing rows were written',()=>{
  const b=saved();b.summary.invoice_count=0;b.sheet_result={verified:true,no_changes:true,targets:{}};
  const r=setup(b);r.run('render()');
  assert.equal(r.element('#state').textContent,'청구 없음');
  assert.match(r.element('#approval-help').textContent,/저장할 청구가 없습니다/);
  assert.equal(r.element('#sheet-receipt').hidden,true);
});

test('temporary notifications dismiss automatically and pending notifications stay visible',()=>{
  const r=setup(saved()),toast=r.element('#lookup-toast');
  r.run('lookupToast(true)');assert.equal(toast.hidden,false);
  r.timers.at(-1)();assert.equal(toast.hidden,true);
  r.run('lookupToast(true,"저장 중","검산 중",true)');
  assert.equal(r.element('#lookup-toast').hidden,false);assert.equal(r.timers.length,1);
  r.run('lookupToast(false)');assert.equal(toast.hidden,true);
});

test('opening a saved BL keeps the loading popup visible until the latest request finishes',async()=>{
  const r=setup({...saved(),id:'previous'}),toast=r.element('#lookup-toast');
  r.element('#batch-bl').focus=()=>{};
  r.run(`globalThis.window={history:{replaceState(){}}};
    const detailRequests=new Map();
    api=url=>new Promise((resolve,reject)=>detailRequests.set(url,{resolve,reject}));`);

  const first=r.run('loadBatch("first",{leaveGroup:true,focusBl:"168812219101"})');
  assert.equal(toast.hidden,false);
  assert.equal(r.element('#lookup-toast strong').textContent,'BL 168812219101');
  assert.match(r.element('#lookup-toast p').textContent,/불러오고 있어요/);
  await r.run('loadBatch("previous")');
  assert.equal(r.run('detailRequests.size'),1);

  const latest=r.run('loadBatch("latest",{leaveGroup:true,focusBl:"168812914313"})');
  r.run(`detailRequests.get('/api/batches/first/').resolve({id:'first'});`);
  await first;
  assert.equal(toast.hidden,false);
  assert.equal(r.element('#lookup-toast strong').textContent,'BL 168812914313');
  r.run(`detailRequests.get('/api/batches/latest/').resolve(${JSON.stringify({...saved(),id:'latest',bl:'168812914313'})});`);
  await latest;
  assert.equal(r.element('#batch-bl').textContent,'BL 168812914313');
  assert.equal(toast.hidden,true);

  const failed=r.run('loadBatch("failed",{leaveGroup:true,focusBl:"168819714162"})');
  assert.equal(toast.hidden,false);
  r.run(`detailRequests.get('/api/batches/failed/').reject(new Error('BL 내역을 불러오지 못했습니다.'));`);
  await failed;
  assert.equal(toast.hidden,true);
  assert.match(r.element('#lookup-help').textContent,/불러오지 못했습니다/);
});

test('lookup notification stays visible through collection, billing checks and sheet verification',()=>{
  const r=setup({...saved(),id:'bl-1',state:'queued',progress:260,total:260}),
    toast=r.element('#lookup-toast'),title=r.element('#lookup-toast strong');
  r.run('render()');
  assert.match(title.textContent,/조회.*기다리고/);
  r.run('state.batch.state="fetching"; state.batch.progress=259; render()');
  assert.match(r.element('#progress-label').textContent,/259 \/ 260/);
  assert.equal(r.element('#progress').value,259);
  r.run('state.batch.progress=260; render()');
  assert.match(title.textContent,/청구 내역을 확인/);
  assert.equal(r.element('#progress').value,undefined);
  r.run('state.batch.state="saving"; render()');
  assert.match(title.textContent,/공유시트에 반영/);
  assert.equal(toast.hidden,false);
  assert.equal(r.timers.length,0);
  r.run('state.batch.state="saved"; state.batch.settled=true; render(); render()');
  assert.match(title.textContent,/공유시트 반영이 끝났어요/);
  assert.equal(r.timers.length,1);
  r.timers[0]();
  assert.equal(toast.hidden,true);
});

test('a failed BL does not dismiss the rabbit while another BL is processing',()=>{
  const r=setup({id:'failed',state:'error',error:'failed lookup'});
  r.run(`state.group={batches:[state.batch,{id:'working',bl:'202612030048',state:'fetching',total:260,progress:260}],missing:[]}; renderProgressToast()`);
  assert.match(r.element('#lookup-toast p').textContent,/BL 202612030048.*260건/);
  assert.equal(r.timers.length,0);
  r.run('state.group.batches[1].state="review"; state.group.batches[1].summary={pending:2}; renderProgressToast()');
  assert.match(r.element('#lookup-toast strong').textContent,/BL 처리가 끝났어요/);
  assert.match(r.element('#lookup-toast p').textContent,/확인이 필요한 BL 2개/);
});

test('a BL already fetching shows its progress while the other BLs wait',()=>{
  const r=setup(null);
  r.run(`state.group={bls:["202612030048","202612030050"],batches:[
    {id:"working",bl:"202612030048",state:"fetching",total:390,progress:150},
    {id:"waiting",bl:"202612030050",state:"queued",total:0,progress:0},
  ],missing:[]}; renderGroup()`);
  assert.match(r.element('#lookup-toast p').textContent,/BL 202612030048.*150 \/ 390건.*대기 BL 1개/);
  assert.equal(r.element('#lookup-toast-percent').textContent,'38%');
  assert.equal(r.element('#history-status-working').textContent,'중판 조회 중');
  assert.equal(r.element('#history-status-waiting').textContent,'조회 대기');
});

test('security failures show the server recovery message instead of a response parsing error',async()=>{
  const r=setup(saved());
  r.run(`fetch=async()=>({ok:false,status:403,redirected:false,json:async()=>({error:"보안 확인에 실패해 요청을 처리하지 못했습니다. 입력한 내용을 보관한 뒤 화면을 새로고침하고 다시 시도해 주세요."})})`);
  await assert.rejects(r.run('api("/api/batches/example/preview/",{})'),/보안 확인.*새로고침/);
});

test('duplicate charge prompts are removed while information corrections remain visible',()=>{
  const r=setup(saved());
  const issues=[{kind:'opp',text:'OPP 봉투 500개 사용'},{kind:'cost',text:'별도 비용 안내'},
    {kind:'quantity',text:'수량 확인'},{kind:'free_hours',text:'무료시간 확인'},
    {kind:'customer',text:'고객명 확인'},{kind:'mode',text:'입고방식 확인'},{kind:'future-warning',text:'추가 확인'}];
  const visible=JSON.parse(r.run('JSON.stringify(correctionIssues('+JSON.stringify({review_issues:issues})+'))'));
  assert.deepEqual(visible.map(i=>i.text),['수량 확인','무료시간 확인','고객명 확인','입고방식 확인','추가 확인']);
});

test('box CBM retains all six decimal places and makes included fees explicit',()=>{
  const r=setup(saved());
  assert.equal(r.run('cbmQty("0.013468")'),'0.013468');
  assert.match(r.run('volumeRule({ready:true,cbm_excess:"0.2",cbm_charge:"2200"})'),/초과 0.2 CBM.*2,200원.*VAT 포함.*자동 합산됨.*별도 추가금 입력 불필요/);
  assert.equal(r.run('volumeRule({ready:false,error:"호수 확인 필요"})'),'호수 확인 필요');
});

test('review shows source, free and total hours with the separately added hours',()=>{
  const r=setup(saved());
  r.run('state.order={actual_hours:"7"}');
  r.run('previewHours({ready:true,actual_hours:"7",free_hours:"4",charge_hours:"3",base_charge_hours:"3",extra_hours:"0.5",total_charge_hours:"3.5"})');
  assert.equal(r.element('#review-actual-hours').textContent,'7시간');
  assert.equal(r.element('#review-free-hours').textContent,'4시간');
  assert.equal(r.element('#review-charge-hours').textContent,'3.5시간');
  assert.equal(r.element('#review-hours-detail').textContent,'무료시간 차감 후 3시간 + 추가 0.5시간');
  r.run('previewHours({ready:true,actual_hours:"7",free_hours:"4",charge_hours:"3",base_charge_hours:"0",extra_hours:"0.5",total_charge_hours:"0.5"})');
  assert.equal(r.element('#review-hours-detail').textContent,'작업비 면제 적용 0시간 + 추가 0.5시간');
  r.run('previewHours({ready:true,actual_hours:"7",free_hours:"4",charge_hours:"3",base_charge_hours:"3",extra_hours:"0.5",total_charge_hours:"0"})');
  assert.equal(r.element('#review-charge-hours').textContent,'0시간');
  assert.equal(r.element('#review-hours-detail').textContent,'전체 청구 면제 적용');
});

test('pending or failed hour previews do not display an old charge or invent zero hours',()=>{
  const r=setup(saved());r.run('state.order={actual_hours:"7"}');
  r.run('previewHours({ready:false},true)');
  assert.equal(r.element('#review-actual-hours').textContent,'7시간');
  assert.equal(r.element('#review-charge-hours').textContent,'계산 중…');
  assert.equal(r.element('#review-hours').attributes['aria-busy'],'true');
  r.run('previewHours({ready:false})');
  assert.equal(r.element('#review-free-hours').textContent,'계산 대기');
  assert.equal(r.element('#review-charge-hours').textContent,'계산 대기');
  assert.equal(r.element('#review-hours-detail').textContent,'');
  assert.equal(r.element('#review-hours').attributes['aria-busy'],'false');
  r.run('state.order={};previewHours({ready:false})');
  assert.equal(r.element('#review-actual-hours').textContent,'계산 대기');
});

test('CBM and other fees share an automatic total while the base excludes CBM',()=>{
  const r=setup(saved());
  r.run('preview({ready:true,actual_hours:"7",free_hours:"4",charge_hours:"3",base_charge_hours:"3",extra_hours:"0",total_charge_hours:"3",work_box_charge:"49500",extra_time_charge:"0",cbm_excess:"2",cbm_charge:"22000",extra_amount:"3300",additional_amount:"25300",total:"74800",box_charge:"0"})');
  assert.equal(r.element('#extra-amount').value,'25,300');
  assert.equal(r.element('#extra-amount-detail').textContent,'CBM 22,000원 + 기타 3,300원');
  assert.equal(r.element('#preview-base').textContent,'49,500원');
  assert.equal(r.element('#preview-extra').textContent,'25,300원');
  assert.equal(r.element('#preview-total').textContent,'74,800원');
  assert.equal(r.element('#cbm-summary').textContent,'초과 2 CBM · 22,000원 (VAT 포함)');
  r.run('preview({ready:false,error:"CBM을 입력해 주세요."})');
  assert.equal(r.element('#extra-amount').value,'계산 대기');
  assert.equal(r.element('#preview-total').textContent,'계산 대기');
});

test('manual lookups prevent edits while preserving already verified billing',()=>{
  const r=setup({...saved(),manual_lookup:{state:'queued',number:'3390000000000000001'}});
  assert.equal(r.run('manualPending()'),true);assert.equal(r.run('canEdit()'),false);assert.equal(r.run('canCopy()'),true);
  r.run('state.batch.manual_lookup={state:"error",error:"다른 BL에서 정산 중"}');
  assert.equal(r.run('manualPending()'),false);assert.equal(r.run('canEdit()'),true);
});

test('a shipment with overlapping historical charges keeps receipts and holds invoice copying',()=>{
  const r=setup(saved());
  r.run('state.group={collision:"기존 청구 중복"}');
  assert.equal(r.run('canCopy()'),true);
  assert.equal(r.run('canCopyInvoice()'),false);
  r.run('state.group=null');
  assert.equal(r.run('canCopyInvoice()'),true);
});

test('order-level holds leave the verified normal subtotal and receipt available',()=>{
  const batch={...saved(),settled:true,summary:{invoice_count:2,invoice_total:'41250',held_count:1}};
  const r=setup(batch);
  assert.equal(r.run('groupAmount(state.batch)'),41250n);
  assert.equal(r.run('canCopyInvoice()'),true);
  r.run('renderSheetStatus(state.batch,{})');
  assert.equal(r.element('#sheet-state').textContent,'정상 청구 반영 완료');
  assert.match(r.element('#approval-help').textContent,/보류 1건.*청구에서 제외/);
});

test('staff sheet confirmation never becomes an automatic sheet receipt or collectible amount',()=>{
  const batch={...saved(),summary:{invoice_count:2,invoice_total:'41250'},manual_resolution:{kind:'sheet_confirmed',reason:'행 확인',resolved_at:'2026-12-04T04:00:00Z'}};
  const r=setup(batch);
  r.run('renderSheetStatus(state.batch,{})');
  assert.equal(r.element('#sheet-state').textContent,'시트 반영 수동 확인');
  assert.equal(r.element('#sheet-receipt').hidden,true);
  assert.equal(r.run('groupAmount(state.batch)'),null);
  assert.equal(r.run('canCopyInvoice()'),false);
});
