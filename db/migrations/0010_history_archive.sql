-- Additive, reversible visibility registry. No business row or file is changed.
BEGIN;
CREATE TABLE history_archive_event (
 id BIGSERIAL PRIMARY KEY,
 object_type TEXT NOT NULL CHECK(object_type IN ('klass','session','document')),
 object_id BIGINT NOT NULL CHECK(object_id>0),
 operation TEXT NOT NULL CHECK(operation IN ('archive','restore')),
 batch_id UUID NOT NULL,
 actor_teacher_id BIGINT NOT NULL REFERENCES teacher(id),
 observed_sha256 CHAR(64) NOT NULL CHECK(observed_sha256 ~ '^[0-9a-f]{64}$'),
 reason TEXT NOT NULL CHECK(length(reason) BETWEEN 3 AND 512),
 created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 UNIQUE(batch_id,object_type,object_id)
);
CREATE INDEX idx_history_archive_current ON history_archive_event(object_type,object_id,id DESC);
CREATE VIEW history_archived_object AS
 SELECT object_type,object_id,created_at AS archived_at,actor_teacher_id,reason,observed_sha256,id AS event_id
 FROM (SELECT DISTINCT ON (object_type,object_id) * FROM history_archive_event
       ORDER BY object_type,object_id,id DESC) latest WHERE operation='archive';
CREATE FUNCTION siyue_klass_visible(kid BIGINT) RETURNS BOOLEAN LANGUAGE sql STABLE AS $$
 SELECT NOT EXISTS(SELECT 1 FROM history_archived_object WHERE object_type='klass' AND object_id=kid)
$$;
CREATE FUNCTION siyue_session_visible(sid BIGINT) RETURNS BOOLEAN LANGUAGE sql STABLE AS $$
 SELECT EXISTS(SELECT 1 FROM classroom_session s WHERE s.id=sid AND siyue_klass_visible(s.klass_id)
   AND NOT EXISTS(SELECT 1 FROM history_archived_object WHERE object_type='session' AND object_id=sid))
$$;
CREATE FUNCTION siyue_document_visible_for(did BIGINT,tid BIGINT) RETURNS BOOLEAN LANGUAGE sql STABLE AS $$
 SELECT NOT EXISTS(SELECT 1 FROM history_archived_object WHERE object_type='document' AND object_id=did)
 OR EXISTS(SELECT 1 FROM effective_session_document e JOIN classroom_session s ON s.id=e.session_id
   JOIN klass k ON k.id=s.klass_id WHERE e.document_id=did AND k.owner_teacher_id=tid
   AND siyue_session_visible(s.id))
$$;
CREATE FUNCTION siyue_lesson_visible(lid BIGINT) RETURNS BOOLEAN LANGUAGE sql STABLE AS $$
 SELECT EXISTS(SELECT 1 FROM classroom_session s WHERE s.lesson_id=lid AND siyue_session_visible(s.id))
 OR EXISTS(SELECT 1 FROM source_document d WHERE d.lesson_id=lid AND NOT EXISTS(
   SELECT 1 FROM history_archived_object a WHERE a.object_type='document' AND a.object_id=d.id))
 OR NOT EXISTS(SELECT 1 FROM classroom_session s WHERE s.lesson_id=lid)
    AND NOT EXISTS(SELECT 1 FROM source_document d WHERE d.lesson_id=lid)
$$;
CREATE FUNCTION siyue_course_visible(cid BIGINT) RETURNS BOOLEAN LANGUAGE sql STABLE AS $$
 SELECT EXISTS(SELECT 1 FROM klass k WHERE k.course_id=cid AND siyue_klass_visible(k.id))
 OR EXISTS(SELECT 1 FROM lesson l WHERE l.course_id=cid AND siyue_lesson_visible(l.id))
 OR NOT EXISTS(SELECT 1 FROM klass k WHERE k.course_id=cid)
    AND NOT EXISTS(SELECT 1 FROM lesson l WHERE l.course_id=cid)
$$;
COMMIT;
