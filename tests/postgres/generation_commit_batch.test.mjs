import assert from 'node:assert/strict';
import { after, before, test } from 'node:test';
import { readFile } from 'node:fs/promises';
import { openDatabase, migration, canonical, digest, receipt, generation, asRole, appendReceipt, appendGeneration } from './harness.mjs';

const NEW = 'public.selflearn_journal_commit_generation_v1';
const OLD = 'public.legacy_commit_generation_probe';
let db;
before(async () => {
  db = await openDatabase();
  const sql = await readFile(migration, 'utf8');
  const start = sql.indexOf('create function ' + NEW);
  await db.exec(sql.slice(start, sql.indexOf('end $$;', start) + 7).replace(NEW, OLD));
  await db.exec(`grant execute on function ${OLD}(text,text,text) to service_role`);
});
after(async () => { if (db) await db.close(); });

const call = async (fn, args) => (await db.query(`select ${fn}($1,$2,$3)::text as r`, args)).rows[0].r;
async function outcome(fn, steps) {
  await db.exec('begin; set local role service_role');
  const seen = [];
  try {
    for (const args of steps) {
      await db.exec('savepoint s');
      try { seen.push(await call(fn, args)); }
      catch (e) { seen.push(e.code + ':' + e.message); await db.exec('rollback to s'); }
    }
    seen.push((await db.query('select receipt_id,payload_json from selflearn_private.journal_receipts order by journal_seq')).rows);
    seen.push((await db.query('select object_id,receipts_json,rejections_json,ack_json from selflearn_private.journal_generation_commits order by journal_seq')).rows);
    return seen;
  } finally { await db.exec('rollback'); }
}
async function same(...steps) {
  const expected = await outcome(OLD, steps);
  assert.deepEqual(await outcome(NEW, steps), expected);
  return expected;
}
async function gen(label, rows, extra = []) {
  const doc = generation(label, [...rows.map(r => r.source_receipt_id), ...extra]);
  await appendGeneration(db, doc);
  return doc.envelope_id;
}
const nest = n => { let v = 1; for (let i = 0; i < n; i++) v = [v]; return { deep: v }; };

test('batched commit matches the original ACK bytes, insert order and replay', async () => {
  const rows = Array.from({ length: 40 }, (_, i) => receipt('batch-' + i, { features: { note: 'caf\u00e9 \u{1F3C8}', i } })).reverse();
  await appendReceipt(db, rows[7]);
  const src = digest({ rejected: 1 });
  const id = await gen('batch', rows, [src]);
  const rej = canonical([{ source_receipt_id: src, reason: 'held' }]);
  const seen = await same([id, canonical(rows), rej], [id, canonical([...rows].reverse()), rej],
    [id, canonical(rows), canonical([{ source_receipt_id: src, reason: 'other' }])]);
  assert.equal(JSON.parse(seen[0]).receipts[7].status, 'duplicate');
  assert.equal(seen[2], 'PT409:generation_commit_conflict');
});

test('batched commit takes the fast path without per-row append calls', async () => {
  const rows = [receipt('fast-a'), receipt('fast-b')];
  const id = await gen('fast', rows);
  await db.exec('begin');
  try {
    const def = (await db.query("select pg_get_functiondef('public.selflearn_journal_append_receipt_v1(text)'::regprocedure) d")).rows[0].d;
    await db.exec(def.replace(/AS \$function\$[\s\S]*\$function\$/, "AS $function$ begin raise exception 'legacy path'; end $function$"));
    await db.exec('set local role service_role');
    assert.equal(JSON.parse(await call(NEW, [id, canonical(rows), '[]'])).receipts.length, 2);
  } finally { await db.exec('rollback'); }
});

test('invalid, conflicting and boundary input keeps the original result', async () => {
  const a = receipt('edge-a'), b = receipt('edge-b'), stored = receipt('edge-stored');
  await appendReceipt(db, stored);
  const id = await gen('edge', [a, b]);
  const ok = canonical([a, b]);
  const forged = { ...b, receipt_id: stored.receipt_id };
  const cases = [
    [id, null, '[]'], [id, '', '[]'], [id, '[{', '[]'], [id, '{}', '[]'], [id, '[]', '[]'],
    [id, ' ' + ok, '[]'], [id, ok + ' ', '[]'], [id, '[' + canonical(a) + ', ' + canonical(b) + ']', '[]'],
    [id, ok, null], [id, ok, '[ ]'], [id, ok, '{}'], [id, ok, '[{}]'],
    [digest({ none: 1 }), ok, '[]'], [null, ok, '[]'], [digest({ none: 1 }), ok.replace('"version":1', '"version": 1'), '[]'],
    [id, canonical([a]), '[]'], [id, canonical([a, a]), '[]'], [id, canonical([a, { ...b, base_prob: 0.5 }]), '[]'],
    [id, canonical([a, forged]), '[]'], [id, canonical([a, { ...b, receipt_id: a.receipt_id }]), '[]'],
    [id, canonical([a, { ...b, domain: null }]), '[]'], [id, canonical([a, { ...b, domain: { x: 1 } }]), '[]'],
    [id, canonical([a, { ...b, domain: 'x'.repeat(5000) }]), '[]'], [id, '[' + canonical(a) + ',1]', '[]'],
    [id, '[' + canonical(a) + ',' + canonical(b).replace('{', '{"domain":"nfl",') + ']', '[]'],
    [id, ok.replace('edge-b', 'edge-\\u0000b'), '[]'], [id, ok.replace('"version":1', '"version":1e999'), '[]'],
    [id, ok.replace('"version":1', '"version":1.0'), '[]'],
  ];
  for (const args of cases) await same(args);
  const cid = await gen('conflict', [a, stored]);
  const clash = receipt('edge-stored', { first_seen_utc: '2026-09-01T12:02:00Z' });
  assert.equal((await same([cid, canonical([a, clash]), '[]']))[0], 'PT409:receipt_or_source_id_conflict');
  await same([cid, canonical([a, { ...stored, base_prob: 0.5 }]), '[]']);
  for (const n of [3, 6]) {
    const deep = receipt('deep-' + n, { features: nest(n) });
    await same([await gen('deep-' + n, [deep]), canonical([deep]), '[]']);
  }
  const wide = receipt('wide', { features: { brackets: '['.repeat(30) } });
  await same([await gen('wide', [wide]), canonical([wide]), '[]']);
});

test('batched commit keeps invoker rights, grants and timeout, and defers when the trigger is off', async () => {
  const row = (await db.query(`select prosecdef, proconfig, has_function_privilege('service_role',oid,'execute') s,
    has_function_privilege('anon',oid,'execute') a, has_function_privilege('authenticated',oid,'execute') u
    from pg_proc where oid='${NEW}(text,text,text)'::regprocedure`)).rows[0];
  assert.deepEqual(row, { prosecdef: false, proconfig: ['search_path=""'], s: true, a: false, u: false });
  for (const role of ['anon', 'authenticated']) {
    await assert.rejects(asRole(db, role, () => call(NEW, ['x', '[{}]', '[]'])), e => e.code === '42501');
  }
  const a = receipt('off');
  const id = await gen('off', [a]);
  await db.exec('begin; alter table selflearn_private.journal_receipts disable trigger journal_stamp; set local role service_role');
  try {
    await assert.rejects(call(NEW, [id, canonical([{ ...a, base_prob: 0.5 }]), '[]']), /receipt_hash_mismatch/);
  } finally { await db.exec('rollback'); }
});
