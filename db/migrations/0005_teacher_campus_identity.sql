-- Print MVP phase 1: no accounts, credentials, campus seeds or legacy mapping.
BEGIN;

CREATE TABLE teacher (
    id BIGSERIAL PRIMARY KEY,
    username VARCHAR(128) NOT NULL UNIQUE CHECK (length(btrim(username)) > 0),
    password_hash TEXT NOT NULL,
    active BOOLEAN NOT NULL DEFAULT true,
    auth_version INTEGER NOT NULL DEFAULT 1 CHECK (auth_version > 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE campus (
    id BIGSERIAL PRIMARY KEY,
    code VARCHAR(32) NOT NULL UNIQUE,
    name VARCHAR(64) NOT NULL,
    queue_id UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    active BOOLEAN NOT NULL DEFAULT true
);
-- Explicit teaching-material access; sharing grants never grant student access.
CREATE TABLE teacher_course (
    teacher_id BIGINT NOT NULL REFERENCES teacher(id),
    course_id BIGINT NOT NULL REFERENCES course(id),
    can_manage BOOLEAN NOT NULL DEFAULT false,
    PRIMARY KEY (teacher_id, course_id)
);
-- The old teacher_id was an unverified placeholder. Do not reinterpret it.
ALTER TABLE klass ADD COLUMN owner_teacher_id BIGINT REFERENCES teacher(id);
ALTER TABLE klass ADD COLUMN default_campus_id BIGINT REFERENCES campus(id);
ALTER TABLE classroom_session ADD COLUMN campus_id BIGINT REFERENCES campus(id);
ALTER TABLE source_document ADD COLUMN owner_teacher_id BIGINT REFERENCES teacher(id);
ALTER TABLE print_task ADD COLUMN owner_teacher_id BIGINT REFERENCES teacher(id);
ALTER TABLE answer_record_log ADD COLUMN recorded_by BIGINT REFERENCES teacher(id);
CREATE INDEX idx_klass_owner ON klass(owner_teacher_id, id);
CREATE INDEX idx_print_task_owner ON print_task(owner_teacher_id, id);

CREATE TABLE print_agent (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    campus_id BIGINT NOT NULL REFERENCES campus(id),
    name VARCHAR(128) NOT NULL,
    credential_hash CHAR(64) NOT NULL UNIQUE,
    credential_version INTEGER NOT NULL DEFAULT 1 CHECK (credential_version > 0),
    protocol_version INTEGER NOT NULL DEFAULT 2 CHECK (protocol_version = 2),
    printer_name VARCHAR(256),
    active BOOLEAN NOT NULL DEFAULT true,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (campus_id, id)
);
CREATE UNIQUE INDEX uq_one_active_agent_per_campus ON print_agent(campus_id) WHERE active;

-- Reserved, inaccessible to legacy routes. No submission/claim API in phase 1.
CREATE TABLE print_job (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_teacher_id BIGINT NOT NULL REFERENCES teacher(id),
    session_id BIGINT NOT NULL REFERENCES classroom_session(id),
    campus_id BIGINT NOT NULL REFERENCES campus(id),
    agent_id UUID,
    protocol_version INTEGER NOT NULL DEFAULT 2 CHECK (protocol_version = 2),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    FOREIGN KEY (campus_id, agent_id) REFERENCES print_agent(campus_id, id)
);
-- Personal immutable file registration, without generation/download API yet.
CREATE TABLE print_file (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_teacher_id BIGINT NOT NULL REFERENCES teacher(id),
    session_id BIGINT NOT NULL REFERENCES classroom_session(id),
    student_id BIGINT NOT NULL REFERENCES student(id),
    file_path TEXT NOT NULL,
    sha256 CHAR(64) NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    bytes BIGINT NOT NULL CHECK (bytes > 0),
    pages INTEGER NOT NULL CHECK (pages > 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
COMMIT;
