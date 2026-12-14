const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync('static/index.html', 'utf8');
const scripts = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].map(m => new vm.Script(m[1]));
let app;
const Vue = {
  createApp: options => ({mount() { app = options.setup(); }}),
  ref: value => ({value}), computed: get => ({get value() { return get(); }}),
  onMounted() {}, onUnmounted() {}, nextTick() {},
};
scripts.at(-1).runInNewContext({Vue, localStorage: {getItem: () => null}});
const {sortKey, sortAsc, nasdaq100List, sp500List, activeTab, macro} = app;

for (const key of new Set([...html.matchAll(/sortBy\('([^']+)'\)/g)].map(m => m[1]))) {
  sortKey.value = key;
  for (const asc of [true, false]) {
    sortAsc.value = asc;
    const values = [null, 4, undefined, 2, NaN, 2, Infinity, -1, 0];
    const rows = values.flatMap(value => [null, -1, 0, NaN, Infinity, 1].map(price => ({
      price, [key]: key === 'fee' && Number.isFinite(value) ? value + '%' : value
    })));
    for (let i = 0; i < rows.length; i++) {
      rows.push(rows.shift());
      nasdaq100List.value = Object.freeze([...rows]);
      app.sectorList.value = nasdaq100List.value;
      const priced = r => Number.isFinite(r.price) && r.price > 0;
      const numeric = r => parseFloat(r[key]);
      const valid = rows.filter(r => priced(r) && Number.isFinite(numeric(r)));
      const invalid = rows.filter(r => priced(r) && !Number.isFinite(numeric(r)));
      const ordered = valid.sort((a, b) => (asc ? 1 : -1) * (numeric(a) - numeric(b)));
      const expected = [...ordered, ...invalid, ...rows.filter(r => !priced(r))];
      for (const list of [app.sortedList, app.sortedSectorList]) {
        const actual = list.value;
        assert.equal(actual.length, rows.length);
        expected.forEach((row, j) => assert.equal(actual[j], row, key));
      }
    }
  }
}
for (const tab of ['nasdaq', 'sp500']) {
  activeTab.value = tab;
  for (const value of [null, 0, -1, 3]) {
    macro.value = tab === 'nasdaq' ? {avg_premium:value} : {sp500_avg_premium:value};
    assert.equal(app.activeAvgPremium.value, value);
    nasdaq100List.value = sp500List.value = [{price: 1, code: 'a', est_premium:value}];
    assert.equal(app.validActiveList.value.length, Number(value !== null));
    assert.equal(app.minPremiumCode.value, value === null ? null : 'a');
  }
}
app.arbSourceCode.value = 'a';
app.arbTargetCode.value = 'b';
for (const a of ['NDX', 'SPX', undefined, '']) for (const b of ['NDX', 'SPX', undefined, '']) {
  for (const premium of [0, 2, -2, null, NaN, Infinity]) for (const shares of [100, 0, -1, NaN, Infinity]) {
    nasdaq100List.value = [
      {code:'a', index_name:a, price:2, est_premium:premium},
      {code:'b', index_name:b, price:1, est_premium:1},
    ];
    app.arbShares.value = shares;
    const valid = a && a === b && Number.isFinite(premium);
    assert.equal(app.validNasdaq100List.value.length, Number(Number.isFinite(premium)) + 1);
    assert.equal(app.arbSpread.value, valid ? premium - 1 : null);
    assert.equal(app.arbProfitYuan.value, valid && shares === 100 ? 2 * (premium - 1) : null);
  }
}

for (const val of [null, undefined, NaN, Infinity, -2, 0, 2]) {
  const expected = Number.isFinite(val) ? (val > 0 ? '+' : '') + val.toFixed(2) + '%' : '--';
  assert.equal(app.formatPercentSign(val, '--'), expected);
}
