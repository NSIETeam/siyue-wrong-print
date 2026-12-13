-- Explicit per-classroom material links. Existing records retain legacy scope.
BEGIN;
ALTER TABLE classroom_session ADD COLUMN materials_managed BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE source_document ADD COLUMN association_only BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE student ADD COLUMN session_only BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE student ADD COLUMN creation_key UUID;
CREATE UNIQUE INDEX uq_student_creation_key ON student(klass_id,creation_key) WHERE creation_key IS NOT NULL;
ALTER TABLE session_student ADD COLUMN creation_key UUID;
CREATE UNIQUE INDEX uq_session_student_creation_key ON session_student(session_id,creation_key) WHERE creation_key IS NOT NULL;
CREATE TABLE session_document (
 session_id BIGINT NOT NULL REFERENCES classroom_session(id),
 document_id BIGINT NOT NULL REFERENCES source_document(id),
 source_kind TEXT NOT NULL CHECK(source_kind IN ('pretest','classroom_test','handout','other')),
 position INTEGER NOT NULL CHECK(position>=0),
 display_name TEXT NOT NULL,
 created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 PRIMARY KEY(session_id,document_id), UNIQUE(session_id,position)
);
CREATE INDEX idx_session_document_document ON session_document(document_id,session_id);
CREATE VIEW effective_session_document AS
 SELECT sd.session_id,sd.document_id,sd.source_kind,sd.position,sd.display_name FROM session_document sd
 UNION ALL
 SELECT cs.id,d.id,d.source_kind,(row_number() OVER(PARTITION BY cs.id ORDER BY d.id)-1)::integer,d.original_name
 FROM classroom_session cs JOIN source_document d ON d.lesson_id=cs.lesson_id WHERE NOT cs.materials_managed AND NOT d.association_only;
CREATE TABLE lesson_import_request (
 teacher_id BIGINT NOT NULL REFERENCES teacher(id), request_key UUID NOT NULL,
 request_hash CHAR(64) NOT NULL, response JSONB NOT NULL,
 created_at TIMESTAMPTZ NOT NULL DEFAULT now(), PRIMARY KEY(teacher_id,request_key)
);
COMMIT;
