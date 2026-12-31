-- S13: make the recovery quiescence barrier usable. Both entries failed on every legitimate call since 027.
-- close_and_advance planned the in-flight calls only in the branch that replays an existing barrier, so a new
-- barrier compared them with NULL and always raised LOCK_PLAN_STALE. The plan and its fences now come first and
-- apply to both branches; the existing barrier is read after its id is fenced.
-- finish_barrier read p_snapshot.scope.tenant_id, which PL/pgSQL parses as table.column (42P01); the composite
-- field now has parentheses. Nothing else in the 030 bodies changes. The migration stops if the stored bodies
-- are not those of 030 (md5 of prosrc without CR). CREATE OR REPLACE keeps the owner and the EXECUTE grants.
BEGIN;
DO $mig$
DECLARE entry record;
BEGIN
 IF living.record_migration('042', ARRAY['001','002','003','004','005','006','007','008','009','010','011','012','013','014','015','016','017','018','019','020','021','022','023','024','025','026','027','030','031','032','033','034','035','036','037','038','039','040','041']) THEN
  FOR entry IN SELECT * FROM (VALUES
    ('private_writer_close_and_advance_v1','5ead7f4a0c54fccb413e413b297c3b94'),
    ('private_writer_finish_barrier_v1','cb645026e199d1d698b152151a9a7f43')
  ) AS e(name,body_md5)
  LOOP
   IF (SELECT array_agg(pg_catalog.md5(pg_catalog.replace(p.prosrc,pg_catalog.chr(13),'')))
       FROM pg_catalog.pg_proc p WHERE p.pronamespace='change_ledger'::regnamespace AND p.proname=entry.name)
      IS DISTINCT FROM ARRAY[entry.body_md5] THEN
    RAISE EXCEPTION 'BARRIER_FUNCTION_UNEXPECTED: %', entry.name;
   END IF;
  END LOOP;
  EXECUTE $body$
CREATE OR REPLACE FUNCTION change_ledger.private_writer_close_and_advance_v1(
 p_base text,p_scope change_ledger.private_writer_scope_v1,p_expected_epoch bigint,
 p_barrier_id uuid,p_instance_id text,p_service_epoch bigint
) RETURNS change_ledger.private_writer_barrier_snapshot_v1
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $fn$
DECLARE b change_ledger.private_writer_service_bindings%ROWTYPE;
        serving change_ledger.private_writer_serving_fences%ROWTYPE;
        lf change_ledger.lifecycle_fences%ROWTYPE;
        slot change_ledger.physical_base_slots%ROWTYPE;
        prior change_ledger.writer_barriers%ROWTYPE;
        planned_calls uuid[]; frozen_calls uuid[]; n bigint;
BEGIN
 PERFORM change_ledger.private_writer_assert_transaction_v1();
 IF p_base IS NULL OR p_base='' OR p_base<>btrim(p_base)
   OR p_scope IS NULL OR p_scope.tenant_id IS NULL OR p_scope.tenant_id=''
   OR p_scope.company_id IS NULL OR p_scope.company_id=''
   OR p_expected_epoch IS NULL OR p_expected_epoch<0 OR p_barrier_id IS NULL
   OR p_barrier_id='00000000-0000-0000-0000-000000000000'::uuid
   OR p_instance_id IS NULL OR p_instance_id !~
      '^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'
   OR p_service_epoch IS NULL OR p_service_epoch<=0 THEN
  RAISE EXCEPTION 'BARRIER_CONFLICT' USING ERRCODE='P0001';
 END IF;
 SELECT * INTO b FROM change_ledger.private_writer_service_bindings x
  WHERE x."session_user"=SESSION_USER AND x.base_fingerprint=p_base
   AND x.binding_enabled AND x.revoked_at IS NULL;
 IF NOT FOUND THEN RAISE EXCEPTION 'NOT_ENTITLED' USING ERRCODE='42501'; END IF;
 PERFORM change_ledger.private_writer_take_base_fence_v1(p_base);
 PERFORM change_ledger.private_writer_take_scope_fence_v1(p_scope.tenant_id,p_scope.company_id);
 SELECT * INTO lf FROM change_ledger.lifecycle_fences x
  WHERE x.tenant_id=p_scope.tenant_id AND x.company_id=p_scope.company_id FOR UPDATE;
 IF NOT FOUND THEN RAISE EXCEPTION 'WRITER_ADMISSION_CLOSED' USING ERRCODE='P0001'; END IF;
  -- Keep the row lock, but evaluate admission from a distinct READ COMMITTED statement snapshot.
  SELECT * INTO lf FROM change_ledger.lifecycle_fences x
   WHERE x.tenant_id=p_scope.tenant_id AND x.company_id=p_scope.company_id;
 SELECT * INTO b FROM change_ledger.private_writer_service_bindings x
  WHERE x."session_user"=SESSION_USER AND x.base_fingerprint=p_base
   AND x.binding_enabled AND x.revoked_at IS NULL FOR SHARE;
 IF NOT FOUND THEN RAISE EXCEPTION 'NOT_ENTITLED' USING ERRCODE='42501'; END IF;

 -- Namespace 8 freezes same-base admission and terminal transitions while this complete global-ID
 -- plan is observed. Freeze the barrier and all extant call IDs together in namespace 6 so the
 -- helper acquires the single deduplicated set in its canonical signed-tuple order.
 SELECT count(*) INTO n FROM change_ledger.dispatch_attempts x
  WHERE x.base_fingerprint=p_base AND x.state<>'TERMINAL_WITH_EVIDENCE';
 IF n>200 THEN
  RAISE EXCEPTION 'WRITER_ADMISSION_CLOSED' USING ERRCODE='P0001';
 END IF;
 SELECT coalesce(array_agg(x.call_id ORDER BY x.call_id),ARRAY[]::uuid[])
  INTO planned_calls FROM change_ledger.dispatch_attempts x
  WHERE x.base_fingerprint=p_base AND x.state<>'TERMINAL_WITH_EVIDENCE';
 PERFORM change_ledger.private_writer_take_global_fences_v1(
  ARRAY['barrier-id:v1:'||lower(p_barrier_id::text)] || ARRAY(
  SELECT 'call-id:v1:'||lower(u.call_id::text)
  FROM unnest(planned_calls) AS u(call_id)
 ));
 -- Read the prior barrier only after its id is fenced, so a concurrent first call is seen as a replay.
 SELECT * INTO prior FROM change_ledger.writer_barriers x WHERE x.barrier_id=p_barrier_id;
 IF FOUND THEN
  IF ROW(prior.base_fingerprint,prior.tenant_id,prior.company_id)
    IS DISTINCT FROM ROW(p_base,p_scope.tenant_id,p_scope.company_id) THEN
   RAISE EXCEPTION 'BARRIER_CONFLICT' USING ERRCODE='P0001';
  END IF;
  SELECT * INTO serving FROM change_ledger.private_writer_serving_fences x
   WHERE x.writer_service_id=b.writer_service_id AND x.base_fingerprint=b.base_fingerprint
    AND x."session_user"=b."session_user" AND x.writer_host_id=b.writer_host_id FOR UPDATE;
  IF NOT FOUND OR serving.service_instance_id<>p_instance_id
    OR serving.service_epoch<>p_service_epoch THEN
   RAISE EXCEPTION 'STALE_EPOCH' USING ERRCODE='P0001';
  END IF;
  RETURN change_ledger.private_writer_lookup_barrier_v1(p_barrier_id);
 END IF;

 IF lf.state<>'READY' OR lf.epoch<>p_expected_epoch THEN
  RAISE EXCEPTION 'STALE_EPOCH' USING ERRCODE='P0001';
 END IF;
 SELECT * INTO serving FROM change_ledger.private_writer_serving_fences x
  WHERE x.writer_service_id=b.writer_service_id AND x.base_fingerprint=b.base_fingerprint
   AND x."session_user"=b."session_user" AND x.writer_host_id=b.writer_host_id FOR UPDATE;
 IF NOT FOUND OR serving.service_instance_id<>p_instance_id
   OR serving.service_epoch<>p_service_epoch OR serving.readiness_ref IS NULL THEN
  RAISE EXCEPTION 'STALE_EPOCH' USING ERRCODE='P0001';
 END IF;
 SELECT * INTO slot FROM change_ledger.physical_base_slots x
  WHERE x.base_fingerprint=p_base;
 IF NOT FOUND OR slot.admission_closed OR slot.open_barrier_id IS NOT NULL THEN
  RAISE EXCEPTION 'WRITER_ADMISSION_CLOSED' USING ERRCODE='P0001';
 END IF;
 SELECT coalesce(array_agg(x.call_id ORDER BY x.call_id),ARRAY[]::uuid[])
  INTO frozen_calls FROM change_ledger.dispatch_attempts x
  WHERE x.base_fingerprint=p_base AND x.state<>'TERMINAL_WITH_EVIDENCE';
 IF frozen_calls IS DISTINCT FROM planned_calls THEN
  RAISE EXCEPTION 'LOCK_PLAN_STALE' USING ERRCODE='P0001';
 END IF;
 PERFORM 1 FROM change_ledger.dispatch_attempts x
  WHERE x.base_fingerprint=p_base AND x.state<>'TERMINAL_WITH_EVIDENCE'
  ORDER BY x.call_id FOR SHARE;
 INSERT INTO change_ledger.writer_barriers(
  barrier_id,base_fingerprint,tenant_id,company_id,expected_current_epoch,epoch,
  barrier_origin_instance_id,barrier_origin_service_epoch,progress)
 VALUES(p_barrier_id,p_base,p_scope.tenant_id,p_scope.company_id,p_expected_epoch,
  p_expected_epoch+1,p_instance_id,p_service_epoch,'CLOSED_WITH_HOLD');
 INSERT INTO change_ledger.writer_barrier_calls(
  barrier_id,base_fingerprint,snapshot_ordinal,call_id,dispatch_cas_id)
 SELECT p_barrier_id,p_base,(row_number() OVER(ORDER BY x.call_id)-1)::bigint,
        x.call_id,x.dispatch_cas_id
  FROM change_ledger.dispatch_attempts x
  WHERE x.base_fingerprint=p_base AND x.state<>'TERMINAL_WITH_EVIDENCE'
  ORDER BY x.call_id;
 GET DIAGNOSTICS n=ROW_COUNT;
 IF n<>cardinality(planned_calls) THEN
  RAISE EXCEPTION 'LOCK_PLAN_STALE' USING ERRCODE='P0001';
 END IF;
 UPDATE change_ledger.lifecycle_fences SET state='RECOVERING',epoch=p_expected_epoch+1,
  reason='QUIESCENCE_BARRIER_OPEN',updated_at=clock_timestamp()
  WHERE tenant_id=p_scope.tenant_id AND company_id=p_scope.company_id
   AND state='READY' AND epoch=p_expected_epoch;
 IF NOT FOUND THEN RAISE EXCEPTION 'STALE_EPOCH' USING ERRCODE='P0001'; END IF;
 UPDATE change_ledger.physical_base_slots SET admission_closed=true,open_barrier_id=p_barrier_id
  WHERE base_fingerprint=p_base AND NOT admission_closed AND open_barrier_id IS NULL;
 IF NOT FOUND THEN RAISE EXCEPTION 'WRITER_ADMISSION_CLOSED' USING ERRCODE='P0001'; END IF;
 RETURN change_ledger.private_writer_lookup_barrier_v1(p_barrier_id);
END $fn$;

CREATE OR REPLACE FUNCTION change_ledger.private_writer_finish_barrier_v1(
 p_snapshot change_ledger.private_writer_barrier_snapshot_v1,p_acknowledgement_ref text,
 p_instance_id text,p_service_epoch bigint
) RETURNS change_ledger.private_writer_barrier_snapshot_v1
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $fn$
DECLARE hint change_ledger.writer_barriers%ROWTYPE; b change_ledger.writer_barriers%ROWTYPE;
        binding change_ledger.private_writer_service_bindings%ROWTYPE;
        serving change_ledger.private_writer_serving_fences%ROWTYPE;
        lf change_ledger.lifecycle_fences%ROWTYPE; slot change_ledger.physical_base_slots%ROWTYPE;
        ack change_ledger.writer_barrier_acknowledgements%ROWTYPE;
        frozen_calls uuid[]; unresolved uuid[]; ref_lock text;
BEGIN
 PERFORM change_ledger.private_writer_assert_transaction_v1();
 IF p_snapshot IS NULL OR p_snapshot.barrier_id IS NULL
   OR p_snapshot.barrier_id='00000000-0000-0000-0000-000000000000'::uuid OR p_snapshot.scope IS NULL
   OR (p_snapshot.scope).tenant_id IS NULL OR (p_snapshot.scope).company_id IS NULL
   OR p_snapshot.barrier_origin_instance_id IS NULL OR p_snapshot.barrier_origin_instance_id !~
      '^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'
   OR p_snapshot.call_ids IS NULL OR p_snapshot.progress<>'CLOSED_WITH_HOLD'
   OR p_snapshot.acknowledgement_ref IS NOT NULL OR p_snapshot.acknowledgement_digest IS NOT NULL
   OR p_snapshot.quiesced_at IS NOT NULL OR p_acknowledgement_ref IS NULL
   OR p_acknowledgement_ref='' OR p_acknowledgement_ref<>btrim(p_acknowledgement_ref)
   OR p_instance_id IS NULL OR p_instance_id !~
      '^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'
   OR p_service_epoch IS NULL OR p_service_epoch<=0 THEN
  RAISE EXCEPTION 'BARRIER_CONFLICT' USING ERRCODE='P0001';
 END IF;
 SELECT * INTO hint FROM change_ledger.writer_barriers x
  WHERE x.barrier_id=p_snapshot.barrier_id;
 IF NOT FOUND THEN RAISE EXCEPTION 'BARRIER_CONFLICT' USING ERRCODE='P0001'; END IF;
 SELECT * INTO binding FROM change_ledger.private_writer_service_bindings x
  WHERE x."session_user"=SESSION_USER AND x.base_fingerprint=hint.base_fingerprint
   AND x.binding_enabled AND x.revoked_at IS NULL;
 IF NOT FOUND THEN RAISE EXCEPTION 'NOT_ENTITLED' USING ERRCODE='42501'; END IF;
 PERFORM change_ledger.private_writer_take_base_fence_v1(hint.base_fingerprint);
 PERFORM change_ledger.private_writer_take_scope_fence_v1(hint.tenant_id,hint.company_id);
 SELECT * INTO lf FROM change_ledger.lifecycle_fences x
  WHERE x.tenant_id=hint.tenant_id AND x.company_id=hint.company_id FOR UPDATE;
  IF NOT FOUND THEN
   RAISE EXCEPTION 'STALE_EPOCH' USING ERRCODE='P0001';
  END IF;
  -- Keep the row lock, but evaluate admission from a distinct READ COMMITTED statement snapshot.
  SELECT * INTO lf FROM change_ledger.lifecycle_fences x
   WHERE x.tenant_id=hint.tenant_id AND x.company_id=hint.company_id;
  IF NOT FOUND OR lf.state<>'RECOVERING' OR lf.epoch<>hint.epoch THEN
  RAISE EXCEPTION 'STALE_EPOCH' USING ERRCODE='P0001';
 END IF;
 ref_lock:='barrier-ack-ref:v1:'||encode(pg_catalog.sha256(convert_to(p_acknowledgement_ref,'UTF8')),'hex');
 PERFORM change_ledger.private_writer_take_global_fences_v1(ARRAY[
  'barrier-id:v1:'||lower(p_snapshot.barrier_id::text),ref_lock]);
 SELECT * INTO binding FROM change_ledger.private_writer_service_bindings x
  WHERE x."session_user"=SESSION_USER AND x.base_fingerprint=hint.base_fingerprint
   AND x.binding_enabled AND x.revoked_at IS NULL FOR SHARE;
 IF NOT FOUND THEN RAISE EXCEPTION 'NOT_ENTITLED' USING ERRCODE='42501'; END IF;
 SELECT * INTO serving FROM change_ledger.private_writer_serving_fences x
  WHERE x.writer_service_id=binding.writer_service_id AND x.base_fingerprint=binding.base_fingerprint
   AND x."session_user"=binding."session_user" AND x.writer_host_id=binding.writer_host_id FOR UPDATE;
 IF NOT FOUND OR serving.service_instance_id<>p_instance_id
   OR serving.service_epoch<>p_service_epoch THEN
  RAISE EXCEPTION 'STALE_EPOCH' USING ERRCODE='P0001';
 END IF;
 SELECT * INTO b FROM change_ledger.writer_barriers x
  WHERE x.barrier_id=p_snapshot.barrier_id FOR UPDATE;
 IF NOT FOUND OR ROW(p_snapshot.base_fingerprint,(p_snapshot.scope).tenant_id,
     (p_snapshot.scope).company_id,p_snapshot.expected_current_epoch,p_snapshot.epoch,
     p_snapshot.barrier_origin_instance_id,p_snapshot.barrier_origin_service_epoch)
   IS DISTINCT FROM ROW(b.base_fingerprint,b.tenant_id,b.company_id,b.expected_current_epoch,
     b.epoch,b.barrier_origin_instance_id,b.barrier_origin_service_epoch) THEN
  RAISE EXCEPTION 'BARRIER_CONFLICT' USING ERRCODE='P0001';
 END IF;
 SELECT coalesce(array_agg(c.call_id ORDER BY c.call_id),ARRAY[]::uuid[]),
        coalesce(array_agg(c.call_id ORDER BY c.call_id)
          FILTER(WHERE a.state<>'TERMINAL_WITH_EVIDENCE'),ARRAY[]::uuid[])
  INTO frozen_calls,unresolved
  FROM change_ledger.writer_barrier_calls c
  JOIN change_ledger.dispatch_attempts a ON a.dispatch_cas_id=c.dispatch_cas_id
  WHERE c.barrier_id=b.barrier_id;
 IF frozen_calls IS DISTINCT FROM p_snapshot.call_ids OR cardinality(unresolved)>0 THEN
  RAISE EXCEPTION 'BARRIER_CONFLICT' USING ERRCODE='P0001';
 END IF;
 PERFORM 1 FROM change_ledger.dispatch_attempts a
  JOIN change_ledger.writer_barrier_calls c ON c.dispatch_cas_id=a.dispatch_cas_id
  WHERE c.barrier_id=b.barrier_id ORDER BY a.call_id FOR SHARE OF a;
 SELECT * INTO slot FROM change_ledger.physical_base_slots x
  WHERE x.base_fingerprint=b.base_fingerprint FOR UPDATE;
 IF NOT FOUND THEN RAISE EXCEPTION 'WRITER_ADMISSION_CLOSED' USING ERRCODE='P0001'; END IF;
 SELECT * INTO ack FROM change_ledger.writer_barrier_acknowledgements x
  WHERE x.barrier_id=b.barrier_id AND x.acknowledgement_ref=p_acknowledgement_ref FOR SHARE;
 IF NOT FOUND OR ROW(ack.base_fingerprint,ack.tenant_id,ack.company_id,ack.lifecycle_epoch,
     ack.barrier_origin_instance_id,ack.barrier_origin_service_epoch,ack.call_ids,
     ack.writer_service_id,ack.writer_host_id,ack.signed_bytes_sha256)
   IS DISTINCT FROM ROW(b.base_fingerprint,b.tenant_id,b.company_id,b.epoch,
     b.barrier_origin_instance_id,b.barrier_origin_service_epoch,frozen_calls,
     binding.writer_service_id,binding.writer_host_id,pg_catalog.sha256(ack.signed_bytes)) THEN
  RAISE EXCEPTION 'BARRIER_CONFLICT' USING ERRCODE='P0001';
 END IF;
 IF b.progress='QUIESCED' THEN
  IF b.acknowledgement_ref IS DISTINCT FROM ack.acknowledgement_ref
    OR b.acknowledgement_digest IS DISTINCT FROM ack.signed_bytes_sha256
    OR slot.admission_closed OR slot.open_barrier_id IS NOT NULL THEN
   RAISE EXCEPTION 'BARRIER_CONFLICT' USING ERRCODE='P0001';
  END IF;
  RETURN change_ledger.private_writer_lookup_barrier_v1(b.barrier_id);
 END IF;
 IF b.progress<>'CLOSED_WITH_HOLD' OR lf.state<>'RECOVERING' OR lf.epoch<>b.epoch
   OR NOT slot.admission_closed OR slot.open_barrier_id IS DISTINCT FROM b.barrier_id THEN
  RAISE EXCEPTION 'STALE_EPOCH' USING ERRCODE='P0001';
 END IF;
 UPDATE change_ledger.writer_barriers SET progress='QUIESCED',
  acknowledgement_ref=ack.acknowledgement_ref,acknowledgement_digest=ack.signed_bytes_sha256
  WHERE barrier_id=b.barrier_id AND progress='CLOSED_WITH_HOLD';
 IF NOT FOUND THEN RAISE EXCEPTION 'BARRIER_CONFLICT' USING ERRCODE='P0001'; END IF;
 UPDATE change_ledger.physical_base_slots SET admission_closed=false,open_barrier_id=NULL
  WHERE base_fingerprint=b.base_fingerprint AND admission_closed AND open_barrier_id=b.barrier_id;
 IF NOT FOUND THEN RAISE EXCEPTION 'WRITER_ADMISSION_CLOSED' USING ERRCODE='P0001'; END IF;
 RETURN change_ledger.private_writer_lookup_barrier_v1(b.barrier_id);
END $fn$;
  $body$;
 END IF;
END
$mig$;
COMMIT;
