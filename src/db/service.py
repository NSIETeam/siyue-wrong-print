"""最小业务服务层（阶段 02）：数据库错题 → Question 重建 → 个性化组卷 → 打印登记

复用已有组件，不新增数据表、不改 PDF 模块：
  - src/db/validate.py：单讲次校验（assert_questions_in_session_lesson）
                        + 课堂一致性校验（assert_session_consistency）
  - src/models.Question：组卷所需的统一题目结构（从 DB 行重建）
  - src/composers.compose_student_pdf：既有组卷模块（E3-02 已验收，不改）

统一校验（所有写入路径强制）：
  - 作答写入：题目属于该课堂讲次 + 学生属于当堂名单
  - 打印生成：仅 approved + active 题目；当堂打印全部题目同讲次
"""
from __future__ import annotations

import hashlib
import os
import uuid
from contextlib import contextmanager
from pathlib import Path

import psycopg
import pymupdf

from src.composers import compose_student_pdf
from src.models import Question, CropRegion
from src.db.validate import (assert_questions_in_session_lesson,
                             assert_session_consistency,
                             LessonMismatchError)


class AnswerValidationError(Exception):
    """作答写入校验失败（跨讲次 / 非当堂学生）"""


# ---------------- 基础实体：创建或读取（模拟数据入口） ----------------

def _catalog_create(conn,table,key_columns,values,columns,insert_values):
    # Closed internal table/column names only. Serialize first-insert races even
    # where the legacy student model has no matching UNIQUE constraint.
    import json
    with grading_transaction(conn):
        if table=='student':
            from src.db.content_control import lock_lesson
            lock_lesson(conn,0)
            if not conn.execute('SELECT id FROM klass WHERE id=%s AND siyue_klass_visible(id) FOR SHARE',(values[0],)).fetchone():
                raise AnswerValidationError('班级不存在或已删除/归档，未添加学生')
        with conn.cursor() as cur:
            identity=json.dumps([table,*values],ensure_ascii=False,separators=(',',':'))
            cur.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 1397312838))',(identity,))
            condition=' AND '.join(column+'=%s' for column in key_columns)
            if table=='student':condition+=' AND NOT session_only'
            cur.execute(f'SELECT id FROM {table} WHERE {condition} ORDER BY id LIMIT 1',values)
            existing=cur.fetchone()
            if existing:return existing[0]
            placeholders=','.join('%s' for _ in columns)
            cur.execute(f"INSERT INTO {table}({','.join(columns)}) VALUES ({placeholders}) RETURNING id",insert_values)
            return cur.fetchone()[0]


def get_or_create_course(conn, code: str, grade: str, term: str, track: str) -> int:
    return _catalog_create(conn,'course',('code',),(code,),('code','grade','term','track'),(code,grade,term,track))


def get_or_create_lesson(conn, course_id: int, lesson_no: int, title: str = '') -> int:
    return _catalog_create(conn,'lesson',('course_id','lesson_no'),(course_id,lesson_no),
                           ('course_id','lesson_no','title'),(course_id,lesson_no,title or f'第{lesson_no}讲'))


def get_or_create_klass(conn, course_id: int, name: str) -> int:
    return _catalog_create(conn,'klass',('course_id','name'),(course_id,name),('course_id','name'),(course_id,name))


def get_or_create_student(conn, klass_id: int, name: str, student_no: str = '') -> int:
    if student_no:
        return _catalog_create(conn,'student',('klass_id','name','student_no'),(klass_id,name,student_no),
                               ('klass_id','name','student_no'),(klass_id,name,student_no))
    # Preserve existing meaning: no student number means a new person; do not
    # merge people merely because their names match.
    with grading_transaction(conn):
        from src.db.content_control import lock_lesson
        lock_lesson(conn,0)
        if not conn.execute('SELECT id FROM klass WHERE id=%s AND siyue_klass_visible(id) FOR SHARE',(klass_id,)).fetchone():
            raise AnswerValidationError('班级不存在或已删除/归档，未添加学生')
        with conn.cursor() as cur:
            cur.execute('INSERT INTO student(klass_id,name,student_no) VALUES (%s,%s,%s) RETURNING id',(klass_id,name,student_no))
            return cur.fetchone()[0]


_INHERIT_CLASS_CAMPUS = object()


def create_session(conn, klass_id: int, lesson_id: int, session_date: str, *, campus_id=_INHERIT_CLASS_CAMPUS) -> int:
    """首次创建继承班级固定校区/名单；重复请求保留原课堂，不隐式补齐或改路由。"""
    assert_session_consistency(conn, klass_id, lesson_id)
    with grading_transaction(conn):
        from src.db.content_control import lock_lesson
        lock_lesson(conn,lesson_id)
        with conn.cursor() as cur:
            cur.execute('SELECT default_campus_id FROM klass WHERE id=%s AND siyue_klass_visible(id) FOR SHARE',(klass_id,))
            current_class=cur.fetchone()
            if not current_class:raise AnswerValidationError("班级不存在或已归档，未创建课堂")
            fixed_campus = current_class[0]
            if campus_id is not _INHERIT_CLASS_CAMPUS and campus_id != fixed_campus:
                raise AnswerValidationError('课堂校区由班级固定校区决定，不能单独选择或清空')
            # NULL/disabled historical mapping does not block teaching. New printing
            # validates routing separately; this function never guesses a mapping.
            campus_id = fixed_campus
            cur.execute("""INSERT INTO classroom_session(klass_id,lesson_id,session_date,campus_id)
                           VALUES (%s,%s,%s,%s)
                           ON CONFLICT (klass_id,lesson_id,session_date) WHERE deleted_at IS NULL DO NOTHING
                           RETURNING id""", (klass_id,lesson_id,session_date,campus_id))
            created = cur.fetchone()
            if created:
                sid = created[0]
                # A new legacy-style classroom must not implicitly reattach
                # archived lesson documents. Preserve old physical links/view;
                # freeze only this newly created classroom's visible inputs.
                cur.execute("""SELECT 1 FROM source_document d JOIN history_archived_object a
                               ON a.object_type='document' AND a.object_id=d.id
                               WHERE d.lesson_id=%s LIMIT 1""",(lesson_id,))
                if cur.fetchone():
                    cur.execute('UPDATE classroom_session SET materials_managed=true WHERE id=%s',(sid,))
                    cur.execute("""INSERT INTO session_document(session_id,document_id,source_kind,position,display_name)
                         SELECT %s,d.id,d.source_kind,(row_number() OVER(ORDER BY d.id)-1)::integer,d.original_name
                         FROM source_document d WHERE d.lesson_id=%s AND NOT d.association_only
                           AND NOT EXISTS(SELECT 1 FROM history_archived_object a
                                          WHERE a.object_type='document' AND a.object_id=d.id)""",(sid,lesson_id))
                # 仅首次创建课堂复制；后续变化必须显式调用backfill。
                cur.execute("""INSERT INTO session_student(session_id,student_id,attendance)
                               SELECT %s,s.id,'present' FROM student s
                               WHERE s.klass_id=%s AND s.active AND NOT s.session_only
                               ON CONFLICT (session_id,student_id) DO NOTHING""", (sid,klass_id))
            else:
                cur.execute("""SELECT id FROM classroom_session
                               WHERE klass_id=%s AND lesson_id=%s AND session_date=%s AND deleted_at IS NULL""",
                            (klass_id,lesson_id,session_date))
                sid = cur.fetchone()[0]
    return sid


# ---------------- 作答记录（统一校验） ----------------

# q / d 为所有当前可批改、统计与当堂错题查询使用的固定别名。
# 历史查询保留独立语义，不删除已归档题目的历史作答。
from src.db.assets import APPROVED_CONTENT_SQL, CONTENT_REVIEW_APPROVED_SQL

GRADABLE_QUESTION_SQL = "q.status='active' AND d.status='active' AND " + CONTENT_REVIEW_APPROVED_SQL


def _positive_id(value: int) -> bool:
    return type(value) is int and 0 < value <= 9223372036854775807


@contextmanager
def grading_transaction(conn):
    """短业务事务：答案、既有审计字段与课堂状态一同提交或回滚。"""
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def lock_grading_session(conn, session_id: int) -> tuple:
    """所有名单/考勤/作答写入口先锁父课堂，保护尚不存在的首条答案。

    锁顺序：classroom_session -> 目标session_student -> student共享锁 -> 文档ID -> 题目ID。
    仅在短SQL事务内持锁；不包含网络、PDF或打印操作。
    """
    if not _positive_id(session_id):
        raise AnswerValidationError("课堂ID必须是有效正整数")
    from src.db.content_control import lock_lesson
    with conn.cursor() as cur:
        cur.execute('SELECT lesson_id FROM classroom_session WHERE id=%s AND siyue_session_visible(id)',(session_id,))
        lesson=cur.fetchone()
    if not lesson:raise AnswerValidationError(f'课堂不存在: {session_id}')
    lock_lesson(conn,lesson[0])
    with conn.cursor() as cur:
        cur.execute("SELECT klass_id, lesson_id, status FROM classroom_session WHERE id=%s AND siyue_session_visible(id) FOR UPDATE",
                    (session_id,))
        row = cur.fetchone()
    if not row:
        raise AnswerValidationError(f"课堂不存在: {session_id}")
    return row


def require_grading_student(conn, session_id: int, student_id: int) -> None:
    """资格来自当讲快照；退班者保留历史读取，但不再参与课堂批改。"""
    if not _positive_id(student_id):
        raise AnswerValidationError("学生ID必须是有效正整数")
    with conn.cursor() as cur:
        cur.execute("SELECT attendance FROM session_student WHERE session_id=%s AND student_id=%s FOR UPDATE",
                    (session_id,student_id))
        row = cur.fetchone()
    if not row:
        raise AnswerValidationError(f"非当堂学生：学生 {student_id} 不在课堂 {session_id} 的当次名单中")
    if row[0] not in ("present", "temporary_in"):
        raise AnswerValidationError(f"学生 {student_id} 当堂状态为 {row[0]}，拒绝批改")
    with conn.cursor() as cur:
        cur.execute("SELECT s.active FROM student s JOIN klass k ON k.id=s.klass_id WHERE s.id=%s AND siyue_klass_visible(k.id) FOR SHARE OF s", (student_id,))
        student = cur.fetchone()
    if not student or not student[0]:
        raise AnswerValidationError("学生已退班，保留历史记录但不能继续课堂批改")


def locked_gradable_questions(conn, lesson_id: int, session_id: int | None = None) -> list[int]:
    """Same immutable canonical question IDs, restricted to this classroom's links."""
    with conn.cursor() as cur:
        if session_id is None:
            cur.execute("SELECT id FROM source_document WHERE lesson_id=%s ORDER BY id FOR SHARE",(lesson_id,));cur.fetchall()
            cur.execute(f"SELECT q.id,({GRADABLE_QUESTION_SQL}) FROM question q JOIN source_document d ON d.id=q.source_document_id WHERE d.lesson_id=%s ORDER BY q.id FOR SHARE OF q",(lesson_id,))
        else:
            cur.execute("SELECT d.id FROM effective_session_document e JOIN source_document d ON d.id=e.document_id WHERE e.session_id=%s ORDER BY d.id FOR SHARE OF d",(session_id,));cur.fetchall()
            cur.execute(f"SELECT q.id,({GRADABLE_QUESTION_SQL}) FROM effective_session_document e JOIN source_document d ON d.id=e.document_id JOIN question q ON q.source_document_id=d.id WHERE e.session_id=%s ORDER BY e.position,q.question_no NULLS LAST,q.page_idx,q.occurrence,q.id FOR SHARE OF q",(session_id,))
        return [row[0] for row in cur.fetchall() if row[1]]


def refresh_grading_status(conn, session_id: int, question_ids: list[int],
                           *, allow_complete: bool = False, start_grading: bool = False) -> str:
    """只有显式finalize可宣布完成；其他写入口只能开始批改/撤销过期完成。"""
    with conn.cursor() as cur:
        cur.execute("SELECT status FROM classroom_session WHERE id=%s", (session_id,))
        previous = cur.fetchone()[0]
        cur.execute("""SELECT COUNT(*) FROM session_student ss JOIN student s ON s.id=ss.student_id
                       WHERE ss.session_id=%s AND s.active AND ss.attendance IN ('present','temporary_in')""", (session_id,))
        participants = cur.fetchone()[0]
        missing = True
        if participants and question_ids:
            cur.execute("""SELECT EXISTS(
                SELECT 1 FROM session_student ss JOIN student s ON s.id=ss.student_id
                CROSS JOIN unnest(%s::bigint[]) AS q(id)
                WHERE ss.session_id=%s AND s.active AND ss.attendance IN ('present','temporary_in')
                  AND NOT EXISTS (SELECT 1 FROM answer_record ar
                    WHERE ar.session_id=ss.session_id AND ar.student_id=ss.student_id AND ar.question_id=q.id))""",
                        (question_ids,session_id))
            missing = cur.fetchone()[0]
        from src.db.lesson_materials import materials
        if any(not item['ready'] for item in materials(conn,session_id)):missing=True
        current = previous
        if allow_complete:
            current = "completed" if not missing else "grading"
        elif (previous == "completed" and missing) or (previous == "prepared" and start_grading):
            current = "grading"
        if current != previous:
            cur.execute("UPDATE classroom_session SET status=%s, updated_at=now() WHERE id=%s", (current,session_id))
    return current


def current_session_statuses(conn,rows):
    result={row['id']:row['status'] for row in rows}
    from src.db.lesson_materials import materials
    for row in rows:
        if row['status']!='completed':continue
        sid=row['id'];docs=materials(conn,sid)
        qids=[r[0] for r in conn.execute(f"SELECT q.id FROM effective_session_document e JOIN source_document d ON d.id=e.document_id JOIN question q ON q.source_document_id=d.id WHERE e.session_id=%s AND {GRADABLE_QUESTION_SQL}",(sid,))]
        people=conn.execute("SELECT ss.student_id FROM session_student ss JOIN student s ON s.id=ss.student_id WHERE ss.session_id=%s AND s.active AND ss.attendance IN ('present','temporary_in')",(sid,)).fetchall()
        missing=True
        if qids and people:
            missing=conn.execute("SELECT EXISTS(SELECT 1 FROM unnest(%s::bigint[]) s(id) CROSS JOIN unnest(%s::bigint[]) q(id) WHERE NOT EXISTS(SELECT 1 FROM answer_record a WHERE a.session_id=%s AND a.student_id=s.id AND a.question_id=q.id))",([r[0] for r in people],qids,sid)).fetchone()[0]
        if missing or not docs or any(not d['ready'] for d in docs):result[sid]='grading'
    return result


def current_session_status(conn,session_id,stored_status):
    return current_session_statuses(conn,[{'id':session_id,'status':stored_status}])[session_id]


def record_answer(conn, session_id: int, student_id: int, question_id: int, result: str, *, recorded_by=None) -> None:
    """三态始终可修正；同题同值幂等，审计old_result为此前实际提交值。"""
    if result not in ("correct", "wrong", "incomplete"):
        raise AnswerValidationError("非法作答状态")
    if not _positive_id(question_id):
        raise AnswerValidationError("题目ID必须是有效正整数")
    with grading_transaction(conn):
        _, lesson_id, _ = lock_grading_session(conn, session_id)
        require_grading_student(conn, session_id, student_id)
        assert_questions_in_session_lesson(conn, session_id, [question_id])
        gradable = locked_gradable_questions(conn, lesson_id,session_id)
        with conn.cursor() as cur:
            cur.execute("SELECT result FROM answer_record WHERE session_id=%s AND student_id=%s AND question_id=%s FOR UPDATE",
                        (session_id,student_id,question_id))
            prev = cur.fetchone()
            old_result = prev[0] if prev else None
            if question_id not in gradable:
                # 用户确认的历史例外只放宽归档状态，不能放宽审核/异常/资格门禁。
                cur.execute(f"""SELECT {CONTENT_REVIEW_APPROVED_SQL}
                               AND (q.status='archived' OR d.status='archived')
                               FROM question q JOIN source_document d ON d.id=q.source_document_id
                               WHERE q.id=%s AND EXISTS(SELECT 1 FROM effective_session_document e WHERE e.session_id=%s AND e.document_id=d.id)""", (question_id,session_id))
                archived = cur.fetchone()
                if old_result is None or not archived or not archived[0]:
                    raise AnswerValidationError("题目未通过当前审核门禁，不能新增作答；归档仅允许纠正已有记录")
            if old_result != result:
                cur.execute("""INSERT INTO answer_record(session_id,student_id,question_id,result,recorded_by)
                               VALUES (%s,%s,%s,%s,%s)
                               ON CONFLICT (session_id,student_id,question_id)
                               DO UPDATE SET result=EXCLUDED.result, recorded_by=COALESCE(EXCLUDED.recorded_by,answer_record.recorded_by), updated_at=now()""",
                            (session_id,student_id,question_id,result,recorded_by))
                cur.execute("""INSERT INTO answer_record_log
                               (session_id,student_id,question_id,old_result,new_result,recorded_by)
                               VALUES (%s,%s,%s,%s,%s,%s)""", (session_id,student_id,question_id,old_result,result,recorded_by))
        refresh_grading_status(conn,session_id,gradable,start_grading=True)


def finalize_grading(conn, session_id: int, student_id: int, *,
                     confirmed_question_ids: list[int] | None = None,
                     confirmed_unmarked_ids: list[int] | None = None, recorded_by=None) -> int:
    """仅补明确确认的真正缺失题；不覆盖wrong/incomplete/correct。

    两个确认集合来自前端排空保存、读取权威答案后的二次确认。题集变化或
    出现未经确认的缺失题均409；重复请求允许已补齐的确认题，保持幂等。
    旧客户端无缺题时可继续完成，有缺题时必须升级确认契约。
    """
    with grading_transaction(conn):
        _, lesson_id, _ = lock_grading_session(conn,session_id)
        require_grading_student(conn,session_id,student_id)
        from src.db.lesson_materials import require_ready
        require_ready(conn,session_id)
        gradable = locked_gradable_questions(conn,lesson_id,session_id)
        if not gradable:
            raise AnswerValidationError("没有可批改题目，不能完成批改")
        with conn.cursor() as cur:
            cur.execute("SELECT question_id FROM answer_record WHERE session_id=%s AND student_id=%s",
                        (session_id,student_id))
            answered = {row[0] for row in cur.fetchall()}
        missing = set(gradable) - answered
        if confirmed_question_ids is None or confirmed_unmarked_ids is None:
            if missing:
                raise AnswerValidationError("confirmation_required：存在未标记题，请核对保存状态并二次确认")
        else:
            for ids in (confirmed_question_ids,confirmed_unmarked_ids):
                if any(not _positive_id(q) for q in ids) or len(set(ids)) != len(ids):
                    raise AnswerValidationError("确认题目ID必须是无重复的有效正整数")
            expected, confirmed = set(confirmed_question_ids), set(confirmed_unmarked_ids)
            if expected != set(gradable) or not confirmed.issubset(expected) or not missing.issubset(confirmed):
                raise AnswerValidationError("confirmation_changed：题目资格或未标记集合已变化，请刷新后重新确认")
        n = 0
        with conn.cursor() as cur:
            for question_id in sorted(missing):
                cur.execute("""INSERT INTO answer_record(session_id,student_id,question_id,result,recorded_by)
                               VALUES (%s,%s,%s,'correct',%s)
                               ON CONFLICT (session_id,student_id,question_id) DO NOTHING
                               RETURNING question_id""", (session_id,student_id,question_id,recorded_by))
                if cur.fetchone():
                    n += 1
                    cur.execute("""INSERT INTO answer_record_log
                                   (session_id,student_id,question_id,old_result,new_result,recorded_by)
                                   VALUES (%s,%s,%s,NULL,'correct',%s)""", (session_id,student_id,question_id,recorded_by))
        refresh_grading_status(conn,session_id,gradable,allow_complete=True)
    return n


# ---------------- 错题查询 ----------------

def session_wrong_questions(conn, session_id: int, student_id: int) -> list[dict]:
    # Leave removes eligibility for NEW output, never mutates existing answers/files.
    participant=conn.execute("SELECT 1 FROM session_student ss JOIN student s ON s.id=ss.student_id WHERE ss.session_id=%s AND ss.student_id=%s AND s.active AND ss.attendance IN ('present','temporary_in')",(session_id,student_id)).fetchone()
    if not participant:return []
    with conn.cursor() as cur:
        cur.execute(f"""SELECT q.id,q.qid,q.source_document_id,ar.result,e.source_kind,e.display_name,e.position
          FROM answer_record ar JOIN question q ON q.id=ar.question_id
          JOIN source_document d ON d.id=q.source_document_id
          JOIN effective_session_document e ON e.session_id=ar.session_id AND e.document_id=d.id
          WHERE ar.session_id=%s AND ar.student_id=%s AND ar.result IN ('wrong','incomplete') AND {GRADABLE_QUESTION_SQL}
          ORDER BY e.position,q.question_no NULLS LAST,q.page_idx,q.occurrence,q.id""",(session_id,student_id))
        cols=['question_id','qid','source_document_id','error_label','source_kind','document_name','source_position']
        from src.db.lesson_materials import LABELS
        result=[dict(zip(cols,r)) for r in cur.fetchall()]
        for row in result:row['source_label']=LABELS.get(row['source_kind'],'其他')+' · '+row['document_name']
        return result


def history_wrong_questions(conn, student_id: int,
                            date_from: str | None = None,
                            date_to: str | None = None) -> list[dict]:
    """历史错题（跨课堂聚合，含讲次/日期/课堂信息）——**历史记录查询**，与打印门禁区分
    （02C 收口修正 4）：即使题目已归档/文档已归档也返回（历史事实不删除），附题目当前
    状态字段（review_status / question_status / document_status）供展示层标注。"""
    with conn.cursor() as cur:
        cur.execute(
            """SELECT ar.question_id, q.qid, q.original_no, ar.result AS error_label,
                      cs.id AS session_id, cs.session_date, cs.lesson_id, l.lesson_no,
                      d.source_kind, d.original_name,
                      q.review_status, q.status AS question_status,
                      d.status AS document_status
               FROM answer_record ar
               JOIN question q ON q.id = ar.question_id
               JOIN classroom_session cs ON cs.id = ar.session_id
               JOIN source_document d ON d.id = q.source_document_id
               JOIN lesson l ON l.id = cs.lesson_id
               WHERE ar.student_id = %s
                 AND ar.result IN ('wrong', 'incomplete')
                 AND (%s::date IS NULL OR cs.session_date >= %s::date)
                 AND (%s::date IS NULL OR cs.session_date <= %s::date)
               ORDER BY cs.session_date, d.lesson_id, q.page_idx""",
            (student_id, date_from, date_from, date_to, date_to))
        cols = ["question_id", "qid", "original_no", "error_label", "session_id",
                "session_date", "lesson_id", "lesson_no", "source_kind", "document_name",
                "review_status", "question_status", "document_status"]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


# ---------------- DB → Question 对象重建 → 组卷 → 打印登记 ----------------

def load_question_objects(conn, question_rows: list[dict], *, snapshot=None, roots=None) -> list[Question]:
    """数据库行 → models.Question（组卷模块的统一输入结构，重建后与
    import_pdf 产物字段一致：qid/source_type/source_file/source_pdf/crop/…）。"""
    if not question_rows:
        return []
    from src.db import assets
    if snapshot is None:
        snapshot=assets.metadata_many(conn,[item['question_id'] for item in question_rows])
        conn.commit()  # render/verify only after the short SQL input snapshot ends
    return _materialize_question_snapshot(snapshot,question_rows,roots=roots)


def _materialize_question_snapshot(snapshot,question_rows,*,roots=None):
    from src.db import assets
    from src.content_files import visible_box
    out=[]
    for item in question_rows:
        meta=snapshot[item['question_id']]
        if meta['status']!='approved' or meta['anomaly'] and not meta.get('manual_override'):
            raise AnswerValidationError('题目当前未通过完整性/审核门禁')
        data=assets.read_content(meta,roots=roots)
        rect=visible_box(data)
        out.append(Question(meta['qid'],meta['source_type'],meta['source_file'],meta['original_no'],meta['source'],
                          CropRegion(meta['crop'][0][1],meta['crop'][0][2],meta['crop'][0][3]),
                          rect[3]-rect[1],review_status='approved',override_template=meta['override_template'],
                          asset_sha256=meta['sha256'],asset_bytes=len(data),render_pdf=data,render_page=0,render_rect=rect))
    return out


# ---------------- 打印任务查询 ----------------

def list_print_tasks(conn, student_id: int | None = None,
                     session_id: int | None = None,
                     active_only: bool = False, *, owner_teacher_id=None) -> list[dict]:
    """查询打印任务列表（可按学生/课堂过滤；active_only 仅活跃三态）。"""
    sql = """SELECT t.id, t.student_id, s.name AS student_name, t.session_id,
                    t.pdf_path, t.page_count, t.status, t.created_at, t.printed_at,
                    (SELECT COUNT(*) FROM print_task_item i WHERE i.print_task_id = t.id) AS item_count
             FROM print_task t JOIN student s ON s.id = t.student_id
             WHERE (%s::bigint IS NULL OR t.student_id = %s::bigint)
               AND (%s::bigint IS NULL OR t.session_id = %s::bigint)
               AND siyue_session_visible(t.session_id) AND siyue_klass_visible(s.klass_id)"""
    args = [student_id, student_id, session_id, session_id]
    if owner_teacher_id is not None:
        sql += " AND t.owner_teacher_id=%s AND EXISTS (SELECT 1 FROM klass k WHERE k.id=s.klass_id AND k.owner_teacher_id=%s) AND EXISTS (SELECT 1 FROM classroom_session cs JOIN klass sk ON sk.id=cs.klass_id WHERE cs.id=t.session_id AND sk.owner_teacher_id=%s)"
        args += [owner_teacher_id,owner_teacher_id,owner_teacher_id]
    if active_only:
        sql += " AND t.status IN ('pending','downloading','printing','submitted_to_queue')"
    sql += " ORDER BY t.id DESC"
    with conn.cursor() as cur:
        cur.execute(sql, args)
        cols = ["task_id", "student_id", "student_name", "session_id", "pdf_path",
                "page_count", "status", "created_at", "printed_at", "item_count"]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


def get_print_task_detail(conn, task_id: int) -> dict | None:
    """单个打印任务详情 + 题目快照列表。"""
    with conn.cursor() as cur:
        cur.execute("""SELECT t.id, t.student_id, s.name AS student_name, t.session_id,
                              t.pdf_path, t.pdf_sha256, t.pdf_bytes, t.page_count, t.status,
                              t.failure_note, t.created_at, t.printed_at
                       FROM print_task t JOIN student s ON s.id = t.student_id
                       WHERE t.id = %s""", (task_id,))
        row = cur.fetchone()
        if not row:
            return None
        cols = ["task_id", "student_id", "student_name", "session_id", "pdf_path",
                "pdf_sha256", "pdf_bytes", "page_count", "status", "failure_note", "created_at", "printed_at"]
        detail = dict(zip(cols, row))
        cur.execute("""SELECT question_id, qid_snapshot, error_label, seq
                       FROM print_task_item WHERE print_task_id = %s ORDER BY seq""",
                    (task_id,))
        detail["items"] = [dict(zip(["question_id", "qid", "error_label", "seq"], r))
                           for r in cur.fetchall()]
        return detail


def generate_student_pdf_from_db(conn, session_id: int, student_id: int,
                                 student_name: str, output_path: str | None = None,
                                 *, output_dir: str | Path | None = None, content_roots=None) -> dict:
    """当堂错题 → 个性化 PDF → 打印任务登记（防重 + 快照 + 回填 + 异常安全）。

    流程：当堂错题查询（四重打印门禁）→ 单讲次校验（防御性再验）→
    先登记 print_task(pending, pdf_path 空) → compose_student_pdf 生成 →
    回填 pdf_path/sha/pages + print_task_item 快照。

    每次任务使用独占 task_id+随机目录；output_path 仅兼容旧调用的父目录提示，
    不再写入该旧文件名。临时PDF完整生成后发布，禁止复用/覆盖历史任务路径。

    异常安全（02C 收口修正 3）：Question 重建/组卷/文件校验抛出异常时，
    将任务标记为 failed（failure_note 记录原因）后重新抛出——不留永久 pending
    阻止再次打印（failed 不占活跃唯一索引，可安全重新发起）。
    """
    if output_dir is not None and output_path is not None:
        raise ValueError("output_dir 与兼容参数 output_path 不能同时指定")
    root = (Path(output_dir) if output_dir is not None else
            Path(output_path).parent if output_path else
            Path(__file__).resolve().parents[2] / "data" / "api_prints")
    from src.pdf_runtime import ensure_output_space
    ensure_output_space(root)
    lock_grading_session(conn,session_id)
    wrong = session_wrong_questions(conn, session_id, student_id)
    if not wrong:
        conn.commit()
        return {"ok": False, "reason": "no_wrong_questions", "questions": 0}
    # 防御性单讲次校验（查询沿 session 结构已保证，此处显式再验）
    assert_questions_in_session_lesson(conn, session_id, [w["question_id"] for w in wrong])

    from src.db import assets
    content_snapshot=assets.metadata_many(conn,[item["question_id"] for item in wrong])
    import json
    input_record={'content_input_v1':[{key:meta[key] for key in ('question_id','version','sha256','size','crop','token')}
                                       for meta in (content_snapshot[item['question_id']] for item in wrong)]}
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO print_task(student_id, session_id, status,print_scope)
                       VALUES (%s, %s, 'pending',%s::jsonb) RETURNING id""",
                    (student_id, session_id,json.dumps(input_record)))
        task_id = cur.fetchone()[0]
    conn.commit()

    try:
        task_dir = root / f"task_{task_id}_{uuid.uuid4().hex}"
        task_dir.mkdir(parents=True, exist_ok=False, mode=0o750)
        temporary_pdf = task_dir / ".generating.pdf"
        pdf = task_dir / "print.pdf"
        questions = load_question_objects(conn,wrong,snapshot=content_snapshot,roots=content_roots)
        comp = compose_student_pdf(questions, student_name, 0.85, None, str(temporary_pdf))
        if not comp.get("pdf_path") or comp.get("errors"):
            with conn.cursor() as cur:
                cur.execute("UPDATE print_task SET status='failed', failure_note=%s WHERE id=%s",
                            (str(comp.get("errors", "compose failed"))[:200], task_id))
            conn.commit()
            return {"ok": False, "reason": "compose_failed", "errors": comp.get("errors"),
                    "task_id": task_id}
        with temporary_pdf.open("rb") as generated:
            os.fsync(generated.fileno())
        # 渲染器的成功返回不等于产物完整；验证后才发布并登记可执行任务。
        try:
            from src.pdf_runtime import enabled,run
            if enabled():page_count=run('validate',{}, {'input.bin':temporary_pdf.read_bytes()})['pages']
            else:
                with pymupdf.open(temporary_pdf) as verified:
                    page_count=verified.page_count
                    if not verified.is_pdf or verified.needs_pass or verified.is_repaired or page_count<=0:raise ValueError('PDF不完整')
                    for page in range(page_count):verified.load_page(page)
            if type(comp.get('pages')) is not int or comp['pages']!=page_count:raise ValueError('PDF页数不一致')
        except Exception as invalid_pdf:
            raise RuntimeError("打印PDF完整性或页数校验失败，未发布") from invalid_pdf
        os.replace(temporary_pdf, pdf)  # 独占新目录内原子发布，不接触任何旧任务目录。
        pdf_sha = hashlib.sha256(pdf.read_bytes()).hexdigest()
        with conn.cursor() as cur:
            cur.execute("""UPDATE print_task SET pdf_path=%s, pdf_sha256=%s, pdf_bytes=%s,
                           page_count=%s, status='submitted_to_queue' WHERE id=%s""",
                        (str(pdf), pdf_sha, pdf.stat().st_size, page_count, task_id))
            for i, w in enumerate(wrong):
                cur.execute("""INSERT INTO print_task_item
                               (print_task_id, question_id, qid_snapshot, error_label, seq)
                               VALUES (%s,%s,%s,%s,%s)""",
                            (task_id, w["question_id"], w["qid"], w["error_label"], i))
        conn.commit()
    except Exception as e:
        conn.rollback()  # 清除可能的中止事务（不影响已提交的 print_task 行）
        try:
            with conn.cursor() as cur:
                cur.execute("UPDATE print_task SET status='failed', failure_note=%s WHERE id=%s",
                            ('生成未完成，未发布可执行PDF；请核对任务编号，勿盲目重试', task_id))
            conn.commit()
        except Exception:
            conn.rollback()  # 标记失败本身失败时仅回滚，异常继续向上抛
        raise
    return {"ok": True, "task_id": task_id, "pdf_path": str(pdf),
            "pages": comp["pages"], "questions": len(wrong),
            "qids": [w["qid"] for w in wrong]}
