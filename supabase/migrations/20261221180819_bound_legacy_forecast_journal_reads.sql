-- Keep legacy response bytes and watermark semantics while bounding hosted forecast intake reads.
begin;

create or replace function public.selflearn_journal_read_v1(p_view text,p_key text,p_after text,p_limit integer,p_watermark text)
returns json language plpgsql security invoker set search_path = '' as $$
declare
  ceiling bigint; committed_max bigint; after_seq bigint := 0; rows json; more boolean; next_id text;
  ids json; wanted text[];
begin
  if p_limit is null or p_limit not between 1 and 500 then raise sqlstate 'PT422' using message='invalid_page_limit'; end if;
  if p_after is not null then
    if p_after !~ '^(0|[1-9][0-9]{0,18})$' then raise sqlstate 'PT422' using message='invalid_page_cursor'; end if;
    after_seq := p_after::bigint;
  end if;
  committed_max := coalesce(selflearn_private.journal_legacy_tail_v1(),0);
  if p_watermark is null then
    ceiling := committed_max;
  else
    if p_watermark !~ '^(0|[1-9][0-9]{0,18})$' then raise sqlstate 'PT422' using message='invalid_read_watermark'; end if;
    ceiling := p_watermark::bigint;
    if ceiling>committed_max then raise sqlstate 'PT422' using message='future_read_watermark'; end if;
  end if;
  if after_seq > ceiling then raise sqlstate 'PT422' using message='cursor_after_watermark'; end if;
  if p_view='status' then
    return pg_catalog.json_build_object('version',1,'rows',pg_catalog.json_build_array(
      pg_catalog.json_build_object('schema_version',1,'backend','postgres','journal_seq',ceiling::text)),
      'next_after',null,'watermark',ceiling::text);
  end if;
  if p_view not in ('object','receipt','receipts','generation_ack','generations','resolution_history','revisions','latest_resolutions','nfl_source_receipts')
     or p_view is null then raise sqlstate 'PT422' using message='unsupported_journal_view'; end if;
  if p_view in ('object','receipt','generation_ack','resolution_history') and (p_key is null or p_key='') then
    raise sqlstate 'PT422' using message='journal_key_required';
  end if;
  if p_view='generations' and p_limit<>1 then raise sqlstate 'PT422' using message='generation_page_limit_is_one'; end if;
  -- These are primary-key lookups. Keep the generic UNION plan and all
  -- unrelated history out of the forecast intake request path.
  if p_view='object' then
    select pg_catalog.json_build_array(pg_catalog.json_build_object(
      'object_id',o.object_id,'kind',o.kind,'payload_json',o.payload_json,'journal_seq',o.journal_seq::text,
      'received_utc',pg_catalog.to_char(o.stored_utc at time zone 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"')))
      into rows from selflearn_private.journal_objects o
      where o.object_id=p_key and o.journal_seq>after_seq and o.journal_seq<=ceiling;
  elsif p_view='generation_ack' then
    select pg_catalog.json_build_array(pg_catalog.json_build_object('object_id',c.object_id,
      'ack_json',c.ack_json,'journal_seq',c.journal_seq::text)) into rows
      from selflearn_private.journal_generation_commits c
      where c.object_id=p_key and c.journal_seq>after_seq and c.journal_seq<=ceiling;
  elsif p_view='nfl_source_receipts' then
    ids:=selflearn_private.require_canonical_v1(p_key,32768);
    if pg_catalog.json_typeof(ids) is distinct from 'array'
       or pg_catalog.json_array_length(ids) not between 1 and 256
       or exists(select 1 from pg_catalog.json_array_elements(ids) id
         where pg_catalog.json_typeof(id) is distinct from 'string' or id#>>'{}' !~ '^sha256:[0-9a-f]{64}$') then
      raise sqlstate 'PT422' using message='invalid_nfl_source_receipt_ids';
    end if;
    select pg_catalog.array_agg(id order by id collate "C") into wanted
      from (select distinct value#>>'{}' id from pg_catalog.json_array_elements(ids)) unique_ids;
    if selflearn_private.canonical_json_v1(pg_catalog.to_json(wanted)) is distinct from p_key then
      raise sqlstate 'PT422' using message='nfl_source_receipt_ids_must_be_unique_sorted';
    end if;
    -- The table's unique (domain,task,source_receipt_id) constraint supplies
    -- the exact lookup. A matching source from any event must be returned so
    -- the adapter can detect changed immutable evidence.
    with bounded as materialized (
      select r.journal_seq,r.receipt_id,r.payload_json,r.stored_utc
        from selflearn_private.journal_receipts r
        where r.domain='nfl' and r.task='nfl.parlay_leg' and r.source_receipt_id=any(wanted)
          and r.journal_seq>after_seq and r.journal_seq<=ceiling
        order by r.journal_seq limit p_limit+1
    ), encoded as materialized (
      select r.journal_seq,pg_catalog.json_build_object('receipt_id',r.receipt_id,'payload_json',r.payload_json,
        'journal_seq',r.journal_seq::text,
        'received_utc',pg_catalog.to_char(r.stored_utc at time zone 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"')) item
        from bounded r
    ), measured as (
      select *,pg_catalog.row_number() over(order by journal_seq) row_number,
        pg_catalog.sum(pg_catalog.octet_length(item::text)+1) over(order by journal_seq) wire_bytes from encoded
    ), page as (
      select * from measured where wire_bytes<=6291456 or row_number=1 order by journal_seq limit p_limit
    )
    select coalesce((select pg_catalog.json_agg(item order by journal_seq) from page),'[]'::json),
      (select pg_catalog.count(*)>(select pg_catalog.count(*) from page) from bounded),
      (select pg_catalog.max(journal_seq)::text from page) into rows,more,next_id;
  end if;
  if p_view in ('object','generation_ack','nfl_source_receipts') then
    return pg_catalog.json_build_object('version',1,'rows',coalesce(rows,'[]'::json),
      'next_after',case when more then next_id else null end,'watermark',ceiling::text);
  end if;
  with candidates as (
    select r.journal_seq,pg_catalog.json_build_object('receipt_id',r.receipt_id,'payload_json',r.payload_json,
      'journal_seq',r.journal_seq::text,'received_utc',pg_catalog.to_char(r.stored_utc at time zone 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"')) item
      from selflearn_private.journal_receipts r where p_view='receipts' or (p_view='receipt' and r.receipt_id=p_key)
    union all
    select c.journal_seq,pg_catalog.json_build_object('object_id',c.object_id,'payload_json',o.payload_json,'ack_json',c.ack_json,
      'journal_seq',c.journal_seq::text,'recorded_utc',pg_catalog.to_char(c.stored_utc at time zone 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"'))
      from selflearn_private.journal_generation_commits c join selflearn_private.journal_objects o using(object_id)
      where p_view='generations'
    union all
    select r.journal_seq,pg_catalog.json_build_object('revision_id',r.revision_id,'payload_json',r.payload_json,
      'journal_seq',r.journal_seq::text,'recorded_utc',pg_catalog.to_char(r.stored_utc at time zone 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"'))
      from selflearn_private.journal_revisions r where p_view='revisions' or (p_view='resolution_history' and r.receipt_id=p_key)
        or (p_view='latest_resolutions' and not exists(select 1 from selflearn_private.journal_revisions n
             where n.supersedes=r.revision_id and n.journal_seq<=ceiling))
  ), bounded as (
    select * from candidates where journal_seq>after_seq and journal_seq<=ceiling order by journal_seq limit p_limit+1
  ), measured as (
    select *, pg_catalog.row_number() over(order by journal_seq) as row_number,
      pg_catalog.sum(pg_catalog.octet_length(item::text)+1) over(order by journal_seq) as wire_bytes
      from bounded
  ), page as (
    -- A normal 500-row page stays fast; unusually large receipts produce a
    -- shorter page, not truncation or a response above the HTTP client's cap.
    select * from measured where wire_bytes<=6291456 or row_number=1 order by journal_seq limit p_limit
  )
  select coalesce((select pg_catalog.json_agg(item order by journal_seq) from page),'[]'::json),
    (select pg_catalog.count(*)>(select pg_catalog.count(*) from page) from bounded),
    (select pg_catalog.max(journal_seq)::text from page)
    into rows,more,next_id;
  return pg_catalog.json_build_object('version',1,'rows',rows,'next_after',case when more then next_id else null end,'watermark',ceiling::text);
exception when data_exception then raise sqlstate 'PT422' using message='invalid_journal_page';
end $$;

commit;
