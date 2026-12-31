-- S13: let the recovery-guarded lifecycle entries of 032-035 reach their implementation.
-- Each wrapper asserts a clean transaction, takes its advisory fences and a FOR SHARE row lock, then
-- calls the renamed 027 implementation. That implementation repeated the same assertion, which refuses
-- any transaction that already holds an advisory lock or an assigned transaction id, so every legitimate
-- release_hold, retry_verify, release_claim and cancel_permit call failed with MUTATION_TRANSACTION_INVALID.
-- The wrapper keeps the assertion. Only the repeated one is removed from the implementation, which stays
-- executable by its owner only. The edit is exact and fails closed when the stored body is not as expected.
BEGIN;
DO $mig$
DECLARE
 entry record;
 definition text;
 needle CONSTANT text := 'PERFORM change_ledger.private_writer_assert_transaction_v1();';
 wrapper_oid oid;
 inner_oid oid;
BEGIN
 IF living.record_migration('040', ARRAY['001','002','003','004','005','006','007','008','009','010','011','012','013','014','015','016','017','018','019','020','021','022','023','024','025','026','027','030','031','032','033','034','035','036','037','038','039']) THEN
  FOR entry IN SELECT * FROM (VALUES
    ('release_hold','text,text,uuid,jsonb'),
    ('retry_verify','text,text,uuid,uuid,uuid,uuid'),
    ('release_claim','text,text,uuid'),
    ('cancel_permit','text,text,uuid,bigint')
  ) AS e(name,args)
  LOOP
   wrapper_oid := pg_catalog.to_regprocedure(
    pg_catalog.format('change_ledger.%I(%s)', entry.name||'_v1', entry.args));
   inner_oid := pg_catalog.to_regprocedure(
    pg_catalog.format('change_ledger.%I(%s)', entry.name||'_pre_recovery_guard_v1', entry.args));
   IF wrapper_oid IS NULL OR inner_oid IS NULL THEN
    RAISE EXCEPTION 'RECOVERY_GUARD_FUNCTION_MISSING: %', entry.name;
   END IF;
   -- The remaining assertion must be in the wrapper, and nobody but the owner may bypass the wrapper.
   IF pg_catalog.strpos(pg_catalog.pg_get_functiondef(wrapper_oid), needle)=0 THEN
    RAISE EXCEPTION 'RECOVERY_GUARD_WRAPPER_UNEXPECTED: %', entry.name;
   END IF;
   IF EXISTS (
     SELECT 1 FROM pg_catalog.pg_proc p
     CROSS JOIN LATERAL pg_catalog.aclexplode(
      coalesce(p.proacl, pg_catalog.acldefault('f', p.proowner))) a
     WHERE p.oid=inner_oid AND a.privilege_type='EXECUTE' AND a.grantee<>p.proowner
   ) THEN
    RAISE EXCEPTION 'RECOVERY_GUARD_IMPLEMENTATION_EXPOSED: %', entry.name;
   END IF;
   definition := pg_catalog.pg_get_functiondef(inner_oid);
   IF (pg_catalog.length(definition)-pg_catalog.length(pg_catalog.replace(definition,needle,'')))
      <> pg_catalog.length(needle) THEN
    RAISE EXCEPTION 'RECOVERY_GUARD_IMPLEMENTATION_UNEXPECTED: %', entry.name;
   END IF;
   -- CREATE OR REPLACE keeps the owner and the closed EXECUTE grants.
   EXECUTE pg_catalog.replace(definition, needle,
    '-- The recovery-guard wrapper has already asserted the transaction (migration 040).');
  END LOOP;
 END IF;
END
$mig$;
COMMIT;
