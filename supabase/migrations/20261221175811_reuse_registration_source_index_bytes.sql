-- Avoid repeated decompression during scoped capture registration.
begin;

create or replace function selflearn_private.guard_capture_application_v2() returns trigger
language plpgsql security invoker set search_path = '' as $$
declare game_scope json; expected_weeks json; request json; rb jsonb; capture json; seal json; sb jsonb; identity json; population json; members jsonb;
  certificate selflearn_private.capture_membership_cache_v2%rowtype;
  g json; base json; assignment json; expected_step text; group_ids jsonb; seen text[]:=array[]::text[];
  previous text:=''; previous_ordinal integer:=-1; ordinal integer:=0; n integer; total integer; answer json; record json;
begin
  perform selflearn_private.capture_lock_v2();
  if pg_catalog.octet_length(pg_catalog.json_build_object('p_request_json',new.request_json,'p_seal_json',new.seal_json,
       'p_watermark',new.expected_watermark)::text)>8388608 then raise sqlstate 'PT422' using message='invalid_capture_application'; end if;
  request:=selflearn_private.require_canonical_v1(new.request_json,3145728); rb:=request::jsonb;
  seal:=selflearn_private.require_canonical_v1(new.seal_json,3145728); sb:=seal::jsonb;
  if (select pg_catalog.array_agg(key order by key) from pg_catalog.jsonb_object_keys(rb-'game_scope') key) is distinct from
      array['application_id','capture_request','execution_policy','kind','version']::text[]
     or pg_catalog.jsonb_typeof(rb->'version') is distinct from 'number' or rb->>'version' is distinct from '2'
     or rb->>'kind' is distinct from 'nfl.capture_application_request.v2' or rb->>'execution_policy' is distinct from 'sealed_whole_groups_v2' then
    raise sqlstate 'PT422' using message='invalid_capture_application';
  end if;
  capture:=selflearn_private.capture_request_v2(selflearn_private.canonical_json_v1(request->'capture_request'));
  if rb ? 'game_scope' then
    game_scope:=selflearn_private.capture_game_scope_v1(request->'game_scope');
    if game_scope->>'season' is distinct from capture->'envelope'->'manifest'->>'season'
       or not ((capture->'envelope'->'manifest'->'weeks')::jsonb @> pg_catalog.jsonb_build_array((game_scope->>'week')::integer)) then
      raise sqlstate 'PT422' using message='capture_game_scope_outside_envelope';
    end if;
  end if;
  new.game_scope_json:=case when game_scope is null then null else selflearn_private.canonical_json_v1(game_scope) end;
  new.game_id:=game_scope->>'game_id';
  expected_weeks:=case when game_scope is null then capture->'envelope'->'manifest'->'weeks'
    else pg_catalog.json_build_array((game_scope->>'week')::integer) end;
  identity:=pg_catalog.json_build_object('version',2,'kind','nfl.capture_application.v2','capture_intent_id',capture->'delivery_id',
    'execution_policy','sealed_whole_groups_v2');
  if game_scope is not null then identity:=(identity::jsonb||pg_catalog.jsonb_build_object('game_scope',game_scope))::json; end if;
  new.application_id:=selflearn_private.digest_json_v1(identity);
  if rb->>'application_id' is distinct from new.application_id then raise sqlstate 'PT422' using message='invalid_capture_application'; end if;
  new.capture_intent_id:=case when game_scope is null then capture->>'delivery_id' else
    selflearn_private.digest_json_v1(pg_catalog.json_build_object('capture_intent_id',capture->'delivery_id','game_scope',game_scope)) end; new.request_id:=selflearn_private.digest_json_v1(request);
  new.capture_id:=capture->>'capture_id'; new.destination_id:=capture->>'destination_id'; new.producer_id:=capture->>'producer_id';
  new.binding_policy:='nfl.capture_labels_v1'; new.source_vector_id:=selflearn_private.capture_source_vector_v3(capture,game_scope);
  if exists(select 1 from selflearn_private.journal_capture_deliveries where delivery_id=capture->>'delivery_id') then
    raise sqlstate 'PT409' using message='capture_application_legacy_original_exists';
  end if;
  if exists(select 1 from selflearn_private.capture_applications_v2 a where a.destination_id=new.destination_id
      and a.producer_id=new.producer_id and a.binding_policy=new.binding_policy and a.source_vector_id=new.source_vector_id) then
    raise sqlstate 'PT409' using message='capture_application_source_vector_reused';
  end if;
  perform selflearn_private.capture_fence_v2(new.expected_watermark);
  certificate:=selflearn_private.capture_get_membership_v3((capture->'envelope'->'manifest'->>'season')::integer,expected_weeks,game_scope);
  members:=certificate.members; population:=certificate.groups::json; new.membership_id:=certificate.membership_id;
  if game_scope is not null then
    -- Reuse one in-memory copy of the verified source index. JSONB lookups
    -- would otherwise fetch and decompress the stored index for each member.
    certificate.source_index:=certificate.source_index || '{}'::jsonb;
  end if;
  if (select pg_catalog.array_agg(key order by key) from pg_catalog.jsonb_object_keys(sb-'game_scope') key) is distinct from
     array['application_id','batches','binding_policy','capture_id','capture_intent_id','execution_policy','groups','kind','limits',
       'membership_id','request_id','seal_id','season','source_vector_id','source_watermark','version','weeks']::text[]
     or (rb ? 'game_scope') is distinct from (sb ? 'game_scope')
     or selflearn_private.canonical_json_v1(seal->'game_scope') is distinct from new.game_scope_json
     or pg_catalog.jsonb_typeof(sb->'version') is distinct from 'number' or sb->>'version' is distinct from '2'
     or sb->>'kind' is distinct from 'nfl.capture_application_seal.v2' or sb->>'application_id' is distinct from new.application_id
     or sb->>'request_id' is distinct from new.request_id or sb->>'capture_intent_id' is distinct from new.capture_intent_id
     or sb->>'capture_id' is distinct from new.capture_id or sb->>'execution_policy' is distinct from 'sealed_whole_groups_v2'
     or sb->>'binding_policy' is distinct from new.binding_policy or sb->>'source_watermark' is distinct from new.expected_watermark
     or pg_catalog.json_typeof(seal->'source_watermark') is distinct from 'string'
     or sb->>'source_vector_id' is distinct from new.source_vector_id or sb->>'membership_id' is distinct from new.membership_id
     or selflearn_private.canonical_json_v1(seal->'season') is distinct from selflearn_private.canonical_json_v1(capture->'envelope'->'manifest'->'season')
     or selflearn_private.canonical_json_v1(seal->'weeks') is distinct from selflearn_private.canonical_json_v1(expected_weeks)
     or pg_catalog.json_typeof(seal->'limits') is distinct from 'object'
     or (select pg_catalog.array_agg(key order by key) from pg_catalog.json_object_keys(seal->'limits') key) is distinct from
       array['members','observations','revisions','rpc_bytes']::text[]
     or exists(select 1 from pg_catalog.json_each(seal->'limits') e where pg_catalog.json_typeof(e.value) is distinct from 'number'
        or e.value::text !~ '^[1-9][0-9]*$' or (e.value::text)::bigint>case when e.key='rpc_bytes' then 8388608 else 500 end)
     or pg_catalog.jsonb_typeof(sb->'groups') is distinct from 'array' or pg_catalog.jsonb_array_length(sb->'groups')<>pg_catalog.json_array_length(population)
     or pg_catalog.jsonb_typeof(sb->'batches') is distinct from 'array' or pg_catalog.jsonb_array_length(sb->'batches')>2000
     or sb->>'seal_id' is distinct from selflearn_private.digest_json_v1(seal,'seal_id') then
    raise sqlstate 'PT422' using message='invalid_capture_application';
  end if;
  new.seal_id:=sb->>'seal_id';
  for g in select value from pg_catalog.json_array_elements(seal->'groups') loop
    if (select pg_catalog.array_agg(key order by key) from pg_catalog.json_object_keys(g) key) is distinct from
       array['batch_ordinal','fact','fact_id','generation_object_ids','group_id','membership_id','reason_codes','receipt_ids','scope','source_receipt_ids','status']::text[]
       or pg_catalog.json_typeof(g->'scope') is distinct from 'array' or pg_catalog.json_array_length(g->'scope')<>5
       or exists(select 1 from pg_catalog.json_array_elements(g->'scope') with ordinality s(value,n) where s.n>1
         and (pg_catalog.json_typeof(value) is distinct from 'string' or pg_catalog.length(value#>>'{}') not between 1 and 200))
       or g->>'group_id'<=previous then raise sqlstate 'PT422' using message='invalid_capture_application'; end if;
    previous:=g->>'group_id';
    select value into base from pg_catalog.json_array_elements(population) where value->>'group_id'=g->>'group_id';
    if base is null or exists(select 1 from pg_catalog.json_each(base) e where
       selflearn_private.canonical_json_v1(e.value) is distinct from selflearn_private.canonical_json_v1(g->e.key))
       or pg_catalog.json_typeof(g->'reason_codes') is distinct from 'array' or pg_catalog.json_array_length(g->'reason_codes')>100
       or exists(select 1 from pg_catalog.json_array_elements(g->'reason_codes') r where pg_catalog.json_typeof(r)<>'string' or not (r#>>'{}' ~ '^[a-z][a-z0-9_]{0,99}$'))
       or (select coalesce(pg_catalog.jsonb_agg(v order by v),'[]'::jsonb) from (select distinct value::jsonb v from pg_catalog.json_array_elements(g->'reason_codes')) reasons) is distinct from (g->'reason_codes')::jsonb then
      raise sqlstate 'PT422' using message='invalid_capture_application';
    end if;
    if g->>'status'='withheld' then
      if pg_catalog.json_array_length(g->'reason_codes')=0 or (g->'batch_ordinal')::jsonb is distinct from 'null'::jsonb
         or (g->'fact')::jsonb is distinct from 'null'::jsonb or (g->'fact_id')::jsonb is distinct from 'null'::jsonb then
        raise sqlstate 'PT422' using message='invalid_capture_application';
      end if;
    elsif g->>'status'='planned' then
      if pg_catalog.json_array_length(g->'reason_codes')<>0 or pg_catalog.json_typeof(g->'batch_ordinal') is distinct from 'number'
         or not (g->>'batch_ordinal' ~ '^(0|[1-9][0-9]{0,3})$') or (g->>'batch_ordinal')::integer<previous_ordinal
         or pg_catalog.json_array_length(g->'receipt_ids')>least((seal->'limits'->>'members')::integer,(seal->'limits'->>'observations')::integer) then
        raise sqlstate 'PT422' using message='invalid_capture_application'; end if;
      previous_ordinal:=(g->>'batch_ordinal')::integer;
      perform selflearn_private.capture_validate_fact_v2(capture,g,members,certificate.source_index);
    else raise sqlstate 'PT422' using message='invalid_capture_application'; end if;
  end loop;
  for assignment in select value from pg_catalog.json_array_elements(seal->'batches') loop
    expected_step:=selflearn_private.digest_json_v1(pg_catalog.json_build_object('version',2,'kind','nfl.capture_application_step.v2',
      'application_id',new.application_id,'ordinal',ordinal));
    select coalesce(pg_catalog.jsonb_agg(value->>'group_id' order by value->>'group_id'),'[]'::jsonb),
      coalesce(pg_catalog.sum(pg_catalog.json_array_length(value->'receipt_ids')),0) into group_ids,n
      from pg_catalog.json_array_elements(seal->'groups') where value->>'status'='planned' and value->>'batch_ordinal'=ordinal::text;
    if (select pg_catalog.array_agg(key order by key) from pg_catalog.json_object_keys(assignment) key) is distinct from array['group_ids','member_count','ordinal','step_id']::text[]
       or pg_catalog.json_typeof(assignment->'ordinal') is distinct from 'number' or assignment->>'ordinal' is distinct from ordinal::text
       or assignment->>'step_id' is distinct from expected_step or (assignment->'group_ids')::jsonb is distinct from group_ids
       or pg_catalog.json_typeof(assignment->'member_count') is distinct from 'number' or assignment->>'member_count' is distinct from n::text
       or n<1 or n>least((seal->'limits'->>'members')::integer,(seal->'limits'->>'observations')::integer) then
      raise sqlstate 'PT422' using message='invalid_capture_application'; end if;
    ordinal:=ordinal+1;
  end loop;
  if exists(select 1 from pg_catalog.json_array_elements(seal->'groups') where value->>'status'='planned'
      and (value->>'batch_ordinal')::integer>=ordinal) then raise sqlstate 'PT422' using message='invalid_capture_application'; end if;
  new.application_seq:=pg_catalog.nextval('selflearn_private.capture_application_sequence_v2'::regclass);
  new.registered_utc:=pg_catalog.clock_timestamp();
  answer:=pg_catalog.json_build_object('version',2,'kind','nfl.capture_application_registration.v2','application_id',new.application_id,
    'request_id',new.request_id,'capture_intent_id',new.capture_intent_id,'capture_id',new.capture_id,'seal_id',new.seal_id,
    'membership_id',new.membership_id,'source_vector_id',new.source_vector_id,'status','registered',
    'group_count',pg_catalog.json_array_length(population),'member_count',(select pg_catalog.count(*) from pg_catalog.jsonb_object_keys(members)),
    'batch_count',ordinal,'next_step_id',seal->'batches'->0->'step_id','source_watermark',new.expected_watermark,
    'application_seq',new.application_seq::text,'recorded_utc',pg_catalog.to_char(new.registered_utc at time zone 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
    'scope','sealed_application_only','durable',true,'learning_accepted',false,'source_authentication','not_performed');
  new.registration_json:=selflearn_private.canonical_json_v1(answer);
  new.registration_json:=selflearn_private.canonical_json_v1((new.registration_json::jsonb||pg_catalog.jsonb_build_object(
    'registration_id',selflearn_private.digest_json_v1(answer)))::json);
  record:=pg_catalog.json_build_object('request',request,'seal_header',sb-'groups'-'batches','registration',new.registration_json::json);
  if pg_catalog.octet_length(pg_catalog.json_build_object('version',2,'kind','nfl.capture_application_page.v2','found',true,
      'application_id',new.application_id,'view','registration','ledger_watermark','9223372036854775807',
      'registration_id',new.registration_json::json->'registration_id','seal_id',new.seal_id,'records',pg_catalog.json_build_array(record),
      'total_records',1,'next_after',null)::text)>3145728 then
    raise sqlstate 'PT422' using message='capture_application_registration_record_exceeds_byte_limit';
  end if;
  return new;
exception when data_exception then raise sqlstate 'PT422' using message='invalid_capture_application';
end $$;
commit;
