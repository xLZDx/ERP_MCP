-- S12/S13: bind the organization inside the approved payload to the organization of the change record.
-- 009 compares the envelope scope and the payload digest with the record, but never the organization_ref
-- inside the payload. ChangeProposal and parse_proposal refuse such a mismatch, the ledger did not.
-- Only that check is added; the rest of envelope_check is the 009 body with the attributes 009 sets.
-- Approvals stored before this migration are not re-examined.
BEGIN;
DO $mig$
BEGIN
 IF living.record_migration('041', ARRAY['001','002','003','004','005','006','007','008','009','010','011','012','013','014','015','016','017','018','019','020','021','022','023','024','025','026','027','030','031','032','033','034','035','036','037','038','039','040']) THEN
  EXECUTE $body$
CREATE OR REPLACE FUNCTION change_ledger.envelope_check(p_rec change_ledger.records, p_env jsonb, p_nonce text)
RETURNS void LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
DECLARE pv jsonb; bsd jsonb;
BEGIN
 IF p_env IS NULL OR jsonb_typeof(p_env)<>'object' THEN RAISE EXCEPTION 'SCHEMA_INVALID'; END IF;
 pv := p_env->'preview_digest'; bsd := p_env->'business_state_digest';
 IF pv IS NULL OR jsonb_typeof(pv)<>'string' OR (pv #>> '{}') !~ '^[a-f0-9]{64}$' THEN
  RAISE EXCEPTION 'SCHEMA_INVALID';
 END IF;
 IF bsd IS NULL OR jsonb_typeof(bsd) NOT IN ('null','string')
  OR (jsonb_typeof(bsd)='string' AND (bsd #>> '{}') !~ '^[a-f0-9]{64}$') THEN
  RAISE EXCEPTION 'SCHEMA_INVALID';
 END IF;
 IF p_env->'payload' IS NULL OR jsonb_typeof(p_env->'payload') NOT IN ('null','object') THEN
  RAISE EXCEPTION 'SCHEMA_INVALID';
 END IF;
 -- operation-specific payload rule (as ChangeProposal): drafts carry an object, POST / UNPOST carry JSON null
 IF jsonb_typeof(p_env->'payload') IS DISTINCT FROM
    (CASE WHEN p_rec.kind IN ('CREATE_DRAFT','UPDATE_DRAFT') THEN 'object' ELSE 'null' END) THEN
  RAISE EXCEPTION 'SCHEMA_INVALID';
 END IF;
 IF (p_env - 'payload' - 'business_state_digest' - 'preview_digest')
    IS DISTINCT FROM change_ledger.envelope_expected(p_rec,p_nonce) THEN
  RAISE EXCEPTION 'DIGEST_MISMATCH';          -- stale preview or substituted field
 END IF;
 IF change_ledger.envelope_payload_digest(p_env) IS DISTINCT FROM p_rec.payload_digest THEN
  RAISE EXCEPTION 'DIGEST_MISMATCH';          -- payload does not recompute to the digest
 END IF;
 -- The payload is what reaches 1C, so its organization must be the one that was proposed and approved (I15).
 IF jsonb_typeof(p_env->'payload')='object'
    AND p_env->'payload'->'organization_ref' IS DISTINCT FROM to_jsonb(p_rec.organization_ref) THEN
  RAISE EXCEPTION 'SCOPE_MISMATCH' USING ERRCODE='P0001';
 END IF;
END $fn$;
  $body$;
 END IF;
END
$mig$;
COMMIT;
