-- Commit full-slate generations with one validation per receipt and one
-- ordered batch insert. Previously each receipt was canonically encoded about
-- six times, which pushed ~1,000-receipt slates past the 8s statement timeout.
-- The signature, grants, invoker rights, lock, timeout, insert trigger and
-- policy-fingerprinted helpers are unchanged. The original body remains the
-- fallback for every input the fast path does not accept.
begin;

create or replace function public.selflearn_journal_commit_generation_v1(p_object_id text,p_receipts_json text,p_rejections_json text)
returns json language plpgsql security invoker set search_path = '' as $$
declare
  obj json; receipts json; rejections json; row json; source_id text; result json;
  expected text[]; actual text[] := array[]::text[]; ack_rows json[] := array[]::json[];
  old selflearn_private.journal_generation_commits%rowtype; incoming_pairs jsonb; prior_pairs jsonb;
  items text[]; rids text[]; domains text[]; tasks text[]; sids text[]; item text;
  present bigint[]; present_flags boolean[]; conflicted boolean;
begin
  perform pg_catalog.pg_advisory_xact_lock(619044, 1);
  if p_receipts_json is not null and pg_catalog.octet_length(p_receipts_json)<=12582912
     and pg_catalog.left(p_receipts_json,2)='[{'
     and pg_catalog.current_setting('session_replication_role')='origin'
     and pg_catalog.has_function_privilege('public.selflearn_journal_append_receipt_v1(text)','EXECUTE')
     and (select pg_catalog.count(*)=1 and pg_catalog.bool_and(tg.tgname='journal_stamp' and tg.tgenabled in ('O','A')
            and tg.tgtype=7 and tg.tgfoid='selflearn_private.stamp_insert_v1()'::pg_catalog.regprocedure)
          from pg_catalog.pg_trigger tg
          where tg.tgrelid='selflearn_private.journal_receipts'::pg_catalog.regclass
            and not tg.tgisinternal and (tg.tgtype & 4)<>0) then
    -- Fast path: prove each receipt once and insert new receipts in one
    -- statement. Any doubt rolls this block back and reruns the original
    -- checks below, so rejected input keeps its original error and order.
    begin
      receipts := p_receipts_json::json;
      if pg_catalog.json_typeof(receipts) is distinct from 'array' then
        raise sqlstate 'PT422' using message='generation_fast_path_declined';
      end if;
      rejections := selflearn_private.require_canonical_v1(p_rejections_json,3145728);
      if pg_catalog.json_typeof(rejections) is distinct from 'array' then
        raise sqlstate 'PT422' using message='generation_fast_path_declined';
      end if;
      items := array(select e.value::text from pg_catalog.json_array_elements(receipts) with ordinality e(value,ord) order by e.ord);
      -- Exact framing plus each element's own canonical proof equals the
      -- canonical proof of the whole array. The opener count bounds nesting
      -- so the one extra level of the outer array cannot exceed depth 24.
      if pg_catalog.cardinality(items)=0
         or p_receipts_json is distinct from '['||pg_catalog.array_to_string(items,',')||']'
         or exists(select 1 from pg_catalog.unnest(items) t
           where pg_catalog.left(t,1)<>'{' or pg_catalog.octet_length(t)>262144
              or pg_catalog.octet_length(t)-pg_catalog.octet_length(pg_catalog.translate(t,'[{',''))>23) then
        raise sqlstate 'PT422' using message='generation_fast_path_declined';
      end if;
      select payload_json::json into obj from selflearn_private.journal_objects where object_id=p_object_id and kind='generation';
      if not found or pg_catalog.json_typeof(obj->'receipts') is distinct from 'array' then
        raise sqlstate 'PT422' using message='generation_object_missing';
      end if;
      select coalesce(pg_catalog.array_agg(e.value->>'receipt_id'),array[]::text[]) into expected
        from pg_catalog.json_array_elements(obj->'receipts') e;
      if exists(select 1 from pg_catalog.json_array_elements(obj->'receipts') e
        where pg_catalog.json_typeof(e.value) is distinct from 'object'
           or pg_catalog.json_typeof(e.value->'receipt_id') is distinct from 'string'
           or not (e.value->>'receipt_id' ~ '^sha256:[0-9a-f]{64}$')) then
        raise sqlstate 'PT422' using message='invalid_generation_source_identity';
      end if;
      select pg_catalog.array_agg(k.receipt_id order by k.ord), pg_catalog.array_agg(k.domain order by k.ord),
             pg_catalog.array_agg(k.task order by k.ord), pg_catalog.array_agg(k.source_receipt_id order by k.ord)
        into rids, domains, tasks, actual
        from (select u.ord, f.receipt_id, f.domain, f.task, f.source_receipt_id
                from pg_catalog.unnest(items) with ordinality u(t,ord),
                lateral pg_catalog.json_to_record(u.t::json) f(receipt_id text, domain text, task text, source_receipt_id text)) k;
      if pg_catalog.array_position(rids,null) is not null or pg_catalog.array_position(domains,null) is not null
         or pg_catalog.array_position(tasks,null) is not null or pg_catalog.array_position(actual,null) is not null
         or pg_catalog.cardinality(rids) <> (select pg_catalog.count(distinct x) from pg_catalog.unnest(rids) x)
         or exists(select 1 from pg_catalog.unnest(rids||actual) x where x !~ '^sha256:[0-9a-f]{64}$')
         or exists(select 1 from pg_catalog.unnest(domains||tasks) x where pg_catalog.octet_length(x)>512) then
        raise sqlstate 'PT422' using message='generation_fast_path_declined';
      end if;
      for row in select value from pg_catalog.json_array_elements(rejections) loop
        if pg_catalog.json_typeof(row) is distinct from 'object'
           or pg_catalog.json_typeof(row->'source_receipt_id') is distinct from 'string'
           or pg_catalog.json_typeof(row->'reason') is distinct from 'string'
           or pg_catalog.btrim(row->>'reason')='' then
          raise sqlstate 'PT422' using message='invalid_generation_rejection';
        end if;
        actual := pg_catalog.array_append(actual,row->>'source_receipt_id');
      end loop;
      if exists(select 1 from pg_catalog.unnest(expected) x where x is null)
         or exists(select 1 from pg_catalog.unnest(actual) x where x is null)
         or pg_catalog.cardinality(expected) <> (select pg_catalog.count(distinct x) from pg_catalog.unnest(expected) x)
         or pg_catalog.cardinality(actual) <> (select pg_catalog.count(distinct x) from pg_catalog.unnest(actual) x)
         or not (expected @> actual and actual @> expected) then
        raise sqlstate 'PT422' using message='generation_result_partition_mismatch';
      end if;
      sids := actual[1:pg_catalog.cardinality(items)];
      select * into old from selflearn_private.journal_generation_commits where object_id=p_object_id;
      if found then
        select pg_catalog.jsonb_agg(pg_catalog.jsonb_build_array(e.value->>'source_receipt_id',e.value->>'receipt_id') order by e.value->>'source_receipt_id')
          into incoming_pairs from pg_catalog.json_array_elements(receipts) e;
        select pg_catalog.jsonb_agg(pg_catalog.jsonb_build_array(e.value->>'source_receipt_id',e.value->>'receipt_id') order by e.value->>'source_receipt_id')
          into prior_pairs from pg_catalog.json_array_elements(old.ack_json::json->'receipts') e;
        if incoming_pairs is distinct from prior_pairs or old.rejections_json is distinct from p_rejections_json then
          raise sqlstate 'PT409' using message='generation_commit_conflict';
        end if;
        select coalesce(pg_catalog.array_agg(pg_catalog.json_build_object('source_receipt_id',e.value->>'source_receipt_id',
          'receipt_id',e.value->>'receipt_id','status','duplicate')),array[]::json[]) into ack_rows
          from pg_catalog.json_array_elements(old.ack_json::json->'receipts') e;
        foreach item in array items loop
          perform selflearn_private.validate_receipt_v1(item);
        end loop;
      else
        -- Classify against both unique keys under the journal lock.
        with incoming as materialized (
          select * from rows from (pg_catalog.unnest(rids),pg_catalog.unnest(domains),pg_catalog.unnest(tasks),
            pg_catalog.unnest(sids),pg_catalog.unnest(items)) with ordinality u(rid,dom,tsk,sid,t,ord)
        ), matched as materialized (
          select i.ord, r.payload_json is distinct from i.t as conflict
            from incoming i join selflearn_private.journal_receipts r on r.receipt_id=i.rid
          union all
          select i.ord, r.payload_json is distinct from i.t
            from incoming i join selflearn_private.journal_receipts r
              on r.domain=i.dom and r.task=i.tsk and r.source_receipt_id=i.sid
        )
        select coalesce(pg_catalog.bool_or(m.conflict),false),
               coalesce(pg_catalog.array_agg(distinct m.ord),array[]::bigint[])
          into conflicted, present from matched m;
        if conflicted then
          raise sqlstate 'PT422' using message='generation_fast_path_declined';
        end if;
        present_flags := array(select p.ord is not null from pg_catalog.generate_series(1,pg_catalog.cardinality(items)) g(ord)
        left join pg_catalog.unnest(present) p(ord) on p.ord=g.ord order by g.ord);
        for item in select u.t from rows from (pg_catalog.unnest(items),pg_catalog.unnest(present_flags)) u(t,seen) where u.seen loop
          perform selflearn_private.validate_receipt_v1(item);
        end loop;
        -- The enabled journal_stamp trigger validates the exact bytes, digest
        -- and columns of every new row and assigns journal_seq in input order.
        with incoming as (
          select * from rows from (pg_catalog.unnest(rids),pg_catalog.unnest(domains),pg_catalog.unnest(tasks),
            pg_catalog.unnest(sids),pg_catalog.unnest(items),pg_catalog.unnest(present_flags)) with ordinality u(rid,dom,tsk,sid,t,seen,ord)
          where not u.seen
        ), added as (
          insert into selflearn_private.journal_receipts(receipt_id,domain,task,source_receipt_id,payload_json)
            select i.rid,i.dom,i.tsk,i.sid,i.t from incoming i order by i.ord
            returning receipt_id, journal_seq
        )
        select (select pg_catalog.array_agg(n.receipt_id order by n.journal_seq) from added n)
                 is distinct from (select pg_catalog.array_agg(i.rid order by i.ord) from incoming i)
          into conflicted;
        if conflicted then
          raise sqlstate 'PT422' using message='generation_fast_path_declined';
        end if;
        ack_rows := array(select pg_catalog.json_build_object('source_receipt_id',u.sid,
          'receipt_id',u.rid,'status',case when u.seen then 'duplicate' else 'recorded' end)
          from rows from (pg_catalog.unnest(sids),pg_catalog.unnest(rids),pg_catalog.unnest(present_flags)) with ordinality u(sid,rid,seen,ord)
          order by u.ord);
      end if;
      result := pg_catalog.json_build_object('version',1,'object_id',p_object_id,'durable',true,
        'receipts',pg_catalog.to_json(ack_rows),'rejections',rejections);
      if old.object_id is null then
        insert into selflearn_private.journal_generation_commits(object_id,receipts_json,rejections_json,ack_json)
          values(p_object_id,p_receipts_json,p_rejections_json,result::text);
      end if;
      return result;
    exception when sqlstate 'PT422' or sqlstate 'PT409' or data_exception or integrity_constraint_violation then
      actual := array[]::text[]; ack_rows := array[]::json[]; old := null;
    end;
  end if;
  receipts := selflearn_private.require_canonical_v1(p_receipts_json,12582912);
  rejections := selflearn_private.require_canonical_v1(p_rejections_json,3145728);
  if pg_catalog.json_typeof(receipts) is distinct from 'array' or pg_catalog.json_typeof(rejections) is distinct from 'array' then
    raise sqlstate 'PT422' using message='invalid_generation_result';
  end if;
  select payload_json::json into obj from selflearn_private.journal_objects where object_id=p_object_id and kind='generation';
  if not found or pg_catalog.json_typeof(obj->'receipts') is distinct from 'array' then
    raise sqlstate 'PT422' using message='generation_object_missing';
  end if;
  select coalesce(pg_catalog.array_agg(e.value->>'receipt_id'),array[]::text[]) into expected
    from pg_catalog.json_array_elements(obj->'receipts') e;
  if exists(select 1 from pg_catalog.json_array_elements(obj->'receipts') e
    where pg_catalog.json_typeof(e.value) is distinct from 'object'
       or pg_catalog.json_typeof(e.value->'receipt_id') is distinct from 'string'
       or not (e.value->>'receipt_id' ~ '^sha256:[0-9a-f]{64}$')) then
    raise sqlstate 'PT422' using message='invalid_generation_source_identity';
  end if;
  for row in select value from pg_catalog.json_array_elements(receipts) loop
    perform selflearn_private.validate_receipt_v1(row::text);
    actual := pg_catalog.array_append(actual,row->>'source_receipt_id');
  end loop;
  for row in select value from pg_catalog.json_array_elements(rejections) loop
    if pg_catalog.json_typeof(row) is distinct from 'object'
       or pg_catalog.json_typeof(row->'source_receipt_id') is distinct from 'string'
       or pg_catalog.json_typeof(row->'reason') is distinct from 'string'
       or pg_catalog.btrim(row->>'reason')='' then
      raise sqlstate 'PT422' using message='invalid_generation_rejection';
    end if;
    actual := pg_catalog.array_append(actual,row->>'source_receipt_id');
  end loop;
  if exists(select 1 from pg_catalog.unnest(expected) x where x is null)
     or exists(select 1 from pg_catalog.unnest(actual) x where x is null)
     or pg_catalog.cardinality(expected) <> (select pg_catalog.count(distinct x) from pg_catalog.unnest(expected) x)
     or pg_catalog.cardinality(actual) <> (select pg_catalog.count(distinct x) from pg_catalog.unnest(actual) x)
     or not (expected @> actual and actual @> expected) then
    raise sqlstate 'PT422' using message='generation_result_partition_mismatch';
  end if;
  select * into old from selflearn_private.journal_generation_commits where object_id=p_object_id;
  if found then
    select pg_catalog.jsonb_agg(pg_catalog.jsonb_build_array(e.value->>'source_receipt_id',e.value->>'receipt_id') order by e.value->>'source_receipt_id')
      into incoming_pairs from pg_catalog.json_array_elements(receipts) e;
    select pg_catalog.jsonb_agg(pg_catalog.jsonb_build_array(e.value->>'source_receipt_id',e.value->>'receipt_id') order by e.value->>'source_receipt_id')
      into prior_pairs from pg_catalog.json_array_elements(old.ack_json::json->'receipts') e;
    if incoming_pairs is distinct from prior_pairs or old.rejections_json is distinct from p_rejections_json then
      raise sqlstate 'PT409' using message='generation_commit_conflict';
    end if;
    select coalesce(pg_catalog.array_agg(pg_catalog.json_build_object('source_receipt_id',e.value->>'source_receipt_id',
      'receipt_id',e.value->>'receipt_id','status','duplicate')),array[]::json[]) into ack_rows
      from pg_catalog.json_array_elements(old.ack_json::json->'receipts') e;
  else
    for row in select value from pg_catalog.json_array_elements(receipts) loop
      result := public.selflearn_journal_append_receipt_v1(row::text);
      ack_rows := pg_catalog.array_append(ack_rows,pg_catalog.json_build_object('source_receipt_id',row->>'source_receipt_id',
        'receipt_id',row->>'receipt_id','status',case when (result->>'added')::boolean then 'recorded' else 'duplicate' end));
    end loop;
  end if;
  result := pg_catalog.json_build_object('version',1,'object_id',p_object_id,'durable',true,
    'receipts',pg_catalog.to_json(ack_rows),'rejections',rejections);
  if old.object_id is null then
    insert into selflearn_private.journal_generation_commits(object_id,receipts_json,rejections_json,ack_json)
      values(p_object_id,p_receipts_json,p_rejections_json,result::text);
  end if;
  return result;
end $$;
revoke execute on function public.selflearn_journal_commit_generation_v1(text,text,text) from public,anon,authenticated;
grant execute on function public.selflearn_journal_commit_generation_v1(text,text,text) to service_role;
notify pgrst, 'reload schema';

commit;
