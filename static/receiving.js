const orders = document.querySelector('#receiving-orders');
const status = document.querySelector('#receiving-status');
const load = document.querySelector('#receiving-load');
const search = document.querySelector('#receiving-search');
const filters = document.querySelector('#receiving-filters');
const actions = document.querySelector('#receiving-actions');
const selection = document.querySelector('#receiving-selection');
const assess = document.querySelector('#receiving-assess');
const approve = document.querySelector('#receiving-approve');
const force = document.querySelector('#receiving-force');
const approval = document.querySelector('#receiving-confirm');
const apply = document.querySelector('#receiving-apply');
const progressDialog = document.querySelector('#receiving-progress');
const progressTitle = document.querySelector('#receiving-progress-title');
const progressOrder = document.querySelector('#receiving-progress-order');
const progressCount = document.querySelector('#receiving-progress-count');
const progressState = document.querySelector('#receiving-progress-state');
const outcomeDialog = document.querySelector('#receiving-outcome');
const photosDialog = document.querySelector('#receiving-photos');
const photoStatus = document.querySelector('#receiving-photo-status');
const empty = document.querySelector('#receiving-empty');
const number = new Intl.NumberFormat('ko-KR');
const time = new Intl.DateTimeFormat('ko-KR', {timeZone: 'Asia/Seoul', month: 'numeric', day: 'numeric',
  hour: '2-digit', minute: '2-digit', hourCycle: 'h23'});
const selected = new Set();
let rows = [];
let canAnalyze = false;
let canForce = false;
let busy = false;
let filter = 'all';
let photoRun = 0;
let confirming = [];
let forceApproval = false;

const el = (name, text) => {
  const node = document.createElement(name);
  if (text) node.textContent = text;
  return node;
};
const quantity = (value, unit = '개') => value == null ? '미확인' : number.format(value) +
  ({'个': '개', '件': '개', 'EA': '개', '套': '세트', '双': '켤레', '对': '쌍', '盒': '상자'}[unit] || unit);
function external(url, text) {
  const link = el('a', text);
  link.href = url;
  link.target = '_blank';
  link.rel = 'noopener noreferrer';
  return link;
}
function gallery(urls, caption, limit = urls.length) {
  const panel = el('div');
  panel.className = 'receiving-reference';
  const heading = el('div');
  heading.className = 'receiving-gallery-heading';
  heading.append(el('h4', caption));
  panel.append(heading);
  const images = el('div');
  images.className = 'receiving-gallery';
  for (const [index, url] of [...new Set(urls)].slice(0, limit).entries()) {
    const label = urls.length > 1 ? caption + ' ' + (index + 1) : caption;
    const link = external(url, urls.length > 1 ? (index + 1) + '번 원본 ↗' : '원본 열기 ↗');
    link.dataset.photo = index + 1;
    const img = el('img');
    img.alt = label;
    img.loading = 'lazy';
    img.referrerPolicy = 'no-referrer';
    img.addEventListener('error', () => img.replaceWith(el('span', '미리보기를 불러오지 못했습니다.')));
    img.src = url;
    link.prepend(img);
    images.append(link);
  }
  panel.append(images.childElementCount ? images : el('p', '등록된 이미지가 없습니다.'));
  return panel;
}
function openPhotos(urls, title, index = null) {
  photosDialog.querySelector('h2').textContent = title + ' ' + urls.length + '장';
  const images = gallery(urls, title).querySelector('.receiving-gallery');
  photosDialog.querySelector('#receiving-photos-list').replaceChildren(images);
  photosDialog.showModal();
  const chosen = index && images.querySelector('[data-photo="' + index + '"]');
  if (chosen) {
    chosen.classList.add('receiving-photo-selected');
    chosen.scrollIntoView({block: 'nearest'});
  }
}
function previewGallery(urls, title, limit) {
  const panel = gallery(urls, title, limit);
  if (urls.length > limit) {
    const more = el('button', '전체 ' + urls.length + '장 보기');
    more.type = 'button';
    more.className = 'receiving-photo-action';
    more.setAttribute('aria-haspopup', 'dialog');
    more.addEventListener('click', () => openPhotos(urls, title));
    panel.querySelector('.receiving-gallery-heading').append(more);
  }
  return panel;
}
function compactMemos(data) {
  const notes = el('div');
  notes.className = 'receiving-notes';
  for (const [label, text] of [['담당자 메모', data.managerMemo], ['관리자 메모', data.adminMemo]]) {
    const note = el('details');
    const heading = el('summary');
    heading.append(el('strong', label), el('span', text || '없음'));
    note.append(heading, el('p', text || '없음'));
    notes.append(note);
  }
  return notes;
}
function orderNumberButton(id) {
  const copy = el('button', id);
  const feedback = el('span', '복사');
  copy.type = 'button';
  copy.className = 'receiving-copy';
  copy.setAttribute('aria-label', '1688 주문번호 ' + id + ' 복사');
  feedback.setAttribute('aria-live', 'polite');
  copy.append(feedback);
  copy.addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(id);
      feedback.textContent = '복사됨';
    } catch {
      feedback.textContent = '복사 실패';
    }
  });
  return copy;
}
function optionTable(options, source, review, photos) {
  const table = el('table');
  table.className = 'receiving-option-table';
  table.createCaption().textContent = '옵션별 입고 확인';
  const headings = table.createTHead().insertRow();
  const basis = {original: '1688 주문수량', jungpan: '중판 주문수량', registered: '중판 등록수량'}[source];
  for (const label of ['옵션', basis, '입고수량', '판정·근거']) {
    const heading = el('th', label);
    heading.scope = 'col';
    headings.append(heading);
  }
  const body = table.createTBody();
  for (const [index, option] of options.entries()) {
    const row = body.insertRow();
    row.insertCell().textContent = option.option || '옵션 미등록';
    const hasBreakdown = source !== 'registered';
    const unit = option.unit || (review.source === 'direct' ? review.unit : undefined);
    row.insertCell().textContent = hasBreakdown ? quantity(option.quantity, unit) :
      (option.quantity == null || option.quantity === '' ? '미확인' : option.quantity + '개');
    const check = hasBreakdown ? review.optionChecks?.[index] : null;
    const received = hasBreakdown ? (check ? check.receivedQuantity : review.optionQuantities?.[index]) : null;
    const visible = hasBreakdown && (check?.visible ?? (review.optionStatus === 'confirmed'));
    row.insertCell().textContent = quantity(received, unit);
    const mismatch = received != null && received !== option.quantity;
    const kind = mismatch ? 'hold' : visible && received != null ? 'normal' : visible ? 'pending' : 'unknown';
    const verdict = mismatch ? '수량 불일치' : visible && received != null ? '일치' : visible ? '실물 확인' : '실물 미확인';
    const flag = el('span', verdict);
    flag.className = 'receiving-result ' + kind;
    const outcome = row.insertCell();
    outcome.append(flag);
    const evidence = check?.photos?.filter(n => Number.isInteger(n) && n >= 1 && n <= photos.length);
    if (evidence?.length) {
      const button = el('button', '실사 ' + evidence.join('·'));
      button.type = 'button';
      button.className = 'receiving-photo-action';
      button.setAttribute('aria-haspopup', 'dialog');
      button.addEventListener('click', () => openPhotos(photos, '입고 실사', evidence[0]));
      outcome.append(button);
    }
  }
  return table;
}
function renderEvidence(container, data, review) {
  const identifiers = el('div');
  identifiers.className = 'receiving-identifiers';
  identifiers.append(el('span', '1688 주문번호'));
  const ids = new Set(data.products.map(product => product.order1688).filter(Boolean));
  for (const id of ids) identifiers.append(orderNumberButton(id));
  if (!ids.size) identifiers.append(el('p', '미등록'));
  container.replaceChildren(compactMemos(data));
  if (review.evidence || review.memoStatus === 'manual') container.append(reviewEvidence(review));
  container.append(identifiers);
  const purchase = data.purchaseOptions || [];
  const options = purchase.length ? purchase : data.jungpanOptions || [];
  const optionSource = purchase.length ? 'original' : 'jungpan';
  const trackings = new Set(data.products.map(product => product.tracking));
  const combinedOptions = trackings.size > 1 && options.length;
  for (const tracking of trackings) {
    const products = data.products.filter(p => p.tracking === tracking);
    const shipment = data.shipments[tracking];
    const photos = shipment?.photos || [];
    const heading = el('h3', '트래킹번호');
    heading.className = 'receiving-tracking';
    heading.append(el('strong', tracking || '미등록'));
    container.append(heading);
    const comparison = el('div');
    comparison.className = 'receiving-comparison';
    const shownOptions = !combinedOptions && options.length ? options : products;
    const references = shownOptions.some(p => p.reference) ? shownOptions : products;
    comparison.append(previewGallery([...new Set(references.map(p => p.reference).filter(Boolean))],
      references === products ? '1688 이미지 · 중판 등록' : purchase.length ? '1688 옵션 이미지' : '중판 옵션 이미지', 3),
      previewGallery(photos, '입고 실사', 3));
    container.append(comparison);
    if (shipment?.url) container.append(external(shipment.url, '중판 실사 전체 열기 ↗'));
    if (!combinedOptions) container.append(optionTable(shownOptions, options.length ? optionSource : 'registered', review, photos));
  }
  if (combinedOptions) container.append(optionTable(options, optionSource, {}, []));
}
async function request(url, method = 'GET', body) {
  const options = {method, cache: 'no-store', signal: AbortSignal.timeout(method === 'POST' ? 85000 : 50000)};
  if (method === 'POST') {
    const csrf = document.cookie.split('; ').find(part => part.startsWith('csrftoken='))?.split('=')[1] || '';
    options.headers = {'X-CSRFToken': csrf};
    if (body) {
      options.headers['Content-Type'] = 'application/json';
      options.body = JSON.stringify(body);
    }
  }
  const response = await fetch(url, options);
  const result = await response.json().catch(() => null);
  if (!response.ok || !result) {
    const error = Error(result?.error || '검수 요청을 완료하지 못했습니다.');
    error.status = response.status;
    throw error;
  }
  return result;
}

function statusFor(row) {
  const review = row.review;
  if (['queued', 'uncertain', 'sending', 'failed', 'changed', 'sync_pending', 'syncing'].includes(review.shippingState)) return 'hold';
  if (row.photoStatus === 'missing') return 'missing';
  if (review.status !== 'pending') return review.status;
  return row.photoStatus === 'available' ? 'pending' : row.photoStatus === 'checking' ? 'checking' : 'unknown';
}

function eligible(row, action) {
  const review = row.review;
  if (['queued', 'sending', 'uncertain', 'sent', 'sync_pending', 'syncing'].includes(review.shippingState)) return false;
  if (action === 'force') return canForce && Boolean(row.orderVersion);
  if (row.photoStatus === 'missing') return false;
  if (action === 'approve') return review.status === 'normal' && Boolean(review.revision) && review.shippingAvailable !== false;
  return canAnalyze && row.photoStatus === 'available' && (review.canInspectPhotos ?? review.canReview);
}

function reviewEvidence(review) {
  const panel = el('div');
  panel.className = 'receiving-proof';
  const checks = [
    ['수량', review.quantityStatus === 'matched' ? '일치' : review.quantityStatus === 'different' ? '불일치' : '미확인', 'quantity'],
    ['옵션 실물', review.optionStatus === 'confirmed' ? '확인' : '미확인', 'options'],
    ['원산지', review.originStatus === 'confirmed' ? '확인' : '미확인', 'origin'],
  ];
  if (review.conditionIssue) {
    checks.push(['상품 상태', review.conditionIssue === 'damage' ? '파손 확인' : '오염 확인', 'condition']);
  }
  if (review.memoReference && review.memoStatus !== 'manual') {
    checks.push(['메모', '참고', 'condition']);
  } else if (['confirmed', 'manual'].includes(review.memoStatus)) {
    checks.push(['메모 요청', review.memoStatus === 'confirmed' ? '확인' : '확인 필요', 'condition']);
  }
  for (const [name, label, key] of checks) {
    const line = el('div');
    const photos = review.evidence?.[key];
    line.append(el('span', name), el('strong', label));
    if (photos?.length) line.append(el('small', '실사 ' + photos.join(', ')));
    panel.append(line);
  }
  return panel;
}

function reviewSummary(row) {
  const data = row.review;
  const summary = el('div');
  summary.className = 'receiving-review-summary';
  summary.dataset.review = '';
  const metrics = el('dl');
  metrics.className = 'receiving-metrics';
  let received = quantity(data.receiptQuantity, data.unit);
  let receiptSource = data.source === 'direct' ? '실사 직접 확인' : '입고 실사 확인';
  if (data.shipmentQuantity != null) {
    received = '총 ' + quantity(data.shipmentQuantity, data.unit);
    receiptSource = '합산 · 주문별 미확인';
  } else if (data.receiptQuantity == null) {
    received = quantity(data.registeredQuantity, data.unit);
    receiptSource = data.registeredQuantity == null ? '수량 근거 없음' : '중판 등록 · 실사 미확인';
  }
  for (const [label, value, source] of [
    ['주문수량', quantity(data.orderQuantity, data.unit), data.orderSource || '중판 주문 기준'],
    ['입고수량', received, receiptSource],
  ]) {
    const metric = el('div');
    const content = el('dd', value);
    content.append(el('small', source));
    metric.append(el('dt', label), content);
    metrics.append(metric);
  }

  const verdict = el('div');
  verdict.className = 'receiving-verdict';
  const kind = statusFor(row);
  const labels = {normal: '정상 입고', hold: '확인 필요', missing: '실사 미업로드',
    pending: canAnalyze ? '검수 대기' : '실사 검수 연결 필요', checking: '실사 확인 중', unknown: '실사 상태 미확인'};
  const badge = el('strong', data.shippingState === 'sync_pending' ? '소싱라이프 확인 필요' : labels[kind]);
  badge.className = 'receiving-result ' + kind;
  const reason = data.shippingNote || ({
    normal: '수량 일치 · 옵션 실물 및 원산지 확인',
    missing: '중판 실사보기 버튼 없음',
    pending: canAnalyze ? '주문을 선택해 실사 검수를 실행해 주세요.' : '실사가 등록됐습니다. 자동 검수 연결을 확인해 주세요.',
    checking: '',
    unknown: '사진·메모에서 등록 여부를 확인해 주세요.',
  }[kind] ?? data.reason);
  const line = el('div');
  line.className = 'receiving-verdict-line';
  line.append(badge);
  if (data.memoReference && data.memoStatus !== 'manual') {
    line.append(el('span', '메모 참고'));
  } else if (data.memoStatus === 'confirmed' || (data.memoStatus === 'manual' && kind !== 'missing')) {
    line.append(el('span', data.memoStatus === 'confirmed' ? '메모 요청 확인' : '메모 확인 필요'));
  }
  verdict.append(line);
  if (reason) verdict.append(el('p', reason));
  if (data.reviewedAt) verdict.append(el('small', '저장됨 · ' + time.format(new Date(data.reviewedAt))));
  if (['uncertain', 'sync_pending'].includes(data.shippingState)) {
    const syncOnly = data.shippingState === 'sync_pending';
    const recheck = el('button', syncOnly ? '소싱라이프 연동 재시도' : '전환 결과 확인');
    recheck.type = 'button';
    recheck.disabled = busy;
    recheck.className = 'receiving-recheck';
    recheck.addEventListener('click', () => approveOrders([row], {verifyOnly: !syncOnly, syncOnly}));
    verdict.append(recheck);
  }
  summary.append(metrics, verdict);
  return summary;
}

function syncChoice(item, row) {
  const target = item.querySelector('.receiving-choice');
  const selectable = ['approve', 'force', 'inspect'].some(action => eligible(row, action));
  if (!selectable) selected.delete(row.id);
  let choice = target.firstElementChild;
  if (!choice) {
    choice = el('input');
    choice.type = 'checkbox';
    choice.addEventListener('change', () => {
      if (choice.checked) selected.add(row.id);
      else selected.delete(row.id);
      updateOverview();
    });
    target.append(choice);
  }
  choice.setAttribute('aria-label', '주문 ' + row.id + ' 선택');
  choice.checked = selected.has(row.id);
  choice.disabled = busy || !selectable;
}

function shippingBatch(action) {
  const batch = rows.filter(row => selected.has(row.id));
  return batch.every(row => eligible(row, action)) ? batch : [];
}

function updateOverview() {
  filters.hidden = !rows.length;
  for (const button of filters.querySelectorAll('button')) {
    const key = button.dataset.filter;
    button.querySelector('b').textContent = number.format(key === 'all' ? rows.length :
      rows.filter(row => statusFor(row) === key).length);
    button.setAttribute('aria-pressed', String(filter === key));
  }
  const reviewCount = rows.filter(row => selected.has(row.id) && eligible(row, 'inspect')).length;
  const readyCount = shippingBatch('approve').length;
  const forceCount = readyCount ? 0 : shippingBatch('force').length;
  actions.hidden = !selected.size;
  selection.textContent = selected.size + '건 선택';
  assess.hidden = !reviewCount;
  assess.disabled = busy;
  assess.textContent = '실사 검수 ' + reviewCount + '건';
  approve.hidden = !readyCount;
  approve.disabled = busy;
  approve.textContent = '출고대기 승인 ' + readyCount + '건';
  force.hidden = !forceCount;
  force.disabled = busy;
  force.textContent = '강제 출고대기 ' + forceCount + '건';
}

function filterRows() {
  const term = search.value.trim().normalize('NFC');
  let shown = 0;
  for (const row of rows) {
    const item = orders.querySelector('[data-order="' + row.id + '"]');
    if (!item) continue;
    item.hidden = !item.dataset.search.includes(term) || (filter !== 'all' && statusFor(row) !== filter);
    if (!item.hidden) shown++;
  }
  empty.hidden = shown > 0 || !rows.length;
  document.querySelector('#receiving-columns').hidden = !shown;
}

function updateRow(item, row) {
  item.querySelector('[data-review]').replaceWith(reviewSummary(row));
  item.querySelector('details').hidden = ['sync_pending', 'syncing'].includes(row.review.shippingState);
  syncChoice(item, row);
}

function render() {
  orders.replaceChildren(...rows.map(row => {
    const item = el('li');
    item.dataset.order = row.id;
    item.dataset.search = (row.recipient + ' ' + row.id).normalize('NFC');
    const identity = el('div');
    identity.className = 'receiving-identity';
    const target = el('div');
    target.className = 'receiving-choice';
    const orderText = el('div');
    orderText.append(external(row.url, row.id + ' ↗'), el('span', row.recipient || '수취인 미확인'));
    if (row.sameName > 1) orderText.append(el('small', '같은 수취인명 ' + row.sameName + '건'));
    identity.append(target, orderText);

    const details = el('details');
    details.hidden = ['sync_pending', 'syncing'].includes(row.review.shippingState);
    details.append(el('summary', '사진·메모'));
    const content = el('div');
    content.className = 'receiving-details';
    details.append(content);
    let loading = false;
    details.addEventListener('toggle', async () => {
      if (!details.open || loading) return;
      const previousDetails = row.details;
      const previousReview = row.review;
      loading = true;
      content.textContent = '중판 실사와 구매 정보를 불러오는 중입니다.';
      try {
        const data = await request('/receiving/api/orders/' + row.id + '/');
        if (!item.isConnected) return;
        if (row.details === previousDetails) {
          row.details = data;
          row.photoStatus = data.photoStatus || row.photoStatus;
          if (data.review && row.review === previousReview && !row.review.shippingNote) row.review = data.review;
        }
        updateRow(item, row);
        renderEvidence(content, row.details, row.review);
        updateOverview();
        filterRows();
      } catch (error) {
        content.textContent = error.message + ' 닫았다가 다시 열어 주세요.';
      } finally {
        loading = false;
      }
    });
    item.append(identity, reviewSummary(row), details);
    syncChoice(item, row);
    return item;
  }));
  filterRows();
}

async function checkUploads(run) {
  const ids = rows.map(row => row.id);
  if (!ids.length) return;
  photoStatus.hidden = false;
  photoStatus.textContent = '실사 등록 여부를 확인하고 있습니다.';
  for (let start = 0; start < ids.length; start += 20) {
    if (run !== photoRun) return;
    const batch = ids.slice(start, start + 20);
    let states = {};
    try {
      const query = new URLSearchParams({orders: batch.join(',')});
      states = (await request('/receiving/api/photos/?' + query)).photos;
    } catch {
      // The detail remains available when an upload check fails.
    }
    if (run !== photoRun) return;
    for (const id of batch) {
      const row = rows.find(record => record.id === id);
      if (!row || row.details) continue;
      row.photoStatus = states?.[id] || (row.review.evidence ? 'available' : 'unknown');
      updateRow(orders.querySelector('[data-order="' + id + '"]'), row);
    }
    filterRows();
    updateOverview();
  }
  photoStatus.hidden = true;
}

function setBusy(value) {
  busy = value;
  load.disabled = value;
  for (const item of orders.children) {
    const row = rows.find(record => record.id === item.dataset.order);
    if (row) syncChoice(item, row);
  }
  for (const button of orders.querySelectorAll('.receiving-recheck')) button.disabled = value;
  updateOverview();
}

search.addEventListener('input', filterRows);
filters.addEventListener('click', event => {
  const button = event.target.closest('[data-filter]');
  if (!button) return;
  filter = button.dataset.filter;
  filterRows();
  updateOverview();
});

load.addEventListener('click', async () => {
  if (busy) return;
  setBusy(true);
  status.textContent = '중판 입고완료 주문을 확인하고 있습니다.';
  try {
    const data = await request('/receiving/api/orders/');
    ++photoRun;
    photoStatus.hidden = true;
    selected.clear();
    rows = data.orders.map(row => ({...row, photoStatus: row.review.evidence ? 'available' : 'checking'}));
    canAnalyze = data.photoReviewAvailable;
    canForce = data.forceShippingAvailable;
    filter = 'all';
    search.value = '';
    document.querySelector('#receiving-search-tools').hidden = !rows.length;
    render();
    status.textContent = rows.length ? '' : '입고완료 주문이 없습니다.';
    void checkUploads(photoRun);
  } catch (error) {
    status.textContent = error.message;
  } finally {
    setBusy(false);
  }
});

assess.addEventListener('click', async () => {
  const batch = rows.filter(row => selected.has(row.id) && eligible(row, 'inspect'));
  if (busy || !batch.length) return;
  setBusy(true);
  let saved = 0;
  for (const [index, row] of batch.entries()) {
    const item = orders.querySelector('[data-order="' + row.id + '"]');
    status.textContent = (index + 1) + ' / ' + batch.length + '건 실사를 검수하고 있습니다.';
    try {
      const data = await request('/receiving/api/orders/' + row.id + '/review/', 'POST');
      row.review = data.review;
      row.photoStatus = data.photoStatus || row.photoStatus;
      row.details = data.products ? data : row.details;
      selected.delete(row.id);
      updateRow(item, row);
      const details = item.querySelector('details');
      if (details.open && row.details) renderEvidence(details.lastElementChild, row.details, row.review);
      saved++;
    } catch (error) {
      row.review = {...row.review, reason: error.message, status: 'hold'};
      updateRow(item, row);
    }
  }
  filterRows();
  setBusy(false);
  status.textContent = saved + '건 검수 결과를 저장했습니다.' + (saved < batch.length ? ' 완료하지 못한 주문은 목록에서 확인해 주세요.' : '');
});

function showApproval(batch, forced = false) {
  if (busy || !batch.length) return;
  confirming = batch;
  forceApproval = forced;
  document.querySelector('#receiving-confirm-title').textContent = forced ? '강제 출고대기 확인' : '출고대기로 넘길 주문';
  document.querySelector('#receiving-confirm-description').textContent = forced ?
    '선택한 ' + confirming.length + '건을 담당자 판단으로 중판 출고대기로 넘깁니다.' :
    '아래 ' + confirming.length + '건을 중판에서 출고대기로 넘깁니다. 전환을 확인한 주문은 목록에서 빠집니다.';
  document.querySelector('#receiving-confirm-orders').replaceChildren(...confirming.map(row => {
    const item = el('li');
    item.append(el('strong', row.id), el('span', row.recipient || '수취인 미확인'),
      el('b', quantity(row.review.receiptQuantity, row.review.unit)));
    return item;
  }));
  apply.textContent = confirming.length + (forced ? '건 강제 출고대기로 넘기기' : '건 출고대기로 넘기기');
  approval.showModal();
}

approve.addEventListener('click', () => showApproval(shippingBatch('approve')));
force.addEventListener('click', () => showApproval(shippingBatch('force'), true));

apply.addEventListener('click', () => {
  const batch = confirming;
  confirming = [];
  approval.close();
  void approveOrders(batch, {force: forceApproval});
});

function showShippingOutcome(results, {verifyOnly, syncOnly}) {
  const sent = results.filter(result => result.state === 'sent');
  const linked = sent.filter(result => result.shippingResult?.sourcingStatus).length;
  const pending = results.filter(result => result.state === 'sync_pending').length;
  const other = results.length - sent.length - pending;
  const title = sent.length !== results.length ? '출고 처리 결과' :
    syncOnly ? '소싱라이프 연동 완료' : verifyOnly ? '출고 상태 확인 완료' : '출고대기 처리 완료';
  document.querySelector('#receiving-outcome-title').textContent = title;
  document.querySelector('#receiving-outcome-orders').replaceChildren(...results.map(result => {
    const item = el('li');
    const proof = result.shippingResult;
    const numbers = proof?.order1688Numbers || [];
    item.append(el('small', numbers.length ? '1688 주문번호' : '중판 주문번호'),
      el('strong', numbers.length ? numbers.join(', ') : result.id));
    const middle = proof?.jungpanStatus || (result.state === 'sent' ? '출고대기' : '');
    const sourcing = proof?.sourcingStatus || (result.state === 'sync_pending' ? '확인 필요' : '');
    const states = el('dl');
    for (const [label, value] of [['중판', middle], ['소싱라이프', sourcing]]) {
      if (!value) continue;
      const pair = el('div');
      pair.append(el('dt', label), el('dd', value));
      states.append(pair);
    }
    if (states.childElementCount) item.append(states);
    if (result.state !== 'sent' && result.message) item.append(el('p', result.message));
    return item;
  }));
  status.textContent = [
    linked ? '중판·소싱라이프 출고 처리 완료 ' + linked + '건' : '',
    sent.length > linked ? '중판 출고대기 확인 ' + (sent.length - linked) + '건' : '',
    pending ? '소싱라이프 연동 확인 필요 ' + pending + '건' : '',
    other ? '출고 상태 확인 필요 ' + other + '건' : '',
  ].filter(Boolean).join(' · ');
  outcomeDialog.showModal();
}

outcomeDialog.addEventListener('close', () => {
  status.tabIndex = -1;
  status.focus();
});

async function approveOrders(batch, {verifyOnly = false, force = false, syncOnly = false} = {}) {
  if (busy || !batch.length) return;
  setBusy(true);
  status.textContent = '';
  const results = [];
  progressTitle.textContent = syncOnly ? '소싱라이프 연동 중' : verifyOnly ? '출고 상태 확인 중' : '출고대기로 전환 중';
  try {
    for (const [index, row] of batch.entries()) {
      const item = orders.querySelector('[data-order="' + row.id + '"]');
      progressOrder.textContent = '중판 주문 ' + row.id;
      progressCount.textContent = (index + 1) + ' / ' + batch.length + '건';
      progressState.textContent = syncOnly ? '실사 링크와 소싱라이프 주문 상태를 확인하고 있습니다.' :
        '중판 출고 상태와 소싱라이프 연동을 확인하고 있습니다.';
      if (index === 0) progressDialog.showModal();
      selected.delete(row.id);
      try {
        const path = '/receiving/api/orders/' + row.id + '/approve/';
        const revision = verifyOnly ? (await request(path)).revision : force ? row.orderVersion : row.review.revision;
        let data = await request(path, 'POST', force ? {revision, force: true} : syncOnly ? {revision, syncOnly} : {revision, verifyOnly});
        const deadline = Date.now() + 120000;
        while (['queued', 'sending', 'syncing'].includes(data.state) && Date.now() < deadline) {
          progressState.textContent = data.message;
          await new Promise(resolve => setTimeout(resolve, 1500));
          data = await request(path);
        }
        results.push({...data, id: row.id});
        if (data.state === 'sent') {
          rows = rows.filter(order => order.id !== row.id);
          item.remove();
          continue;
        }
        row.review = {...row.review, shippingState: data.state, shippingNote: data.message, revision: data.revision || row.review.revision};
        if (data.state === 'changed') row.review = {...row.review, status: 'hold', canReview: canAnalyze, canInspectPhotos: canAnalyze};
      } catch (error) {
        const confirmedError = [400, 403, 404, 405, 409].includes(error.status);
        const state = syncOnly ? 'sync_pending' : confirmedError ? 'changed' : 'uncertain';
        results.push({id: row.id, state, message: error.message});
        row.review = {...row.review, shippingState: state, shippingNote: error.message};
        if (confirmedError) row.review = {...row.review, status: 'hold', canReview: false, canInspectPhotos: false};
      }
      updateRow(item, row);
    }
  } finally {
    if (progressDialog.open) progressDialog.close();
    setBusy(false);
  }
  if (results.some(result => result.state !== 'sent')) filter = 'all';
  filterRows();
  showShippingOutcome(results, {verifyOnly, syncOnly});
}
