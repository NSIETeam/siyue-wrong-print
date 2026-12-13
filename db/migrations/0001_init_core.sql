-- ============================================================
-- 0001_init_core.sql｜阶段 02 核心表（13 张）
-- 依据：docs/DATA_MODEL.md V1.1（用户确认 13+4 方案与 8 项审核修订）
-- 约定：延后表（teacher/app_user/answer_record_log/question_revision）不建；
--       其引用字段保留可空 bigint 列、无外键（阶段 03/04 补）
-- ============================================================
BEGIN;

CREATE TABLE IF NOT EXISTS schema_migrations (
    version     TEXT PRIMARY KEY,
    applied_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ---------- 3.1 course 课程体系 ----------
CREATE TABLE course (
    id          BIGSERIAL PRIMARY KEY,
    code        TEXT NOT NULL UNIQUE,
    grade       TEXT NOT NULL,
    term        TEXT NOT NULL,
    track       TEXT NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ---------- 3.2 lesson 讲次 ----------
CREATE TABLE lesson (
    id          BIGSERIAL PRIMARY KEY,
    course_id   BIGINT NOT NULL REFERENCES course(id) ON DELETE RESTRICT,
    lesson_no   INT NOT NULL CHECK (lesson_no > 0),
    title       TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (course_id, lesson_no)   -- 不同体系同名讲次不混淆
);

-- ---------- 3.4 klass 班级 ----------
CREATE TABLE klass (
    id          BIGSERIAL PRIMARY KEY,
    course_id   BIGINT NOT NULL REFERENCES course(id) ON DELETE RESTRICT,
    teacher_id  BIGINT,              -- 推迟表引用：可空、无 FK（阶段 03 补 teacher）
    name        TEXT NOT NULL,
    active      BOOLEAN NOT NULL DEFAULT true,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (course_id, name)
);

-- ---------- 3.5 student 学生（允许同班重名，以 id 区分——审核要求 1） ----------
CREATE TABLE student (
    id          BIGSERIAL PRIMARY KEY,
    klass_id    BIGINT NOT NULL REFERENCES klass(id) ON DELETE RESTRICT,
    name        TEXT NOT NULL,
    student_no  TEXT,
    active      BOOLEAN NOT NULL DEFAULT true,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_student_klass ON student(klass_id);

-- ---------- 3.6 classroom_session 当次课堂（单讲次：lesson_id 单值 FK） ----------
CREATE TABLE classroom_session (
    id            BIGSERIAL PRIMARY KEY,
    klass_id      BIGINT NOT NULL REFERENCES klass(id) ON DELETE RESTRICT,
    lesson_id     BIGINT NOT NULL REFERENCES lesson(id) ON DELETE RESTRICT,
    session_date  DATE NOT NULL,
    status        TEXT NOT NULL DEFAULT 'prepared'
                  CHECK (status IN ('prepared', 'grading', 'completed')),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (klass_id, lesson_id, session_date)
);

-- ---------- 3.7 session_student 课堂名单快照 ----------
CREATE TABLE session_student (
    id          BIGSERIAL PRIMARY KEY,
    session_id  BIGINT NOT NULL REFERENCES classroom_session(id) ON DELETE RESTRICT,
    student_id  BIGINT NOT NULL REFERENCES student(id) ON DELETE RESTRICT,
    attendance  TEXT NOT NULL DEFAULT 'present'
                CHECK (attendance IN ('present', 'absent', 'temporary_in')),
    note        TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (session_id, student_id)
);

-- ---------- 3.8 source_document 原始文档 ----------
CREATE TABLE source_document (
    id                    BIGSERIAL PRIMARY KEY,
    lesson_id             BIGINT NOT NULL REFERENCES lesson(id) ON DELETE RESTRICT,
    source_kind           TEXT NOT NULL DEFAULT 'other'
                          CHECK (source_kind IN ('pretest', 'classroom_test', 'handout', 'other')),
    file_type             TEXT NOT NULL CHECK (file_type IN ('DOCX', 'PDF')),
    original_name         TEXT NOT NULL,
    original_sha256       CHAR(64) NOT NULL,
    original_bytes        BIGINT,
    original_path         TEXT NOT NULL,          -- 大文件库外存储
    converted_pdf_sha256  CHAR(64),
    converted_pdf_path    TEXT,
    wps_task_id           TEXT,
    convert_status        TEXT NOT NULL DEFAULT 'not_needed'
                          CHECK (convert_status IN (              -- E3-03A 状态机具体枚举
                              'not_needed', 'pending', 'success', 'already_done', 'recovered',
                              'failed_upload', 'failed_verify_upload', 'failed_auth',
                              'failed_submit', 'failed_submit_network', 'poll_timeout',
                              'pdf_download_failed', 'needs_manual_check', 'wps_task_failed')),
    status                TEXT NOT NULL DEFAULT 'active'
                          CHECK (status IN ('active', 'archived')),
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (lesson_id, original_sha256)  -- 同讲次幂等；同文件跨讲次=独立记录（审核要求 2）
);

-- ---------- 3.9 question 题目 ----------
CREATE TABLE question (
    id                  BIGSERIAL PRIMARY KEY,
    source_document_id  BIGINT NOT NULL REFERENCES source_document(id) ON DELETE RESTRICT,
    qid                 TEXT NOT NULL,   -- Q-{DOCX|PDF}-{sha8}-p{页}-{题号}[-rN]，迁移原样保留
    original_no         TEXT NOT NULL,
    question_no         INT,
    page_idx            INT NOT NULL,
    occurrence          INT NOT NULL DEFAULT 1,
    content_height_pt   NUMERIC,
    template_height_pt  NUMERIC,
    override_template   TEXT NOT NULL DEFAULT 'auto'
                        CHECK (override_template IN ('auto', 'single', 'double')),
    review_status       TEXT NOT NULL DEFAULT 'pending'
                        CHECK (review_status IN ('pending', 'approved', 'rejected')),
    review_note         TEXT,
    reviewed_by         BIGINT,          -- 推迟表引用：可空、无 FK（阶段 03 补 app_user）
    reviewed_at         TIMESTAMPTZ,
    parent_question_id  BIGINT REFERENCES question(id) ON DELETE RESTRICT,  -- 子问预留
    question_kind       TEXT NOT NULL DEFAULT 'normal'
                        CHECK (question_kind IN ('normal', 'main_with_subs', 'sub')),
    is_anomaly          BOOLEAN NOT NULL DEFAULT false,
    status              TEXT NOT NULL DEFAULT 'active'
                        CHECK (status IN ('active', 'archived')),
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (source_document_id, qid)     -- 同文档幂等
);
CREATE INDEX idx_question_review ON question(review_status, source_document_id);
CREATE INDEX idx_question_parent ON question(parent_question_id);

-- ---------- 3.10 crop_region 裁切区域（1:N，跨页预留） ----------
CREATE TABLE crop_region (
    id           BIGSERIAL PRIMARY KEY,
    question_id  BIGINT NOT NULL REFERENCES question(id) ON DELETE CASCADE,
    seq          INT NOT NULL CHECK (seq >= 0),   -- 0=主区域；>=1=跨页延伸
    page_idx     INT NOT NULL,
    y_start      NUMERIC NOT NULL,
    y_end        NUMERIC NOT NULL CHECK (y_end > y_start),
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (question_id, seq)
);

-- ---------- 3.11 question_asset 题目资源（版本化） ----------
CREATE TABLE question_asset (
    id            BIGSERIAL PRIMARY KEY,
    question_id   BIGINT NOT NULL REFERENCES question(id) ON DELETE CASCADE,
    version       INT NOT NULL DEFAULT 1,
    asset_path    TEXT NOT NULL,      -- 大文件库外存储
    asset_sha256  CHAR(64) NOT NULL,
    asset_bytes   BIGINT,
    render_info   JSONB,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (question_id, version)
);

-- ---------- 3.12 answer_record 作答记录 ----------
CREATE TABLE answer_record (
    id               BIGSERIAL PRIMARY KEY,
    session_id       BIGINT NOT NULL REFERENCES classroom_session(id) ON DELETE RESTRICT,
    student_id       BIGINT NOT NULL REFERENCES student(id) ON DELETE RESTRICT,
    question_id      BIGINT NOT NULL REFERENCES question(id) ON DELETE RESTRICT,
    sub_question_id  BIGINT REFERENCES question(id) ON DELETE RESTRICT,
    result           TEXT NOT NULL CHECK (result IN ('correct', 'wrong', 'incomplete')),
    recorded_by      BIGINT,          -- 推迟表引用：可空、无 FK（阶段 03 补 app_user）
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (session_id, student_id, question_id)   -- 当前记录唯一
);
CREATE INDEX idx_answer_wrong ON answer_record(student_id)
    WHERE result IN ('wrong', 'incomplete');       -- 错题本高频查询

-- ---------- 3.15 print_task 打印任务 ----------
CREATE TABLE print_task (
    id           BIGSERIAL PRIMARY KEY,
    student_id   BIGINT NOT NULL REFERENCES student(id) ON DELETE RESTRICT,
    session_id   BIGINT REFERENCES classroom_session(id) ON DELETE RESTRICT,  -- 空=历史再打印
    print_scope  JSONB,
    pdf_path     TEXT,               -- 可空：pending 生成前无 PDF（审核要求 3）
    pdf_sha256   CHAR(64),
    pdf_bytes    BIGINT,
    page_count   INT,
    status       TEXT NOT NULL DEFAULT 'pending'
                 CHECK (status IN ('pending', 'downloading', 'submitted_to_queue', 'failed', 'completed')),
    failure_note TEXT,
    created_by   BIGINT,             -- 推迟表引用：可空、无 FK
    printed_at   TIMESTAMPTZ,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- 防重 A（当堂）：同学生同课堂仅一个活跃任务；failed 可补打
CREATE UNIQUE INDEX uq_print_task_session_active
    ON print_task(student_id, session_id)
    WHERE session_id IS NOT NULL
      AND status IN ('pending', 'downloading', 'submitted_to_queue');
-- 防重 B（历史再打印）：同学生同时仅一个 pending 历史任务
CREATE UNIQUE INDEX uq_print_task_history_pending
    ON print_task(student_id)
    WHERE session_id IS NULL AND status = 'pending';

-- ---------- 3.16 print_task_item 打印题目快照 ----------
CREATE TABLE print_task_item (
    id             BIGSERIAL PRIMARY KEY,
    print_task_id  BIGINT NOT NULL REFERENCES print_task(id) ON DELETE CASCADE,
    question_id    BIGINT NOT NULL REFERENCES question(id) ON DELETE RESTRICT,  -- 归档不删
    qid_snapshot   TEXT NOT NULL,
    error_label    TEXT NOT NULL CHECK (error_label IN ('wrong', 'incomplete')),
    seq            INT NOT NULL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

COMMIT;
