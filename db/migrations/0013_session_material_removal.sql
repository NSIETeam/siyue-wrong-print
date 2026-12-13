-- A classroom association can be removed without changing its canonical material.
-- Existing rows and all source/question/answer/task/file identities are preserved.
BEGIN;
ALTER TABLE session_document ADD COLUMN removed_at TIMESTAMPTZ;
ALTER TABLE session_document ADD COLUMN removed_by BIGINT REFERENCES teacher(id);
ALTER TABLE session_document ADD CONSTRAINT ck_session_document_removal_actor
 CHECK ((removed_at IS NULL AND removed_by IS NULL) OR (removed_at IS NOT NULL AND removed_by IS NOT NULL));
CREATE OR REPLACE VIEW effective_session_document AS
 SELECT sd.session_id,sd.document_id,sd.source_kind,sd.position,sd.display_name
 FROM session_document sd WHERE sd.removed_at IS NULL
 UNION ALL
 SELECT cs.id,d.id,d.source_kind,
   (row_number() OVER(PARTITION BY cs.id ORDER BY d.id)-1)::integer,d.original_name
 FROM classroom_session cs JOIN source_document d ON d.lesson_id=cs.lesson_id
 WHERE NOT cs.materials_managed AND NOT d.association_only
   AND NOT EXISTS (SELECT 1 FROM session_document removed
     WHERE removed.session_id=cs.id AND removed.document_id=d.id AND removed.removed_at IS NOT NULL);
COMMIT;
