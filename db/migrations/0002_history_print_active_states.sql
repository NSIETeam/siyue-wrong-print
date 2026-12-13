-- ============================================================
-- 0002_history_print_active_states.sql｜历史打印任务防重扩展
-- 修订：历史再打印（session_id IS NULL）的防重范围从单一 pending 扩展为
--       全部活跃状态（pending / downloading / submitted_to_queue），
--       与当堂打印防重（索引 A）对齐，防止重复提交。
-- 说明：不修改已执行的 0001；采用「删旧建新」版本化迁移。
-- ============================================================
BEGIN;

DROP INDEX IF EXISTS uq_print_task_history_pending;

CREATE UNIQUE INDEX uq_print_task_history_active
    ON print_task(student_id)
    WHERE session_id IS NULL
      AND status IN ('pending', 'downloading', 'submitted_to_queue');

COMMIT;
