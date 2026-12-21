'use strict';
function createEvalPanelsUI({ document, request, epoch, unlocked, notice, refresh }) {
  const $ = id => document.getElementById(id);
  function el(tag, text, className) {
    const node = document.createElement(tag);
    if (text !== undefined && text !== null) node.textContent = String(text);
    if (className) node.className = className;
    return node;
  }
  function fmtNum(value, digits = 4) {
    return typeof value === 'number' && Number.isFinite(value) ? value.toFixed(digits) : '—';
  }
  function fmtPct(value) {
    return typeof value === 'number' && Number.isFinite(value) ? (value * 100).toFixed(1) + '%' : '—';
  }

  function renderMetricsBlock(container, title, metrics) {
    const card = el('div', null, 'eval-card');
    const head = el('div', null, 'eval-card-head');
    const pillClass = metrics.readiness === 'ready' ? 'pill ready' : 'pill';
    head.append(el('strong', title), el('span', metrics.readiness || 'unknown', pillClass));
    card.append(head);
    const grid = el('dl', null, 'eval-grid');
    const ciText = metrics.wilson_95_ci
      ? fmtPct(metrics.hit_rate) + ' [' + fmtPct(metrics.wilson_95_ci[0]) + ', ' + fmtPct(metrics.wilson_95_ci[1]) + ']'
      : '—';
    const items = [
      ['Total / Resolved', metrics.n_total + ' / ' + metrics.n_resolved + ' (' + metrics.n_scorable + ' scorable)'],
      ['Brier score', fmtNum(metrics.brier_score)],
      ['Log loss', fmtNum(metrics.log_loss)],
      ['ECE', fmtNum(metrics.ece)],
      ['Accuracy', fmtPct(metrics.accuracy)],
      ['Hit rate (95% CI)', ciText],
      ['Baseline Brier / Skill', fmtNum(metrics.baseline_brier) + ' / ' + fmtNum(metrics.brier_skill_score)],
    ];
    for (const [k, v] of items) {
      grid.append(el('dt', k), el('dd', v));
    }
    card.append(grid);
    if (metrics.readiness_reason) {
      card.append(el('p', metrics.readiness_reason, 'hint'));
    }
    container.append(card);
  }

  function renderEvaluation(data) {
    const out = $('eval-results');
    out.replaceChildren();
    renderMetricsBlock(out, 'Overall', data.overall);
    const domains = Object.entries(data.by_domain || {});
    if (domains.length) {
      out.append(el('h4', 'By domain'));
      for (const [dom, m] of domains) {
        renderMetricsBlock(out, dom, m);
      }
    }
  }

  function renderNFLEvaluation(data) {
    const out = $('nfl-eval-summary');
    const weeksEl = $('nfl-eval-weeks');
    out.replaceChildren();
    weeksEl.replaceChildren();

    const m = data.shadow_metrics || {};
    const cov = data.coverage || {};
    const apps = cov.applications || {};
    const ts = data.timestamps || {};

    $('nfl-eval-badge').textContent = 'Shadow only · corrections_mode: ' + (data.corrections_mode || 'off');
    $('nfl-eval-notice').textContent = data.notice || 'Shadow evaluation only.';

    const grid = el('dl', null, 'eval-grid');
    const ciText = m.wilson_95_ci
      ? fmtPct(m.hit_rate) + ' [' + fmtPct(m.wilson_95_ci[0]) + ', ' + fmtPct(m.wilson_95_ci[1]) + ']'
      : '—';
    const missingText = (cov.missing_weeks && cov.missing_weeks.length)
      ? 'Weeks ' + cov.missing_weeks.join(', ')
      : 'None between observed weeks';
    const rows = [
      ['Total receipts / games', (cov.total_receipts ?? 0) + ' receipts across ' + (cov.total_games_with_receipts ?? 0) + ' games'],
      ['Graded FINAL / VOID', (m.n_final ?? 0) + ' FINAL · ' + (m.n_void ?? 0) + ' VOID'],
      ['Shadow Brier score', fmtNum(m.brier_score)],
      ['Shadow log loss', fmtNum(m.log_loss)],
      ['Shadow accuracy', fmtPct(m.accuracy)],
      ['Shadow ECE', fmtNum(m.ece)],
      ['Hit rate (95% CI)', ciText],
      ['Missing capture weeks', missingText],
      ['Outcome apps (graded / 0-member)', (apps.games_complete_success ?? 0) + ' games graded · ' + (apps.games_no_supported_membership ?? 0) + ' games no_supported_membership (' + (apps.pending_apps ?? 0) + ' pending)'],
      ['Latest receipt / revision UTC', (ts.latest_receipt_utc || '—') + ' / ' + (ts.latest_revision_utc || '—')],
    ];
    for (const [k, v] of rows) {
      grid.append(el('dt', k), el('dd', v));
    }
    out.append(grid);

    const weeks = cov.by_week || [];
    if (!weeks.length) {
      weeksEl.textContent = 'No NFL receipts stored yet.';
      return;
    }
    const table = el('table', null, 'eval-table');
    const thead = el('thead');
    const headRow = el('tr');
    for (const col of ['Week', 'Status', 'Receipts', 'Games', 'FINAL', 'VOID', 'Brier', 'Accuracy']) {
      headRow.append(el('th', col));
    }
    thead.append(headRow);
    table.append(thead);
    const tbody = el('tbody');
    for (const w of weeks) {
      const tr = el('tr', null, w.status === 'missing_capture' ? 'row-gap' : '');
      tr.append(
        el('td', 'Week ' + w.nfl_week),
        el('td', w.status),
        el('td', w.receipts_stored),
        el('td', w.games_with_receipts),
        el('td', w.final_graded),
        el('td', w.void_graded),
        el('td', fmtNum(w.brier_score)),
        el('td', fmtPct(w.accuracy))
      );
      tbody.append(tr);
    }
    table.append(tbody);
    weeksEl.append(table);
  }

  async function loadEvaluation() {
    if (!unlocked()) return;
    const current = epoch();
    const params = new URLSearchParams();
    const dom = $('eval-domain').value.trim();
    const task = $('eval-task').value.trim();
    if (dom) params.set('domain', dom);
    if (task) params.set('task', task);
    const qs = params.toString() ? '?' + params.toString() : '';
    try {
      const data = await request('/api/evaluate' + qs);
      if (current !== epoch()) return;
      renderEvaluation(data);
    } catch (error) {
      if (current === epoch()) $('eval-results').textContent = error.message;
    }
  }

  async function loadNFLEvaluation() {
    if (!unlocked()) return;
    const current = epoch();
    try {
      const data = await request('/api/v1/nfl/evaluation');
      if (current !== epoch()) return;
      renderNFLEvaluation(data);
    } catch (error) {
      if (current === epoch()) $('nfl-eval-summary').textContent = error.message;
    }
  }

  $('lab-predict-form').addEventListener('submit', async event => {
    event.preventDefault();
    const button = event.submitter;
    button.disabled = true;
    const current = epoch();
    try {
      const dom = $('lab-domain').value.trim().toLowerCase() || 'general';
      const question = $('lab-question').value.trim();
      const prob = Number($('lab-prob').value);
      const model = $('lab-model').value.trim() || 'manual-v1';
      const now = Math.floor(Date.now() / 1000);
      const slug = dom.replace(/[^a-z0-9_-]/g, '') || 'q';
      const id = slug + '-' + crypto.randomUUID().slice(0, 12);
      const payload = {
        id,
        ts: now - 5,
        model_version: model,
        task: dom + '.binary',
        features: { question },
        prediction: { probability: prob },
        confidence: prob,
        horizon_s: 1,
        meta: { domain: dom, question },
      };
      const res = await request('/api/predictions', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      if (current !== epoch()) return;
      $('lab-outcome-id').value = res.id;
      $('lab-question').value = '';
      notice('Logged prediction ' + res.id + '.');
      await Promise.all([refresh(), loadEvaluation()]);
    } catch (error) {
      if (current === epoch()) notice(error.message, true);
    } finally {
      if (current === epoch()) button.disabled = !unlocked();
    }
  });

  $('lab-outcome-form').addEventListener('submit', async event => {
    event.preventDefault();
    const button = event.submitter;
    button.disabled = true;
    const current = epoch();
    try {
      const predId = $('lab-outcome-id').value.trim();
      const hit = $('lab-outcome-hit').value === 'true';
      const notes = $('lab-outcome-notes').value.trim();
      const payload = {
        prediction_id: predId,
        resolved_ts: Math.floor(Date.now() / 1000),
        realized: { hit },
        meta: notes ? { notes } : {},
      };
      await request('/api/outcomes', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      if (current !== epoch()) return;
      $('lab-outcome-notes').value = '';
      notice('Recorded outcome for ' + predId + '.');
      await Promise.all([refresh(), loadEvaluation()]);
    } catch (error) {
      if (current === epoch()) notice(error.message, true);
    } finally {
      if (current === epoch()) button.disabled = !unlocked();
    }
  });

  $('eval-filter-form').addEventListener('submit', async event => {
    event.preventDefault();
    await loadEvaluation();
  });

  $('calibrate-form').addEventListener('submit', async event => {
    event.preventDefault();
    const button = event.submitter;
    button.disabled = true;
    const current = epoch();
    try {
      const payload = {
        probability: Number($('cal-prob').value),
        method: $('cal-method').value,
      };
      const dom = $('cal-domain').value.trim();
      if (dom) payload.domain = dom;
      const result = await request('/api/calibrate', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      if (current !== epoch()) return;
      const box = $('cal-result');
      box.replaceChildren();
      const headline = 'Raw ' + fmtPct(result.raw_probability) + ' -> Calibrated ' + fmtPct(result.calibrated_probability) + ' (' + (result.applied ? result.method_used : 'not applied') + ')';
      const detail = result.reason + ' · n=' + result.sample_size + ' · Brier ' + fmtNum(result.brier_before) + ' -> ' + fmtNum(result.brier_after);
      box.append(el('strong', headline), el('p', detail, 'hint'));
    } catch (error) {
      if (current === epoch()) $('cal-result').textContent = error.message;
    } finally {
      if (current === epoch()) button.disabled = !unlocked();
    }
  });

  function reset() {
    for (const formId of ['lab-predict-form', 'lab-outcome-form', 'eval-filter-form', 'calibrate-form']) {
      const f = $(formId);
      if (f) f.reset();
    }
    $('eval-results').textContent = 'Unlock to compute live Brier score, log loss, and calibration across domains.';
    $('cal-result').textContent = 'Enter a raw probability after unlocking to test calibration.';
    $('nfl-eval-summary').textContent = 'Unlock to inspect NFL 2026 shadow evaluation and coverage.';
    $('nfl-eval-weeks').replaceChildren();
  }

  function load() {
    loadEvaluation();
    loadNFLEvaluation();
  }

  return { load, reset };
}
