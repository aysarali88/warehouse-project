import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const html = readFileSync(new URL('../static/materials_inventory.html', import.meta.url), 'utf8');

function singleLineFunction(name) {
  const line = html.split(/\r?\n/).find(value => value.startsWith(`function ${name}(`));
  assert.ok(line, `${name} should be present`);
  return line;
}

function blockFunction(name) {
  const match = html.match(new RegExp(`function ${name}\\([^\\n]*\\)\\{[\\s\\S]*?\\n\\}`));
  assert.ok(match, `${name} should be present`);
  return match[0];
}

const context = vm.createContext({
  rolloutDashboardRows: rows => rows || [],
  wh: { rolloutDailyProgress: [], rolloutReportProgress: [] },
});

vm.runInContext([
  singleLineFunction('normalizeText'),
  singleLineFunction('canonicalRolloutReportArea'),
  singleLineFunction('sameRolloutReportArea'),
  singleLineFunction('canonicalAreaPdfMaterial'),
  singleLineFunction('rolloutCableLengthFromText'),
  blockFunction('rolloutAreaInstalledMetrics'),
  singleLineFunction('rolloutReportRows'),
  blockFunction('rolloutPivotData'),
  blockFunction('rolloutReportExcelSheets'),
  singleLineFunction('rolloutSpreadsheetXmlEscape'),
  singleLineFunction('rolloutSpreadsheetWorkbookXml'),
].join('\n'), context);

const sourceRows = [
  { Area: 'Mansoura', Date: '2026-12-01', status: 'Done', item: 'Cable', 'material type': 'Single-Core Distribution Cable_100.0m', actual: 2 },
  { Area: 'Al-Mansoura', Date: '2026-12-02', status: 'Completed', item: 'Cable', 'material type': 'Single-Core Distribution Cable_100m', actual: 3 },
  { Area: 'Mansoura', Date: '2026-12-01', status: 'Done', item: 'Sub Box', 'material type': 'SUB BOX', actual: 4 },
  { Area: 'Al-Mansoura', Date: '2026-12-02', status: 'Installed', item: 'Sub Box', 'material type': 'SUB BOX', actual: 5 },
  { Area: 'Mansoura', Date: '2026-12-01', status: 'Done', item: 'XBOX', 'material type': 'XBOX', actual: 1, related_to_xbox: 'X1' },
  { Area: 'Al-Mansoura', Date: '2026-12-02', status: 'Completed', item: 'XBOX', 'material type': 'XBOX', actual: 1, related_to_xbox: 'X1' },
  { Area: 'Tripoli Area', Date: '2026-12-02', status: 'Done', item: 'XBOX', 'material type': 'XBOX', actual: 1, related_to_xbox: 'X1' },
];
context.sourceRows = sourceRows;

test('Area PDF merges Mansoura aliases and adds their quantities', () => {
  const data = JSON.parse(vm.runInContext(`(()=>{const pivot=rolloutPivotData(sourceRows);return JSON.stringify({areas:pivot.areas,materials:pivot.materials.map(row=>({label:row.label,values:[...row.values.values()]}))})})()`, context));

  assert.deepEqual(data.areas, ['Al-Mansoura', 'Tripoli Area']);
  const cable = data.materials.find(row => row.label.includes('Cable'));
  const boxes = data.materials.find(row => row.label === 'SUB BOX');
  assert.ok(cable);
  assert.ok(boxes);
  assert.equal(cable.values[0], 5);
  assert.equal(boxes.values[0], 9);
});

test('decimal cable lengths normalize to the matching whole-meter cable label', () => {
  const values = JSON.parse(vm.runInContext(`JSON.stringify({distribution:canonicalAreaPdfMaterial('Single-Core Distribution Cable_100.0m'),distributionWhole:canonicalAreaPdfMaterial('Single-Core Distribution Cable_100m'),fourCore:canonicalAreaPdfMaterial('coreCable_80.0m-4'),fourCoreWhole:canonicalAreaPdfMaterial('coreCable_80m-4'),length:rolloutCableLengthFromText('Cable_150.0m')})`, context));

  assert.equal(values.distribution, 'Single-Core Distribution Cable_100m');
  assert.equal(values.distribution, values.distributionWhole);
  assert.equal(values.fourCore, '4-coreCable_80m');
  assert.equal(values.fourCore, values.fourCoreWhole);
  assert.equal(values.length, 150);
});

test('All Areas counts the same XBOX label once per area, not once globally', () => {
  const allMetric = JSON.parse(vm.runInContext('JSON.stringify(rolloutAreaInstalledMetrics("All Areas", sourceRows).xbox)', context));
  const mansouraMetric = JSON.parse(vm.runInContext('JSON.stringify(rolloutAreaInstalledMetrics("Al-Mansoura", sourceRows).xbox)', context));
  const sheets = JSON.parse(vm.runInContext("JSON.stringify(rolloutReportExcelSheets('All Areas', sourceRows))", context));

  assert.equal(allMetric, 2);
  assert.equal(mansouraMetric, 1);
  assert.ok(sheets[0].rows.some(row => row[0] === 'XBOX' && row[1] === 2));
  assert.ok(sheets[1].rows.some(row => row[0] === 'XBOX' && row[1] === 1 && row[2] === 1));
});

test('Area PDF Excel export contains the summary and both complete pivot tables', () => {
  const sheets = JSON.parse(vm.runInContext("JSON.stringify(rolloutReportExcelSheets('Al-Mansoura', sourceRows))", context));

  assert.deepEqual(sheets.map(sheet => sheet.name), ['Summary', 'Materials by Area', 'Boxes by Area']);
  assert.ok(sheets[0].rows.some(row => row[0] === 'Cable installed' && row[1] === 500));
  assert.ok(sheets[0].rows.some(row => row[0] === 'XBOX' && row[1] === 1));
  assert.ok(sheets[0].rows.some(row => row[0] === 'SUB BOX' && row[1] === 9));
  assert.ok(sheets[1].rows.some(row => row[0] === 'Single-Core Distribution Cable_100m' && row[1] === 5));
  assert.ok(sheets[2].rows.some(row => row[0] === 'Al-Mansoura' && row[3] === 9));
  assert.ok(sheets[2].rows.some(row => row[0] === 'Grand Total' && row[3] === 9));
});

test('Excel workbook XML escapes text while preserving numeric quantities', () => {
  const xml = vm.runInContext(`rolloutSpreadsheetWorkbookXml([{name:'Materials by Area',rows:[['Material','Al-Mansoura'],['Cable & box',2]]}])`, context);

  assert.match(xml, /<Workbook /);
  assert.match(xml, /ss:Name="Materials by Area"/);
  assert.match(xml, /Cable &amp; box/);
  assert.match(xml, /<Data ss:Type="Number">2<\/Data>/);
});

test('Area PDF report exposes the full Excel download action', () => {
  assert.match(html, /onclick="downloadRolloutReportExcel\(\)"[^>]*>تنزيل Excel/);
});
