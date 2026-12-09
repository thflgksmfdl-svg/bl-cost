const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const test = require('node:test');

const source = fs.readFileSync(__dirname + '/../static/receiving.js', 'utf8');

test('one force confirmation includes every selected eligible order', () => {
  function element() {
    return {
      children: [], listeners: {}, hidden: true,
      get firstElementChild() { return this.children[0]; },
      addEventListener(name, fn) { this.listeners[name] = fn; },
      setAttribute() {},
      querySelectorAll() { return []; },
      append(...children) { this.children.push(...children); },
      replaceChildren(...children) { this.children = children; },
      showModal() { this.open = true; },
    };
  }
  const elements = new Map();
  function querySelector(key) {
    if (!elements.has(key)) elements.set(key, element());
    return elements.get(key);
  }
  const document = {querySelector, createElement: element};
  const run = code => vm.runInContext(code, context);
  const context = vm.createContext({document});
  run(source);
  run(`
    canForce = true;
    rows = [
      {id:'209901010001', orderVersion:'a', photoStatus:'missing', review:{status:'hold'}},
      {id:'209901010002', orderVersion:'b', review:{status:'normal', revision:'c'}},
      {id:'209901010003', orderVersion:'d', review:{status:'hold', shippingState:'uncertain'}},
    ];
    rows.forEach(row => syncChoice({querySelector: () => document.querySelector(row.id)}, row));
  `);
  const hold = querySelector('209901010001').firstElementChild;
  const normal = querySelector('209901010002').firstElementChild;
  const uncertain = querySelector('209901010003').firstElementChild;
  assert.ok(hold && normal);
  assert.equal(uncertain.disabled, true);

  normal.checked = true;
  normal.listeners.change();
  assert.equal(querySelector('#receiving-approve').hidden, false);
  assert.equal(querySelector('#receiving-force').hidden, true);

  hold.checked = true;
  hold.listeners.change();
  assert.equal(querySelector('#receiving-selection').textContent, '2건 선택');
  assert.equal(querySelector('#receiving-approve').hidden, true);
  const force = querySelector('#receiving-force');
  assert.equal(force.hidden, false);
  force.listeners.click();
  assert.equal(querySelector('#receiving-confirm').open, true);
  assert.deepEqual(Array.from(querySelector('#receiving-confirm-orders').children, li => li.children[0].textContent),
    ['209901010001', '209901010002']);
});
