"""单讲次一致性校验（方案 A，DATA_MODEL.md V1.1）

业务规则：一节课堂必须且只能对应一个讲次；作答写入、当堂题目查询、
当堂打印任务生成时，验证 question 所属 lesson == session.lesson_id。
历史再打印（session_id 为空 + 显式筛选）不受此限制。
"""
from __future__ import annotations

import psycopg
from src.db.assets import CONTENT_REVIEW_APPROVED_SQL


class LessonMismatchError(Exception):
    """题目不属于目标课堂的讲次（跨讲次写入被拒绝）"""


class SessionConsistencyError(Exception):
    """课堂创建校验失败：班级与讲次不属于同一课程体系"""


def assert_session_consistency(conn, klass_id: int, lesson_id: int) -> None:
    """创建课堂前校验：klass.course_id 必须与 lesson.course_id 一致（T13）。

    一节课只对应一个讲次，且讲次必须来自该班级所属课程体系——
    防止「初一S班的课挂到S+讲次」这类跨体系错配。
    """
    with conn.cursor() as cur:
        cur.execute(
            """SELECT k.course_id, l.course_id FROM klass k, lesson l
               WHERE k.id = %s AND l.id = %s""", (klass_id, lesson_id))
        row = cur.fetchone()
        if not row:
            raise SessionConsistencyError(f"班级或讲次不存在: klass={klass_id} lesson={lesson_id}")
        k_course, l_course = row
        if k_course != l_course:
            raise SessionConsistencyError(
                f"课堂一致性拒绝：班级 {klass_id} 属课程 {k_course}，"
                f"讲次 {lesson_id} 属课程 {l_course}——不允许跨课程体系创建课堂")


def get_session_lesson(conn, session_id: int) -> int:
    with conn.cursor() as cur:
        cur.execute("SELECT lesson_id FROM classroom_session WHERE id=%s", (session_id,))
        row = cur.fetchone()
        if not row:
            raise LessonMismatchError(f"课堂不存在: session_id={session_id}")
        return row[0]


def get_questions_lesson(conn, question_ids: list[int]) -> dict[int, int]:
    """{question_id: lesson_id}——题目经 source_document 归属讲次"""
    if not question_ids:
        return {}
    with conn.cursor() as cur:
        cur.execute(
            """SELECT q.id, sd.lesson_id
               FROM question q JOIN source_document sd ON sd.id = q.source_document_id
               WHERE q.id = ANY(%s)""",
            (question_ids,))
        return dict(cur.fetchall())


def assert_questions_in_session_lesson(conn, session_id: int,
                                       question_ids: list[int]) -> None:
    """作答写入 / 当堂打印生成前的校验：所有题目必须属于该课堂的讲次。"""
    if not question_ids:
        return
    get_session_lesson(conn,session_id)
    rows=conn.execute("SELECT q.id FROM question q JOIN effective_session_document e ON e.document_id=q.source_document_id WHERE e.session_id=%s AND q.id=ANY(%s)",(session_id,question_ids)).fetchall()
    if {r[0] for r in rows}!=set(question_ids):
        raise LessonMismatchError('题目不存在或不属于本课堂已关联资料，拒绝跨讲次作答')


def printable_questions_for_session(conn, session_id: int, student_id: int) -> list[dict]:
    """错题本查询（当堂，含单讲次结构性保证 + 四重打印门禁，02C 收口修正 4）。

    门禁：wrong/incomplete + approved + question active + is_anomaly=false +
    来源文档 active（文档归档排除）。按 source_document 分节顺序返回。
    """
    with conn.cursor() as cur:
        cur.execute(
            f"""SELECT q.id, q.qid, q.source_document_id, ar.result AS error_label
               FROM answer_record ar
               JOIN question q ON q.id = ar.question_id
               JOIN source_document d ON d.id = q.source_document_id
               WHERE ar.session_id = %s AND ar.student_id = %s
                 AND ar.result IN ('wrong', 'incomplete')
                 AND {CONTENT_REVIEW_APPROVED_SQL}
                 AND q.status = 'active'
                 AND d.status = 'active'
               ORDER BY q.source_document_id, q.question_no NULLS LAST,
                        q.page_idx, q.occurrence""",
            (session_id, student_id))
            # 注：以上查询沿 session 出发，question 经 document 必属该讲次（结构性保证）
        cols = ["question_id", "qid", "source_document_id", "error_label"]
        return [dict(zip(cols, r)) for r in cur.fetchall()]
