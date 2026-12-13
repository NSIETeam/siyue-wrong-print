BEGIN;
-- Existing phase-1 reservations stay unmapped and are never auto-enqueued.
ALTER TABLE print_job ADD COLUMN seq BIGSERIAL UNIQUE;
ALTER TABLE print_job ADD COLUMN request_key UUID;
ALTER TABLE print_job ADD COLUMN request_hash CHAR(64);
ALTER TABLE print_job ADD COLUMN state TEXT NOT NULL DEFAULT 'unmapped'
 CHECK (state IN ('unmapped','generating','queued','claimed','dispatching','submitted','uncertain','failed'));
ALTER TABLE print_job ADD COLUMN snapshot JSONB;
ALTER TABLE print_job ADD COLUMN pdf_path TEXT;
ALTER TABLE print_job ADD COLUMN pdf_sha256 CHAR(64);
ALTER TABLE print_job ADD COLUMN pdf_bytes BIGINT;
ALTER TABLE print_job ADD COLUMN pages INTEGER;
ALTER TABLE print_job ADD COLUMN page_manifest JSONB;
ALTER TABLE print_job ADD COLUMN failure_code VARCHAR(64);
ALTER TABLE print_job ADD COLUMN updated_at TIMESTAMPTZ NOT NULL DEFAULT now();
CREATE UNIQUE INDEX uq_print_request ON print_job(owner_teacher_id,request_key) WHERE request_key IS NOT NULL;
CREATE INDEX idx_campus_queue ON print_job(campus_id,seq) WHERE state IN ('generating','queued','claimed','dispatching','uncertain');
ALTER TABLE print_file ADD COLUMN snapshot_hash CHAR(64);
CREATE UNIQUE INDEX uq_personal_snapshot ON print_file(owner_teacher_id,session_id,student_id,snapshot_hash) WHERE snapshot_hash IS NOT NULL;
ALTER TABLE print_agent ADD COLUMN last_seen_at TIMESTAMPTZ;
ALTER TABLE print_agent ADD COLUMN availability TEXT NOT NULL DEFAULT 'ready' CHECK (availability IN ('ready','paused','attention'));
COMMIT;
