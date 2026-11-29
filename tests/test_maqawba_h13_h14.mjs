import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const map = JSON.parse(readFileSync(new URL('../static/assets/fiber-map-data.json', import.meta.url), 'utf8'));
const html = readFileSync(new URL('../static/materials_inventory.html', import.meta.url), 'utf8');

function boxesFor(xbox, hub) {
  return map.boxes
    .filter(row => row.Area === 'Maqawba' && row['Related to XBOX'] === xbox && row.Hub === hub)
    .sort((a, b) => a.Line - b.Line || a.Splitter - b.Splitter);
}

test('Maqawba H13 on X1 and H13-H14 on X3 match the supplied schematics', () => {
  const x1H13 = boxesFor('X1', 'H13');
  const x3H13 = boxesFor('X3', 'H13');
  const x3H14 = boxesFor('X3', 'H14');

  assert.equal(x1H13.length, 4);
  assert.deepEqual(x1H13.map(row => row['Box code']), [1, 2, 3, 4].map(n => `H13-L1-S${n}`));
  assert.deepEqual(x1H13.map(row => row['Box type']), ['SUB BOX', 'SUB BOX', 'SUB BOX', 'END BOX']);
  assert.deepEqual(x1H13.map(row => [row['Real length m'], row['Cable length m']]), [[49, 80], [71, 100], [54, 80], [100, 150]]);

  assert.equal(x3H13.length, 14);
  assert.deepEqual([1, 2, 3, 4].map(line => x3H13.filter(row => row.Line === line).length), [4, 3, 3, 4]);
  assert.equal(x3H14.length, 16);
  assert.deepEqual([1, 2, 3, 4].map(line => x3H14.filter(row => row.Line === line).length), [4, 4, 4, 4]);
  for (const rows of [x3H13, x3H14]) {
    for (const line of [1, 2, 3, 4]) {
      const lineRows = rows.filter(row => row.Line === line).sort((a, b) => a.Splitter - b.Splitter);
      assert.equal(lineRows.at(-1)['Box type'], 'END BOX');
      assert.ok(lineRows.slice(0, -1).every(row => row['Box type'] === 'SUB BOX'));
    }
  }

  const addedBoxes = [...x1H13, ...x3H13, ...x3H14];
  assert.equal(addedBoxes.length, 34);
  assert.equal(addedBoxes.filter(row => row['Box type'] === 'SUB BOX').length, 25);
  assert.equal(addedBoxes.filter(row => row['Box type'] === 'END BOX').length, 9);
  assert.equal(new Set(addedBoxes.map(row => `${row['Related to XBOX']}|${row['Box code']}`)).size, 34);

  const routes = map.routes.filter(row => row.Area === 'Maqawba' && (
    (row['Related to XBOX'] === 'X1' && row['Route code'] === 'X1-H13') ||
    (row['Related to XBOX'] === 'X3' && ['X3-H13', 'H13-H14'].includes(row['Route code']))
  ));
  assert.deepEqual(routes.map(row => [row['Related to XBOX'], row['Route code'], row['Real length m'], row['Cable length m'], row['Material type']]), [
    ['X1', 'X1-H13', 407, 500, '4-coreCable_500m'],
    ['X3', 'X3-H13', 379, 500, '4-coreCable_500m'],
    ['X3', 'H13-H14', 239, 300, '4-coreCable_300m'],
  ]);
  assert.equal(addedBoxes.reduce((sum, row) => sum + row['Cable length m'], 0) + routes.reduce((sum, row) => sum + row['Cable length m'], 0), 3485);
});

test('Maqawba dashboard targets include the new design without changing actuals', () => {
  const plan = html.split('\n').find(row => row.includes("area:'Maqawba'"));
  assert.ok(plan);
  for (const expected of [
    'targetSubEndBox:468', 'targetHubBox:35', 'targetXbox:3', 'targetCableMeters:48045', 'targetUsers:3728',
    'dashboardCableTargetOverride:48045', 'dashboardSubEndTargetOverride:468', 'dashboardHubTargetOverride:35',
    'dashboardXboxTargetOverride:3', 'dashboardSingleCoreTargetOverride:468', 'dashboardUsersTargetOverride:3728',
    'dashboardCableMetersOverride:37765', 'dashboardSubEndOverride:408',
  ]) assert.ok(plan.includes(expected), `missing ${expected}`);
  assert.ok(!plan.includes('dashboardSingleCoreOverride:'), 'actual single-core count must remain based on rollout records');
});
