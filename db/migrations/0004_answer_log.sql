-- 0004：作答修改审计（04-UI 最终业务规则：批改结果始终允许修改，保留追踪记录）
BEGIN;

CREATE TABLE IF NOT EXISTS answer_record_log (
    id          BIGSERIAL PRIMARY KEY,
    session_id  BIGINT NOT NULL REFERENCES classroom_session(id) ON DELETE RESTRICT,
    student_id  BIGINT NOT NULL REFERENCES student(id) ON DELETE RESTRICT,
    question_id BIGINT NOT NULL REFERENCES question(id) ON DELETE RESTRICT,
    old_result  TEXT,                    -- NULL = 新增记录
    new_result  TEXT NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_answer_log_session_student
    ON answer_record_log(session_id, student_id, created_at);

INSERT INTO schema_migrations(version) VALUES ('0004_answer_log')
    ON CONFLICT DO NOTHING;

COMMIT;
