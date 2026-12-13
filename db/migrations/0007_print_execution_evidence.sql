BEGIN;
-- No legacy mapping, accounts, credentials or task-state rewrites.
ALTER TABLE print_job DROP CONSTRAINT print_job_state_check;
ALTER TABLE print_job ADD CONSTRAINT print_job_state_check CHECK
 (state IN ('unmapped','generating','queued','claimed','dispatching','spooling','submitted','uncertain','failed','resolved'));
ALTER TABLE print_job ADD COLUMN execution_key UUID;
ALTER TABLE print_job ADD COLUMN execution JSONB;
ALTER TABLE print_job ADD COLUMN resolution JSONB;
CREATE TABLE print_job_event (
 id BIGSERIAL PRIMARY KEY,
 job_id UUID NOT NULL REFERENCES print_job(id),
 agent_id UUID NOT NULL REFERENCES print_agent(id),
 kind VARCHAR(32) NOT NULL,
 evidence JSONB NOT NULL,
 created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_print_job_event_job ON print_job_event(job_id,id);
-- Developer-issued short-lived, one-use binding codes. No seeded device.
CREATE TABLE print_enrollment (
 code_hash CHAR(64) PRIMARY KEY,
 agent_id UUID NOT NULL REFERENCES print_agent(id),
 expires_at TIMESTAMPTZ NOT NULL,
 used_at TIMESTAMPTZ
);
DROP INDEX idx_campus_queue;
CREATE INDEX idx_campus_queue ON print_job(campus_id,seq)
 WHERE state IN ('generating','queued','claimed','dispatching','spooling','uncertain');
COMMIT;
