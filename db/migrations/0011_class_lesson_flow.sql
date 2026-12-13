-- Teacher-scoped reversible hiding. Historical rows, files and tasks stay intact.
BEGIN;
ALTER TABLE klass ADD COLUMN deleted_at TIMESTAMPTZ;
ALTER TABLE classroom_session ADD COLUMN deleted_at TIMESTAMPTZ;
ALTER TABLE classroom_session ADD COLUMN title_override TEXT;
CREATE TABLE catalog_creation_request (
 teacher_id BIGINT NOT NULL REFERENCES teacher(id),
 object_type TEXT NOT NULL CHECK(object_type IN ('klass','session')),
 request_key UUID NOT NULL,
 request_hash CHAR(64) NOT NULL,
 object_id BIGINT NOT NULL CHECK(object_id>0),
 created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 PRIMARY KEY(teacher_id,object_type,request_key)
);
ALTER TABLE classroom_session DROP CONSTRAINT classroom_session_klass_id_lesson_id_session_date_key;
CREATE UNIQUE INDEX idx_session_active_identity ON classroom_session(klass_id,lesson_id,session_date) WHERE deleted_at IS NULL;
CREATE TABLE teacher_deletion_event (
 id BIGSERIAL PRIMARY KEY,
 object_type TEXT NOT NULL CHECK(object_type IN ('klass','session')),
 object_id BIGINT NOT NULL CHECK(object_id>0),
 operation TEXT NOT NULL CHECK(operation IN ('delete','restore')),
 actor_teacher_id BIGINT NOT NULL REFERENCES teacher(id),
 reason TEXT NOT NULL CHECK(length(reason) BETWEEN 3 AND 512),
 created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_teacher_deletion_object ON teacher_deletion_event(object_type,object_id,id DESC);
CREATE OR REPLACE FUNCTION siyue_klass_visible(kid BIGINT) RETURNS BOOLEAN LANGUAGE sql STABLE AS $$
 SELECT EXISTS(SELECT 1 FROM klass k WHERE k.id=kid AND k.deleted_at IS NULL)
 AND NOT EXISTS(SELECT 1 FROM history_archived_object WHERE object_type='klass' AND object_id=kid)
$$;
CREATE OR REPLACE FUNCTION siyue_session_visible(sid BIGINT) RETURNS BOOLEAN LANGUAGE sql STABLE AS $$
 SELECT EXISTS(SELECT 1 FROM classroom_session s WHERE s.id=sid AND s.deleted_at IS NULL AND siyue_klass_visible(s.klass_id)
   AND NOT EXISTS(SELECT 1 FROM history_archived_object WHERE object_type='session' AND object_id=sid))
$$;
COMMIT;
