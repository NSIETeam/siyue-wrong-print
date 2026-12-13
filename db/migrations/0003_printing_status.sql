-- 0003：打印助手安全收口（05-A 实机前）
-- ① 状态枚举新增 printing：助手已开始提交打印命令、结果未确认（超时/结果不明时
--    停留此态待人工核实，防止盲目重打；不凭命令退出码宣称出纸）
-- ② 活跃任务唯一索引纳入 printing：结果不明期间教师也无法另建任务绕过（防重复打印）
BEGIN;

ALTER TABLE print_task DROP CONSTRAINT print_task_status_check;
ALTER TABLE print_task ADD CONSTRAINT print_task_status_check
    CHECK (status IN ('pending', 'downloading', 'printing',
                      'submitted_to_queue', 'failed', 'completed'));

DROP INDEX IF EXISTS uq_print_task_session_active;
CREATE UNIQUE INDEX uq_print_task_session_active
    ON print_task(student_id, session_id)
    WHERE session_id IS NOT NULL
      AND status IN ('pending', 'downloading', 'printing', 'submitted_to_queue');

INSERT INTO schema_migrations(version) VALUES ('0003_printing_status')
    ON CONFLICT DO NOTHING;

COMMIT;
