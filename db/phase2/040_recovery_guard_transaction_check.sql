-- S13: let the recovery-guarded lifecycle entries of 032-035 reach their implementation.
-- Each wrapper asserts a clean transaction, takes its advisory fences and a FOR SHARE row lock, then
-- calls the renamed 027 implementation. That implementation repeated the same assertion, which refuses
-- any transaction that already holds an advisory lock or an assigned transaction id, so every legitimate
-- release_hold, retry_verify, release_claim and cancel_permit call failed with MUTATION_TRANSACTION_INVALID.
-- The wrapper keeps the assertion. Only the repeated one is removed from the implementation, which stays
-- executable by its owner only. The edit is applied only when the stored bodies of the wrapper and of the
-- implementation match the pinned digests of 027 and 032-035 (md5 of prosrc without CR); otherwise it stops.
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
    ('release_hold','text,text,uuid,jsonb',
     '1280f9475f6c4e625626beaed3596451','86c42e7e31371d963aa0fd9b1a10e5fc'),
    ('retry_verify','text,text,uuid,uuid,uuid,uuid',
     '5b24196b702bcf3914760741c2d6d04a','d68d6299b4f7dcc52410985a64d82739'),
    ('release_claim','text,text,uuid',
     '7c717c0abd77a408d6add33203876f5a','25776e204ced8e06db2fadf328aedb39'),
    ('cancel_permit','text,text,uuid,bigint',
     'c548759f9c35ed53132b864a3aec1e68','80538aedc291ff4dcc2dba4e9c39d9bc')
  ) AS e(name,args,wrapper_md5,inner_md5)
  LOOP
   wrapper_oid := pg_catalog.to_regprocedure(
    pg_catalog.format('change_ledger.%I(%s)', entry.name||'_v1', entry.args));
   inner_oid := pg_catalog.to_regprocedure(
    pg_catalog.format('change_ledger.%I(%s)', entry.name||'_pre_recovery_guard_v1', entry.args));
   IF wrapper_oid IS NULL OR inner_oid IS NULL THEN
    RAISE EXCEPTION 'RECOVERY_GUARD_FUNCTION_MISSING: %', entry.name;
   END IF;
   -- The remaining assertion must be in the wrapper, and nobody but the owner may bypass the wrapper.
   IF (SELECT pg_catalog.md5(pg_catalog.replace(p.prosrc,pg_catalog.chr(13),''))
       FROM pg_catalog.pg_proc p WHERE p.oid=wrapper_oid) IS DISTINCT FROM entry.wrapper_md5 THEN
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
   IF (SELECT pg_catalog.md5(pg_catalog.replace(p.prosrc,pg_catalog.chr(13),''))
       FROM pg_catalog.pg_proc p WHERE p.oid=inner_oid) IS DISTINCT FROM entry.inner_md5
      OR (pg_catalog.length(definition)-pg_catalog.length(pg_catalog.replace(definition,needle,'')))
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
