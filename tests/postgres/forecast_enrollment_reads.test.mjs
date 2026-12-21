import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import test from 'node:test';
import {appendGeneration, appendReceipt, asRole, canonical, commitGeneration, digest,
  generation, openObservedDatabase, receipt, rejectsCode} from './harness.mjs';

const load = name => readFile(new URL('../../supabase/migrations/' + name, import.meta.url), 'utf8');
const raw = async (db, args) => (await db.query(
  'select public.selflearn_journal_read_v1($1,$2,$3,$4,$5)::text value', args)).rows[0].value;
const read = (db, args) => asRole(db, 'service_role', () => raw(db, args));

test('forecast point reads retain legacy bytes and source receipt pages use the exact first-capture key', async () => {
  const db = await openObservedDatabase();
  try {
    await db.exec(await load('20261124143736_bound_shared_observed_journal_reads.sql'));
    const emptyStatus = ['status', null, null, 1, null];
    const empty = await read(db, emptyStatus);
    const first = receipt('first');
    const otherGame = receipt('other-game', {event_id: 'wrong-game'});
    const unrelated = receipt('unrelated');
    const otherDomain = receipt('other-domain', {domain: 'test', source_receipt_id: first.source_receipt_id});
    const otherTask = receipt('other-task', {task: 'test', source_receipt_id: otherGame.source_receipt_id});
    const document = generation('original-bytes', [first.source_receipt_id]);
    const pending = generation('not-yet-committed', []);
    await appendGeneration(db, document);
    await appendGeneration(db, pending);
    await commitGeneration(db, document.envelope_id, [first], []);
    for (const row of [otherGame, unrelated, otherDomain, otherTask]) await appendReceipt(db, row);
    const examples = [
      emptyStatus, ['status', null, '0', 5, '0'],
      ['object', document.envelope_id, null, 1, null], ['object', document.envelope_id, '1', 1, null],
      ['object', pending.envelope_id, null, 500, '1'], ['object', digest('missing'), null, 1, null],
      ['generation_ack', document.envelope_id, null, 1, null], ['generation_ack', pending.envelope_id, null, 1, null],
      ['generation_ack', document.envelope_id, '1', 1, '1'],
      ['receipt', first.receipt_id, null, 1, null], ['receipts', null, '2', 2, null], ['generations', null, null, 1, null],
    ];
    const before = [];
    for (const example of examples) before.push(await read(db, example));

    await db.exec(await load('20261221180819_bound_legacy_forecast_journal_reads.sql'));
    assert.equal(await read(db, examples[1]), empty);
    for (const [i, example] of examples.entries()) assert.equal(await read(db, example), before[i]);

    const key = canonical([first.source_receipt_id, otherGame.source_receipt_id, digest('unknown')].sort());
    const head = JSON.parse(await read(db, ['nfl_source_receipts', key, null, 1, null]));
    assert.deepEqual(head.rows.map(row => row.payload_json), [canonical(first)]);
    assert.equal(head.next_after, head.rows[0].journal_seq);
    const page = JSON.parse(await read(db, ['nfl_source_receipts', key, head.next_after, 1, head.watermark]));
    assert.deepEqual(page.rows.map(row => row.payload_json), [canonical(otherGame)]);
    assert.equal(page.next_after, null);
    assert.equal(page.watermark, head.watermark);
    const hidden = JSON.parse(await read(db, ['nfl_source_receipts', key, null, 256, '0']));
    assert.deepEqual(hidden, {version: 1, rows: [], next_after: null, watermark: '0'});
    for (const invalidKey of [null, '[]', '{}', '[null]', canonical(['invalid']),
      canonical([first.source_receipt_id, first.source_receipt_id])]) {
      await rejectsCode(() => read(db, ['nfl_source_receipts', invalidKey, null, 1, null]), 'PT422');
    }
    for (const role of ['anon', 'authenticated']) {
      await rejectsCode(() => asRole(db, role, () => raw(db, ['nfl_source_receipts', key, null, 1, null])), '42501');
    }
  } finally { await db.close(); }
});
