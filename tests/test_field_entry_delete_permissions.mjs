import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const html = readFileSync(new URL('../static/materials_inventory.html', import.meta.url), 'utf8');
const backend = readFileSync(new URL('../main.py', import.meta.url), 'utf8');
const editFunction = html.match(/async function openFieldEntryEdit\(id\)\{[^\n]+\}/)?.[0];
const deleteEndpoint = backend.match(/@app\.delete\("\/api\/warehouse\/rollout-field-entry\/\{record_id\}\"\)\s+def delete_rollout_field_entry[\s\S]*?(?=\n@app\.)/)?.[0];

test('requesters and admins see the Field Entry delete action', () => {
  assert.ok(editFunction, 'Field Entry edit function should exist');
  assert.match(editFunction, /deleteButton\.classList\.toggle\('hidden',!isAdmin\(\)&&roleKey\(\)!=='requester'\)/);
});

test('the delete API allows requesters while protecting confirmed rollout records', () => {
  assert.ok(deleteEndpoint, 'Field Entry delete endpoint should exist');
  assert.match(deleteEndpoint, /require_roles\(request,\s*"Requester",\s*"Admin"\)/);
  assert.match(deleteEndpoint, /reject_confirmed_rollout_edit\(db,\s*row\)/);
});
