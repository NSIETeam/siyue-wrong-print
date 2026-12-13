"""路由：课堂作答记录（阶段 03A）——严格复用阶段 02 已验证的校验逻辑

统一校验（service.record_answer）：单讲次 + 当堂名单（present/temporary_in）+ absent 拒绝。
完成批改（service.finalize_grading）：单学生补 correct，不误标整班（全员记录齐才 completed）。
"""
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Request
from psycopg import Connection

from src.api.deps import authorize_resources, get_conn
from src.api.schemas import (AnswerIn, AnswerOut, AttendanceUpdate, FinalizeIn, FinalizeOut,
                             ParticipantAdd, RosterEntry, WrongQuestionOut, SessionStudentCreate)
from src.db import service
from src.api.pdf_guard import PdfRoute

router = APIRouter(prefix="/api/sessions/{session_id}", tags=["课堂作答"], dependencies=[Depends(authorize_resources)])
review_router = APIRouter(route_class=PdfRoute)
PositivePathId = Annotated[int, Path(gt=0, le=9223372036854775807)]


def _rows(conn, sql, args, cols):
    with conn.cursor() as cur:
        cur.execute(sql, args)
        return [dict(zip(cols, r)) for r in cur.fetchall()]


def _row(conn, sql, args, cols):
    rs = _rows(conn, sql, args, cols)
    return rs[0] if rs else None


def _require_session(conn, session_id: PositivePathId):
    row = _row(conn, "SELECT id FROM classroom_session WHERE id=%s", (session_id,), ["id"])
    if not row:
        raise HTTPException(404, f"课堂不存在: {session_id}")


@router.get("/roster", response_model=list[RosterEntry])
def get_roster(request: Request, session_id: PositivePathId, conn: Connection = Depends(get_conn)):
    """当次课堂学生名单（快照，含考勤状态）。"""
    _require_session(conn, session_id)
    return _rows(conn, """SELECT ss.student_id, s.name, s.student_no, ss.attendance, ss.note, s.active
                          FROM session_student ss JOIN student s ON s.id=ss.student_id
                          WHERE ss.session_id=%s AND EXISTS (SELECT 1 FROM klass k WHERE k.id=s.klass_id AND k.owner_teacher_id=%s AND siyue_klass_visible(k.id)) ORDER BY ss.student_id""", (session_id,request.state.teacher["id"]),
                 ["student_id", "name", "student_no", "attendance", "note", "active"])


def _roster_entry(conn, session_id, student_id):
    return _row(conn, """SELECT ss.student_id,s.name,s.student_no,ss.attendance,ss.note,s.active
                         FROM session_student ss JOIN student s ON s.id=ss.student_id
                         WHERE ss.session_id=%s AND ss.student_id=%s""", (session_id,student_id),
                ["student_id","name","student_no","attendance","note","active"])


def _refresh_roster_status(conn, session_id, lesson_id, previous):
    # 单纯维护名单不启动prepared、不自动宣布completed；只撤销失效的完成状态。
    if previous != "prepared":
        ids = service.locked_gradable_questions(conn,lesson_id,session_id)
        service.refresh_grading_status(conn,session_id,ids)


@router.patch("/roster/{student_id}", response_model=RosterEntry)
def update_attendance(session_id: PositivePathId, student_id: PositivePathId, body: AttendanceUpdate,
                      conn: Connection = Depends(get_conn)):
    """和作答/finalize共用父课堂锁；请假保留全部历史答案；只影响本讲参与资格。"""
    _require_session(conn,session_id)
    with service.grading_transaction(conn):
        _,lesson_id,previous = service.lock_grading_session(conn,session_id)
        existing = _row(conn,"""SELECT attendance,note FROM session_student
                                WHERE session_id=%s AND student_id=%s FOR UPDATE""",
                        (session_id,student_id),["attendance","note"])
        if not existing:
            raise HTTPException(404,"学生不在当堂名单")
        with conn.cursor() as cur:
            cur.execute("""UPDATE session_student SET attendance=%s,note=COALESCE(%s,note),
                           updated_at=now() WHERE session_id=%s AND student_id=%s""",
                        (body.attendance,body.note,session_id,student_id))
        _refresh_roster_status(conn,session_id,lesson_id,previous)
    return _roster_entry(conn,session_id,student_id)


@router.post("/roster", response_model=RosterEntry, status_code=201)
def add_participant(session_id: PositivePathId, body: ParticipantAdd,
                    conn: Connection = Depends(get_conn)):
    """显式加入有效旁听生；重复请求返回既有考勤/备注，不覆盖身份或答案。"""
    _require_session(conn,session_id)
    with service.grading_transaction(conn):
        _,lesson_id,previous = service.lock_grading_session(conn,session_id)
        student = _row(conn,"SELECT active FROM student WHERE id=%s FOR SHARE",(body.student_id,),["active"])
        if not student:
            raise HTTPException(404,"学生不存在")
        if not student["active"]:
            raise HTTPException(409,"学生已退班，不能加入新的课堂旁听名单")
        with conn.cursor() as cur:
            cur.execute("""INSERT INTO session_student(session_id,student_id,attendance,note)
                           VALUES (%s,%s,'temporary_in',%s)
                           ON CONFLICT (session_id,student_id) DO NOTHING""", (session_id,body.student_id,body.note))
        _refresh_roster_status(conn,session_id,lesson_id,previous)
    return _roster_entry(conn,session_id,body.student_id)


@router.post('/students',response_model=RosterEntry,status_code=201)
def create_temporary_student(session_id:PositivePathId,body:SessionStudentCreate,conn:Connection=Depends(get_conn)):
    """Create a stable pupil identity ONLY in this session; no name matching."""
    with service.grading_transaction(conn):
        kid,lid,previous=service.lock_grading_session(conn,session_id)
        old=conn.execute('SELECT s.id,s.name,s.student_no FROM session_student ss JOIN student s ON s.id=ss.student_id WHERE ss.session_id=%s AND ss.creation_key=%s',(session_id,body.request_key)).fetchone()
        if old:
            if old[1]!=body.name or (old[2] or '')!=body.student_no:raise HTTPException(409,'相同临时学生请求键内容不同，未覆盖')
            student_id=old[0]
        else:
            student_id=conn.execute('INSERT INTO student(klass_id,name,student_no,session_only) VALUES(%s,%s,%s,true) RETURNING id',(kid,body.name,body.student_no)).fetchone()[0]
            conn.execute("INSERT INTO session_student(session_id,student_id,attendance,creation_key) VALUES(%s,%s,'temporary_in',%s)",(session_id,student_id,body.request_key))
        _refresh_roster_status(conn,session_id,lid,previous)
    return _roster_entry(conn,session_id,student_id)


@router.post("/roster/backfill", status_code=200)
def backfill_roster(session_id: PositivePathId, conn: Connection = Depends(get_conn)):
    """仅显式补齐本班缺失的有效学生；不改已存在考勤、旁听身份、答案。"""
    _require_session(conn,session_id)
    with service.grading_transaction(conn):
        klass_id,lesson_id,previous = service.lock_grading_session(conn,session_id)
        with conn.cursor() as cur:
            cur.execute("""INSERT INTO session_student(session_id,student_id,attendance)
                           SELECT %s,s.id,'present' FROM student s
                           WHERE s.klass_id=%s AND s.active AND NOT s.session_only
                           ON CONFLICT (session_id,student_id) DO NOTHING""", (session_id,klass_id))
            added = cur.rowcount
        _refresh_roster_status(conn,session_id,lesson_id,previous)
    return {"session_id":session_id,"added":added}


@router.get("/materials")
def session_materials(session_id:PositivePathId,conn:Connection=Depends(get_conn)):
    _require_session(conn,session_id)
    from src.db.lesson_materials import materials
    return materials(conn,session_id)


@review_router.get('/review')
def review_session(request:Request,session_id:PositivePathId,conn:Connection=Depends(get_conn)):
    """Authorized classroom context; ordered materials retain independent IDs."""
    from src.api.ownership import document
    from src.api.routers.questions import get_question
    from src.db.lesson_materials import materials
    context=_row(conn,'''SELECT s.id,k.id,k.name,l.id,l.lesson_no,COALESCE(s.title_override,l.title)
      FROM classroom_session s JOIN klass k ON k.id=s.klass_id JOIN lesson l ON l.id=s.lesson_id WHERE s.id=%s''',
      (session_id,),['session_id','klass_id','klass_name','lesson_id','lesson_no','title'])
    if not context:raise HTTPException(404,'课堂不存在')
    context['return_path']=f"/admin/classes/{context['klass_id']}/lessons/{context['lesson_id']}?session_id={session_id}"
    docs=materials(conn,session_id);questions=[]
    for item in docs:
        document(conn,request.state.teacher['id'],item['document_id'])
        ids=conn.execute('SELECT id FROM question WHERE source_document_id=%s ORDER BY page_idx,occurrence,id',(item['document_id'],)).fetchall()
        for (qid,) in ids:
            q=get_question(qid,conn)
            q.update(display_no=len(questions)+1,document_id=item['document_id'],document_name=item['document_name'],source_kind=item['source_kind'])
            questions.append(q)
    counts={'total':len(questions),'automatic':sum(q['review_category']=='automatic' for q in questions),
            'manual':sum(q['review_category']=='manual' and q['review_status']!='approved' for q in questions),
            'repair':sum(q['review_category']=='repair' for q in questions),'approved':sum(q['content_approved'] for q in questions)}
    return {'context':context,'documents':docs,'questions':questions,'counts':counts,'ready':bool(docs) and all(d['ready'] for d in docs)}


@review_router.post('/review/recheck')
def recheck_session(request:Request,session_id:PositivePathId,conn:Connection=Depends(get_conn)):
    from src.api.ownership import document
    from src.api.deps import ALLOWED_ROOTS
    from src.db.lesson_materials import materials
    from src.db.review import recheck_document
    docs=materials(conn,session_id)
    # Validate every management grant before processing the first PDF. A class
    # association grants read access, not ownership of a shared document.
    for item in docs:document(conn,request.state.teacher['id'],item['document_id'],manage=True)
    conn.commit()
    for item in docs:recheck_document(conn,item['document_id'],teacher=request.state.teacher['id'],roots=ALLOWED_ROOTS)
    return review_session(request,session_id,conn)


@router.get("/questions", response_model=list[dict])
def available_questions(session_id:PositivePathId,conn:Connection=Depends(get_conn)):
    _require_session(conn,session_id)
    items=_rows(conn,f"""SELECT q.id,q.qid,q.original_no,q.question_no,q.review_status,
      e.source_kind,d.id,e.display_name,'/api/questions/'||q.id||'/preview.png'
      FROM effective_session_document e JOIN source_document d ON d.id=e.document_id
      JOIN question q ON q.source_document_id=d.id WHERE e.session_id=%s AND {service.GRADABLE_QUESTION_SQL}
      ORDER BY e.position,q.question_no NULLS LAST,q.page_idx,q.occurrence,q.id""",(session_id,),
      ['id','qid','original_no','question_no','review_status','source_kind','document_id','document_name','image_url'])
    from src.db.assets import metadata_many
    identities=metadata_many(conn,[q['id'] for q in items])
    for item in items:item['image_url']+='?content='+identities[item['id']]['token']
    return items


@router.get("/question-stats",response_model=list[dict])
def question_stats(session_id:PositivePathId,conn:Connection=Depends(get_conn)):
    from src.db.lesson_materials import materials
    groups={}
    for item in materials(conn,session_id):
        group=groups.setdefault(item['source_kind'],{'source_kind':item['source_kind'],'total':0,'gradable':0,'pending_review':0,'anomaly':0})
        for field in ('total','gradable','pending_review','anomaly'):group[field]+=item[field]
    return list(groups.values())


@router.post("/answers", status_code=201)
def record_answer(request: Request, session_id: PositivePathId, body: AnswerIn, conn: Connection = Depends(get_conn)):
    """为学生记录作答：wrong / incomplete / correct（统一校验，冲突返回 409）。"""
    _require_session(conn, session_id)
    service.record_answer(conn, session_id, body.student_id, body.question_id, body.result,recorded_by=request.state.teacher["id"])
    return {"ok": True, "session_id": session_id, "student_id": body.student_id,
            "question_id": body.question_id, "result": body.result}


@router.get("/students/{student_id}/answers", response_model=list[AnswerOut])
def get_answers(session_id: PositivePathId, student_id: PositivePathId, conn: Connection = Depends(get_conn)):
    """读取学生当前作答状态（全部记录）。"""
    _require_session(conn, session_id)
    return _rows(conn, """SELECT ar.question_id, q.qid, q.original_no, ar.result
                          FROM answer_record ar JOIN question q ON q.id=ar.question_id
                          WHERE ar.session_id=%s AND ar.student_id=%s
                          ORDER BY q.page_idx, q.occurrence""", (session_id, student_id),
                 ["question_id", "qid", "original_no", "result"])


@router.post("/students/{student_id}/finalize", response_model=FinalizeOut)
def finalize(request: Request, session_id: PositivePathId, student_id: PositivePathId, body: FinalizeIn | None = None,
             conn: Connection = Depends(get_conn)):
    """完成单个学生的批改：未标记的可用题补 correct；整班状态由全员记录推导。"""
    _require_session(conn, session_id)
    n = service.finalize_grading(conn,session_id,student_id,
        confirmed_question_ids=body.confirmed_question_ids if body else None,
        confirmed_unmarked_ids=body.confirmed_unmarked_ids if body else None,recorded_by=request.state.teacher["id"])
    status = _row(conn, "SELECT status FROM classroom_session WHERE id=%s",
                  (session_id,), ["status"])["status"]
    return {"supplemented": n, "session_status": status}


@router.get("/students/{student_id}/wrong-questions", response_model=list[WrongQuestionOut])
def wrong_questions(session_id: PositivePathId, student_id: PositivePathId, conn: Connection = Depends(get_conn)):
    """学生当堂错题（四重打印门禁之后的集合）。"""
    _require_session(conn, session_id)
    rows = service.session_wrong_questions(conn, session_id, student_id)
    extra = {r["question_id"]: r for r in _rows(
        conn, """SELECT q.id AS question_id, q.original_no, d.source_kind, d.original_name
                 FROM question q JOIN source_document d ON d.id=q.source_document_id
                 WHERE q.id=ANY(%s)""",
        ([w["question_id"] for w in rows] or [0],),
        ["question_id", "original_no", "source_kind", "original_name"])}
    out = []
    for w in rows:
        e = extra.get(w["question_id"], {})
        out.append({"question_id": w["question_id"], "qid": w["qid"],
                    "error_label": w["error_label"], "original_no": e.get("original_no"),
                    "source_kind": w.get("source_kind",e.get("source_kind")),
                    "document_name": w.get("document_name",e.get("original_name"))})
    return out


# Only the two PDF-review endpoints acquire the existing per-request deadline
# and disconnect cancellation; unrelated grading routes retain their behavior.
router.include_router(review_router)
