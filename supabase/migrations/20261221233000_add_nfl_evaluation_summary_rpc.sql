-- Read-only aggregated NFL shadow evaluation and per-week coverage summary.
-- Runs inside PostgreSQL so hosted /api/v1/nfl/evaluation never times out on 30k+ receipts.
begin;

create or replace function public.selflearn_nfl_evaluation_summary_v1()
returns json
language sql
stable
security invoker
set search_path = ''
as $$
with latest_rev as (
  select distinct on (r.receipt_id)
    r.receipt_id,
    (r.payload_json::jsonb)->'resolution'->>'status' as status,
    case
      when ((r.payload_json::jsonb)->'resolution'->>'hit') = 'true' then true
      when ((r.payload_json::jsonb)->'resolution'->>'hit') = 'false' then false
      else null
    end as hit,
    r.stored_utc
  from selflearn_private.journal_revisions r
  order by r.receipt_id, r.journal_seq desc
),
receipt_rows as (
  select
    jr.receipt_id,
    (jr.payload_json::jsonb)->>'event_id' as event_id,
    case
      when ((jr.payload_json::jsonb)->>'served_prob') ~ '^[0-9]+(\.[0-9]+)?$'
        then ((jr.payload_json::jsonb)->>'served_prob')::double precision
      else null
    end as prob,
    ((jr.payload_json::jsonb)->>'event_start_utc')::timestamptz as kickoff_utc,
    ((((jr.payload_json::jsonb)->>'event_start_utc')::timestamptz at time zone 'America/New_York')::date - date '2026-09-08') / 7 + 1 as nfl_week,
    jr.stored_utc,
    lr.status as rev_status,
    lr.hit as rev_hit,
    lr.stored_utc as rev_stored_utc
  from selflearn_private.journal_receipts jr
  left join latest_rev lr on lr.receipt_id = jr.receipt_id
  where jr.domain = 'nfl'
),
scorable as (
  select
    nfl_week,
    prob,
    case when rev_hit then 1.0::double precision else 0.0::double precision end as y,
    rev_hit,
    least(greatest(prob, 1e-6::double precision), 1.0::double precision - 1e-6::double precision) as p_clip,
    least(9, greatest(0, pg_catalog.floor(prob * 10.0)::integer)) as bin_idx
  from receipt_rows
  where rev_status = 'FINAL'
    and rev_hit is not null
    and prob is not null
    and prob >= 0.0
    and prob <= 1.0
),
overall_agg as (
  select
    pg_catalog.count(*)::integer as total_receipts,
    pg_catalog.count(distinct event_id)::integer as total_games_with_receipts,
    pg_catalog.count(*) filter (where rev_status = 'FINAL' and rev_hit is not null)::integer as n_final,
    pg_catalog.count(*) filter (where rev_status = 'VOID')::integer as n_void,
    pg_catalog.count(*) filter (where rev_status = 'FINAL' and rev_hit = true)::integer as hits,
    pg_catalog.max(stored_utc) as latest_receipt_utc,
    pg_catalog.max(rev_stored_utc) as latest_revision_utc
  from receipt_rows
),
score_agg as (
  select
    pg_catalog.count(*)::integer as n_scorable,
    coalesce(pg_catalog.sum(pg_catalog.power(prob - y, 2)), 0.0)::double precision as sum_brier,
    coalesce(pg_catalog.sum(-(y * pg_catalog.ln(p_clip) + (1.0 - y) * pg_catalog.ln(1.0 - p_clip))), 0.0)::double precision as sum_log_loss,
    pg_catalog.count(*) filter (where (prob >= 0.5) = rev_hit)::integer as n_correct
  from scorable
),
bin_agg as (
  select
    bin_idx,
    pg_catalog.count(*)::integer as count,
    pg_catalog.sum(prob)::double precision as sum_prob,
    pg_catalog.sum(y)::double precision as sum_hit
  from scorable
  group by bin_idx
  order by bin_idx
),
week_agg as (
  select
    r.nfl_week::integer as nfl_week,
    pg_catalog.count(*)::integer as receipts_stored,
    pg_catalog.count(distinct r.event_id)::integer as games_with_receipts,
    pg_catalog.count(*) filter (where r.rev_status = 'FINAL' and r.rev_hit is not null)::integer as final_graded,
    pg_catalog.count(*) filter (where r.rev_status = 'VOID')::integer as void_graded,
    pg_catalog.count(*) filter (where r.rev_status = 'FINAL' and r.rev_hit = true)::integer as hits,
    pg_catalog.count(*) filter (where r.rev_status = 'FINAL' and r.rev_hit is not null and r.prob between 0.0 and 1.0)::integer as n_scorable,
    coalesce(pg_catalog.sum(pg_catalog.power(r.prob - case when r.rev_hit then 1.0 else 0.0 end, 2))
      filter (where r.rev_status = 'FINAL' and r.rev_hit is not null and r.prob between 0.0 and 1.0), 0.0)::double precision as sum_brier,
    coalesce(pg_catalog.sum(-(
      (case when r.rev_hit then 1.0 else 0.0 end) * pg_catalog.ln(least(greatest(r.prob, 1e-6), 1.0 - 1e-6))
      + (1.0 - case when r.rev_hit then 1.0 else 0.0 end) * pg_catalog.ln(1.0 - least(greatest(r.prob, 1e-6), 1.0 - 1e-6))
    )) filter (where r.rev_status = 'FINAL' and r.rev_hit is not null and r.prob between 0.0 and 1.0), 0.0)::double precision as sum_log_loss,
    pg_catalog.count(*) filter (where r.rev_status = 'FINAL' and r.rev_hit is not null and r.prob between 0.0 and 1.0 and (r.prob >= 0.5) = r.rev_hit)::integer as n_correct,
    pg_catalog.min(r.kickoff_utc) as min_kickoff_utc,
    pg_catalog.max(r.kickoff_utc) as max_kickoff_utc
  from receipt_rows r
  where r.nfl_week is not null
  group by r.nfl_week
  order by r.nfl_week
),
app_agg as (
  select
    pg_catalog.count(*)::integer as total_applications,
    pg_catalog.count(distinct a.game_id)::integer as distinct_games,
    pg_catalog.count(*) filter (where (res.result_json::jsonb)->>'complete_success' = 'true')::integer as complete_success_apps,
    pg_catalog.count(distinct a.game_id) filter (where (res.result_json::jsonb)->>'complete_success' = 'true')::integer as games_complete_success,
    pg_catalog.count(*) filter (
      where res.result_json is not null
        and coalesce(((res.result_json::jsonb)->'counts'->>'accepted_members')::integer, 0) = 0
    )::integer as no_supported_membership_apps,
    pg_catalog.count(distinct a.game_id) filter (
      where res.result_json is not null
        and coalesce(((res.result_json::jsonb)->'counts'->>'accepted_members')::integer, 0) = 0
    )::integer as games_no_supported_membership,
    pg_catalog.count(*) filter (where res.result_json is null)::integer as pending_apps,
    pg_catalog.max(a.registered_utc) as latest_application_utc,
    pg_catalog.max(res.recorded_utc) as latest_application_result_utc
  from selflearn_private.capture_applications_v2 a
  left join selflearn_private.capture_application_results_v2 res on res.application_id = a.application_id
)
select pg_catalog.json_build_object(
  'version', 1,
  'overall', (
    select pg_catalog.json_build_object(
      'total_receipts', o.total_receipts,
      'total_games_with_receipts', o.total_games_with_receipts,
      'n_final', o.n_final,
      'n_void', o.n_void,
      'hits', o.hits,
      'n_scorable', s.n_scorable,
      'sum_brier', s.sum_brier,
      'sum_log_loss', s.sum_log_loss,
      'n_correct', s.n_correct
    )
    from overall_agg o cross join score_agg s
  ),
  'calibration_bins', coalesce((
    select pg_catalog.json_agg(
      pg_catalog.json_build_object(
        'bin_idx', b.bin_idx,
        'count', b.count,
        'sum_prob', b.sum_prob,
        'sum_hit', b.sum_hit
      ) order by b.bin_idx
    )
    from bin_agg b
  ), '[]'::json),
  'by_week', coalesce((
    select pg_catalog.json_agg(
      pg_catalog.json_build_object(
        'nfl_week', w.nfl_week,
        'receipts_stored', w.receipts_stored,
        'games_with_receipts', w.games_with_receipts,
        'final_graded', w.final_graded,
        'void_graded', w.void_graded,
        'hits', w.hits,
        'n_scorable', w.n_scorable,
        'sum_brier', w.sum_brier,
        'sum_log_loss', w.sum_log_loss,
        'n_correct', w.n_correct,
        'min_kickoff_utc', case when w.min_kickoff_utc is not null then pg_catalog.to_char(w.min_kickoff_utc at time zone 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"') else null end,
        'max_kickoff_utc', case when w.max_kickoff_utc is not null then pg_catalog.to_char(w.max_kickoff_utc at time zone 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"') else null end
      ) order by w.nfl_week
    )
    from week_agg w
  ), '[]'::json),
  'applications', (
    select pg_catalog.json_build_object(
      'total_applications', a.total_applications,
      'distinct_games', a.distinct_games,
      'complete_success_apps', a.complete_success_apps,
      'games_complete_success', a.games_complete_success,
      'no_supported_membership_apps', a.no_supported_membership_apps,
      'games_no_supported_membership', a.games_no_supported_membership,
      'pending_apps', a.pending_apps
    )
    from app_agg a
  ),
  'timestamps', (
    select pg_catalog.json_build_object(
      'latest_receipt_utc', case when o.latest_receipt_utc is not null then pg_catalog.to_char(o.latest_receipt_utc at time zone 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"') else null end,
      'latest_revision_utc', case when o.latest_revision_utc is not null then pg_catalog.to_char(o.latest_revision_utc at time zone 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"') else null end,
      'latest_application_utc', case when a.latest_application_utc is not null then pg_catalog.to_char(a.latest_application_utc at time zone 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"') else null end,
      'latest_application_result_utc', case when a.latest_application_result_utc is not null then pg_catalog.to_char(a.latest_application_result_utc at time zone 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"') else null end
    )
    from overall_agg o cross join app_agg a
  )
);
$$;

revoke all on function public.selflearn_nfl_evaluation_summary_v1() from public, anon, authenticated;
grant execute on function public.selflearn_nfl_evaluation_summary_v1() to service_role;

commit;
