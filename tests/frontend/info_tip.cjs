// 配置项 ⓘ 说明：标签旁有按钮、说明不铺在控件下面、点按弹出具体文案。
const { test } = require('node:test');
const assert = require('node:assert/strict');
const { loadUI } = require('./dom.cjs');

function byClass(node, className) {
  return node.walk().filter((el) => el.className.split(' ').includes(className));
}

test('settingsField 带 ⓘ 且不再渲染行内说明', () => {
  const ui = loadUI();
  const node = ui.run(`settingsField(
    {path: 'decision.refractory_seconds', label: '不应期（秒）', kind: 'number', hint: '默认 45 秒'},
    {decision: {refractory_seconds: 45}})`);
  const tips = byClass(node, 'info-tip');
  assert.equal(tips.length, 1);
  assert.match(tips[0].getAttribute('aria-label'), /不应期/);
  // 行内说明撤掉，页面不被说明文字撑高
  assert.equal(byClass(node, 'field-hint').length, 0);
  assert.doesNotMatch(node.textContent, /默认 45 秒/);
});

test('点 ⓘ 弹出具体说明，再点收起', async () => {
  const ui = loadUI();
  const node = ui.run(`settingsField(
    {path: 'decision.refractory_seconds', label: '不应期（秒）', kind: 'number'},
    {decision: {refractory_seconds: 45}})`);
  ui.root.append(node);
  const btn = byClass(node, 'info-tip')[0];
  await btn.fire('click');
  const shown = byClass(ui.root, 'info-tooltip');
  assert.equal(shown.length, 1);
  assert.match(shown[0].textContent, /说完话后/);
  assert.match(shown[0].textContent, /被叫到时不受影响/);
  assert.equal(btn.getAttribute('aria-expanded'), 'true');
  await btn.fire('click');
  assert.equal(byClass(ui.root, 'info-tooltip').length, 0);
  assert.equal(btn.getAttribute('aria-expanded'), 'false');
});

test('没有文案时不渲染 ⓘ', () => {
  const ui = loadUI();
  const node = ui.run(`fieldLabel('随便什么', '')`);
  assert.equal(byClass(node, 'info-tip').length, 0);
});
