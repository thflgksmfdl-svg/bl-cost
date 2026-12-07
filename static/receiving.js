const orders = document.querySelector('#receiving-orders');
const status = document.querySelector('#receiving-status');
const load = document.querySelector('#receiving-load');
const search = document.querySelector('#receiving-search');
let rows = [];

const el = (name, text) => {
  const node = document.createElement(name);
  if (text) node.textContent = text;
  return node;
};
function external(url, text) {
  const link = el('a', text);
  link.href = url;
  link.target = '_blank';
  link.rel = 'noopener noreferrer';
  return link;
}
function gallery(urls, caption) {
  const panel = el('div');
  panel.className = 'receiving-reference';
  panel.append(el('h4', caption));
  const images = el('div');
  images.className = 'receiving-gallery';
  for (const [index, url] of [...new Set(urls)].entries()) {
    const label = urls.length > 1 ? caption + ' ' + (index + 1) : caption;
    const link = external(url, '원본 열기 ↗');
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
function orderNumberButton(number) {
  const copy = el('button', number + ' 복사');
  copy.type = 'button';
  copy.addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(number);
      copy.textContent = number + ' 복사됨';
    } catch {
      copy.textContent = number + ' · 복사 실패';
    }
  });
  return copy;
}
function renderEvidence(container, data) {
  const identifiers = el('div', '1688 오더넘버');
  identifiers.className = 'receiving-identifiers';
  const ids = new Set(data.products.map(product => product.order1688).filter(Boolean));
  for (const id of ids) identifiers.append(orderNumberButton(id));
  if (!ids.size) identifiers.append(el('p', '등록된 1688 오더넘버가 없습니다.'));
  const notes = el('div');
  notes.className = 'receiving-note';
  notes.append(el('p', '담당자메모  ' + (data.managerMemo || '없음')),
    el('p', '관리자 메모  ' + (data.adminMemo || '없음')));
  container.replaceChildren(identifiers);
  const trackings = new Set(data.products.map(product => product.tracking));
  for (const tracking of trackings) {
    const products = data.products.filter(p => p.tracking === tracking);
    const shipment = data.shipments[tracking];
    container.append(el('h3', tracking ? '트래킹 ' + tracking : '트래킹 미등록'));
    for (const p of products) {
      const line = [p.option, p.quantity && '주문 수량 ' + p.quantity].filter(Boolean).join(' · ');
      if (line) container.append(el('p', line));
    }
    const comparison = el('div');
    comparison.className = 'receiving-comparison';
    comparison.append(gallery(products.map(p => p.reference).filter(Boolean), '1688 이미지 · 중판 등록'),
      gallery(shipment?.photos || [], '입고 실사'));
    container.append(comparison);
    if (shipment?.url) container.append(external(shipment.url, '중판 실사 전체 열기 ↗'));
  }
  container.append(notes);
}
async function request(url) {
  const response = await fetch(url, {cache: 'no-store', signal: AbortSignal.timeout(50000)});
  const result = await response.json();
  if (!response.ok) throw Error(result.error || '주문을 읽지 못했습니다.');
  return result;
}
function render() {
  const term = search.value.trim().normalize('NFC');
  orders.replaceChildren(...rows.filter(row => (row.recipient + ' ' + row.id).normalize('NFC').includes(term)).map(row => {
    const item = el('li');
    const identity = el('div');
    identity.className = 'receiving-identity';
    identity.append(external(row.url, row.id + ' ↗'),
      el('span', (row.recipient || '수취인 미확인') + (row.sameName > 1 ? ' · 같은 수취인명 ' + row.sameName + '건' : '')));
    const details = el('details');
    details.append(el('summary', '사진 대조 · 메모'));
    const content = el('div');
    details.append(content);
    let loading = false;
    let loaded = false;
    details.addEventListener('toggle', async () => {
      if (!details.open || loading || loaded) return;
      loading = true;
      content.textContent = '중판 실사와 구매 정보를 불러오는 중입니다.';
      try {
        renderEvidence(content, await request('/receiving/api/orders/' + row.id + '/'));
        loaded = true;
      } catch (error) {
        content.textContent = error.message + ' 닫았다가 다시 열어 주세요.';
      } finally {
        loading = false;
      }
    });
    item.append(identity, details);
    return item;
  }));
}
search.addEventListener('input', render);
load.addEventListener('click', async () => {
  load.disabled = true;
  status.textContent = '중판 입고완료 주문을 확인하고 있습니다.';
  try {
    rows = (await request('/receiving/api/orders/')).orders;
    render();
    status.textContent = rows.length + '건 조회 · 사진 대조에서 실물과 메모를 확인하세요.';
  } catch (error) {
    status.textContent = error.message;
  } finally {
    load.disabled = false;
  }
});
