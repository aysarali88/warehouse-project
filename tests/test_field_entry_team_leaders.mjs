import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const html = readFileSync(new URL('../static/materials_inventory.html', import.meta.url), 'utf8');
const lists = html.match(/const FIELD_TEAM_LEADERS=\[[\s\S]*?\];\s*const TRIPOLI_FIELD_TEAM_LEADERS=\[[\s\S]*?\];/)?.[0];
const cityKey = html.match(/function fieldEntryCityKey\(value\)\{[^\n]+\}/)?.[0];
const namesForCity = html.match(/function fieldTeamLeaderNamesForCity\(city\)\{[^\n]+\}/)?.[0];
const setOptions = html.match(/function setFieldTeamLeaderOptions\(id,current,cityOverride=''\)\{[^\n]+\}/)?.[0];

assert.ok(lists, 'city-specific team leader lists should be declared');
assert.ok(cityKey && namesForCity && setOptions, 'team leader option helpers should be present');

const tripoliNames = [
  'الياس', 'أشرف الغرياني', 'أيوب', 'براهيم', 'تاجوري', 'حسن',
  'زكريا', 'سراج الدين الصغير', 'عبد الرحمان سالم', 'عبد المهيمن',
  'عبدالرحمان لافي', 'عمر بوصاع',
];
const misurataNames = [
  'ابراهيم قاسم الحرار', 'احمد محمد القعود', 'احمد مصطفى الفايدي',
  'عبد الفتاح ادريس رحيم', 'مالك مختار تركي', 'ضرار يوسف الزعلوك',
  'احمد محمد الفايدي', 'مصطفى محمد قاسمية', 'مصطفى يوسف الهبالي', 'محمد رجب دعمان',
];

function makeContext() {
  const elements = new Map();
  for (const [fieldId, listId] of [
    ['feTeamLeader', 'feTeamList'],
    ['feeTeamLeader', 'feeTeamList'],
    ['mapEntryTeamLeader', 'mapEntryTeamList'],
  ]) {
    elements.set(fieldId, { value: '' });
    elements.set(listId, { innerHTML: '' });
  }
  const context = vm.createContext({
    document: { getElementById: id => elements.get(id) || null },
    normalizeText: value => String(value || '').toLowerCase().replace(/[^\p{L}\p{N}]+/gu, ''),
    esc: value => String(value),
  });
  vm.runInContext([lists, cityKey, namesForCity, setOptions].join('\n'), context);
  return { context, elements };
}

test('Tripoli and Misurata keep separate team leader lists', () => {
  const { context } = makeContext();
  const result = JSON.parse(vm.runInContext(`JSON.stringify({
    tripoli: fieldTeamLeaderNamesForCity('Tripoli'),
    misurata: fieldTeamLeaderNamesForCity('Misurata')
  })`, context));

  assert.deepEqual(result.tripoli, tripoliNames);
  assert.deepEqual(result.misurata, misurataNames);
});

test('new and edit Field Entry forms order city and area before supervisor and team leader', () => {
  const assertOrder = (scope, ids) => {
    const positions = ids.map(id => scope.indexOf(`id="${id}"`));
    assert.ok(positions.every(position => position >= 0), 'all expected form fields should exist');
    assert.ok(positions.every((position, index) => index === 0 || position > positions[index - 1]), 'form fields should follow the requested order');
  };
  const newFormStart = html.indexOf('<h3>New record</h3>');
  const newFormEnd = html.indexOf('id="feActivity"', newFormStart);
  const editFormStart = html.indexOf('id="fieldEntryEditScope"');
  const editFormEnd = html.indexOf('id="feeActivity"', editFormStart);
  assertOrder(html.slice(newFormStart, newFormEnd), ['feDate', 'feCity', 'feArea', 'feSupervisor', 'feTeamLeader']);
  assertOrder(html.slice(editFormStart, editFormEnd), ['feeDate', 'feeCity', 'feeArea', 'feeSupervisor', 'feeTeamLeader']);
});

test('changing city refreshes suggestions and clears a known leader from the other city', () => {
  const { context, elements } = makeContext();
  vm.runInContext("setFieldTeamLeaderOptions('feTeamLeader', undefined, 'Tripoli')", context);
  assert.match(elements.get('feTeamList').innerHTML, /أشرف الغرياني/);
  assert.doesNotMatch(elements.get('feTeamList').innerHTML, /احمد محمد القعود/);

  elements.get('feTeamLeader').value = 'الياس';
  vm.runInContext("setFieldTeamLeaderOptions('feTeamLeader', undefined, 'Misurata')", context);
  assert.equal(elements.get('feTeamLeader').value, '');
  assert.match(elements.get('feTeamList').innerHTML, /احمد محمد القعود/);
  assert.doesNotMatch(elements.get('feTeamList').innerHTML, /أشرف الغرياني/);
});

test('map entry options use the city attached to the selected map item', () => {
  const { context, elements } = makeContext();
  vm.runInContext("setFieldTeamLeaderOptions('mapEntryTeamLeader', '', 'Tripoli')", context);
  assert.match(elements.get('mapEntryTeamList').innerHTML, /سراج الدين الصغير/);
  assert.doesNotMatch(elements.get('mapEntryTeamList').innerHTML, /احمد محمد القعود/);
  assert.match(html, /setFieldTeamLeaderOptions\('mapEntryTeamLeader',saved\.teamLeader\|\|activeUser\|\|'',entry\.city\)/);
});

test('an explicitly empty current value clears stale text when opening a new entry', () => {
  const { context, elements } = makeContext();
  elements.get('mapEntryTeamLeader').value = 'الياس';
  vm.runInContext("setFieldTeamLeaderOptions('mapEntryTeamLeader', '', 'Misurata')", context);
  assert.equal(elements.get('mapEntryTeamLeader').value, '');
});
