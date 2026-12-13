-- Append-only integrity-check and human-confirmation evidence. Original question,
-- asset bytes, answers and print snapshots remain registered in their tables.
BEGIN;
CREATE TABLE question_review_event (
 id BIGSERIAL PRIMARY KEY,
 question_id BIGINT NOT NULL REFERENCES question(id),
 content_token TEXT NOT NULL CHECK(content_token ~ '^[0-9a-f]{64}$'),
 rule_version TEXT NOT NULL,
 source TEXT NOT NULL CHECK(source IN ('system_auto','system_recheck','teacher')),
 outcome TEXT NOT NULL CHECK(outcome IN ('normal','suspicious','repair','approved','rejected','pending')),
 actor_teacher_id BIGINT REFERENCES teacher(id),
 evidence JSONB NOT NULL,
 created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
 CHECK((source='teacher' AND actor_teacher_id IS NOT NULL) OR (source<>'teacher' AND actor_teacher_id IS NULL))
);
CREATE INDEX idx_question_review_event_question ON question_review_event(question_id,id DESC);
COMMIT;
