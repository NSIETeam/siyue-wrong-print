"""路由：课程 / 讲次 / 班级 / 学生 / 课堂（阶段 03A）

业务规则（复用阶段 02 校验）：
- 一节实际课堂只对应一个讲次（classroom_session.lesson_id 单值外键）
- 创建课堂时校验班级与讲次同课程体系（service.create_session → assert_session_consistency）
"""
from fastapi import APIRouter, Depends, HTTPException, Request
from psycopg import Connection

from src.api.deps import authorize_resources, validate_identifiers, get_conn
from src.api.schemas import (CourseCreate, CourseOut, CourseUpdate, KlassCreate,
                             KlassOut, KlassUpdate, LessonCreate, LessonOut,
                             LessonUpdate, SessionCreate, SessionOut,
                             StudentCreate, StudentOut, StudentUpdate, KlassLessonCreate)
from src.db import service

router = APIRouter(prefix="/api", dependencies=[Depends(validate_identifiers), Depends(authorize_resources)], tags=["目录"])


def _rows(conn, sql, args, cols):
    with conn.cursor() as cur:
        cur.execute(sql, args)
        return [dict(zip(cols, r)) for r in cur.fetchall()]


def _row(conn, sql, args, cols):
    rs = _rows(conn, sql, args, cols)
    return rs[0] if rs else None


@router.get("/courses", response_model=list[CourseOut])
def list_courses(request: Request, conn: Connection = Depends(get_conn)):
    return _rows(conn, "SELECT c.id, c.code, c.grade, c.term, c.track FROM course c JOIN teacher_course tc ON tc.course_id=c.id WHERE tc.teacher_id=%s AND siyue_course_visible(c.id) ORDER BY c.id", (request.state.teacher["id"],),
                 ["id", "code", "grade", "term", "track"])


@router.get("/courses/{course_id}/lessons", response_model=list[LessonOut])
def list_lessons(course_id: int, conn: Connection = Depends(get_conn)):
    if not _row(conn, "SELECT id FROM course WHERE id=%s", (course_id,), ["id"]):
        raise HTTPException(404, f"课程不存在: {course_id}")
    return _rows(conn, "SELECT id, course_id, lesson_no, title FROM lesson "
                       "WHERE course_id=%s AND siyue_lesson_visible(id) ORDER BY lesson_no", (course_id,),
                 ["id", "course_id", "lesson_no", "title"])


@router.get("/klasses", response_model=list[KlassOut])
def list_klasses(request: Request, course_id: int | None = None, conn: Connection = Depends(get_conn)):
    sql = "SELECT id, course_id, name, active, default_campus_id FROM klass WHERE owner_teacher_id=%s AND siyue_klass_visible(id)"
    args = (request.state.teacher["id"],)
    if course_id is not None:
        sql += " AND course_id=%s"
        args += (course_id,)
    return _rows(conn, sql + " ORDER BY id", args, ["id", "course_id", "name", "active", "default_campus_id"])


@router.get("/klasses/{klass_id}/students", response_model=list[StudentOut])
def list_students(klass_id: int, include_inactive: bool = False,
                  conn: Connection = Depends(get_conn)):
    if not _row(conn, "SELECT id FROM klass WHERE id=%s", (klass_id,), ["id"]):
        raise HTTPException(404, f"班级不存在: {klass_id}")
    sql = "SELECT id, klass_id, name, student_no, active FROM student WHERE klass_id=%s AND NOT session_only"
    if not include_inactive:
        sql += " AND active"
    return _rows(conn, sql + " ORDER BY id", (klass_id,),
                 ["id", "klass_id", "name", "student_no", "active"])


@router.get("/klasses/{klass_id}/sessions", response_model=list[SessionOut])
def list_sessions(klass_id: int, lesson_id: int | None = None,
                  conn: Connection = Depends(get_conn)):
    """指定班级的课堂列表（可选按讲次过滤——一节课堂只对应一个讲次）。"""
    sql = "SELECT s.id,s.klass_id,s.lesson_id,s.session_date,s.status,s.campus_id,l.lesson_no,COALESCE(s.title_override,l.title) FROM classroom_session s JOIN lesson l ON l.id=s.lesson_id WHERE s.klass_id=%s AND siyue_session_visible(s.id)"
    args: tuple = (klass_id,)
    if lesson_id is not None:
        sql += " AND s.lesson_id=%s"
        args = (klass_id, lesson_id)
    rows = _rows(conn, sql + " ORDER BY l.lesson_no DESC,s.id DESC", args,
                 ["id", "klass_id", "lesson_id", "session_date", "status", "campus_id", "lesson_no", "title"])
    statuses=service.current_session_statuses(conn,rows)
    for row in rows:row["status"]=statuses[row["id"]]
    return rows


@router.post('/klasses/{klass_id}/lessons',response_model=SessionOut,status_code=201)
def create_class_lesson(klass_id:int,body:KlassLessonCreate,request:Request,conn:Connection=Depends(get_conn)):
    from src.db.class_flow import create_lesson
    return create_lesson(conn,request.state.teacher['id'],klass_id,body.lesson_no,body.title,request_key=body.request_key)


@router.delete('/klasses/{klass_id}')
def delete_class(klass_id:int,request:Request,conn:Connection=Depends(get_conn)):
    from src.db.class_flow import delete
    return delete(conn,request.state.teacher['id'],'klass',klass_id)


@router.delete('/sessions/{session_id}')
def delete_class_lesson(session_id:int,request:Request,conn:Connection=Depends(get_conn)):
    from src.db.class_flow import delete
    return delete(conn,request.state.teacher['id'],'session',session_id)


@router.post("/klasses/{klass_id}/sessions", response_model=SessionOut, status_code=201)
def create_session(klass_id: int, body: SessionCreate,
                   conn: Connection = Depends(get_conn)):
    """创建课堂（服务端校验：班级与讲次必须同课程体系；自动复制固定名单）。"""
    campus = {'campus_id':body.campus_id} if 'campus_id' in body.model_fields_set else {}
    session_id = service.create_session(conn, klass_id, body.lesson_id,
                                        body.session_date.isoformat(), **campus)
    row = _row(conn, "SELECT id, klass_id, lesson_id, session_date, status, campus_id "
                     "FROM classroom_session WHERE id=%s", (session_id,),
               ["id", "klass_id", "lesson_id", "session_date", "status", "campus_id"])
    return row


# ===================== 目录维护（04-R1.5 P1：原地更新，不删除重建） =====================

@router.patch("/courses/{course_id}", response_model=CourseOut)
def update_course(course_id: int, body: CourseUpdate, conn: Connection = Depends(get_conn)):
    """课程业务属性原地更新。code 为幂等/身份锚点，不接受修改。"""
    if not _row(conn, "SELECT id FROM course WHERE id=%s", (course_id,), ["id"]):
        raise HTTPException(404, f"课程不存在: {course_id}")
    sets, args = [], []
    for f in ("grade", "term", "track"):
        v = getattr(body, f)
        if v is not None:
            sets.append(f"{f}=%s"); args.append(v)
    if sets:
        args.append(course_id)
        with conn.cursor() as cur:
            cur.execute(f"UPDATE course SET {', '.join(sets)} WHERE id=%s", tuple(args))
        conn.commit()
    return _row(conn, "SELECT id, code, grade, term, track FROM course WHERE id=%s",
                (course_id,), ["id", "code", "grade", "term", "track"])


@router.patch("/courses/{course_id}/lessons/{lesson_id}", response_model=LessonOut)
def update_lesson(course_id: int, lesson_id: int, body: LessonUpdate,
                  conn: Connection = Depends(get_conn)):
    """讲次标题原地更新（讲次号是排序/业务锚点，不允许修改）。"""
    row = _row(conn, "SELECT id FROM lesson WHERE id=%s AND course_id=%s",
               (lesson_id, course_id), ["id"])
    if not row:
        raise HTTPException(404, f"讲次不存在或不属于该课程: {lesson_id}")
    if body.title is not None:
        with conn.cursor() as cur:
            cur.execute("UPDATE lesson SET title=%s WHERE id=%s", (body.title, lesson_id))
        conn.commit()
    return _row(conn, "SELECT id, course_id, lesson_no, title FROM lesson WHERE id=%s",
                (lesson_id,), ["id", "course_id", "lesson_no", "title"])


@router.patch("/klasses/{klass_id}", response_model=KlassOut)
def update_klass(klass_id: int, body: KlassUpdate, conn: Connection = Depends(get_conn)):
    """班级名称原地更新（同课程内名称唯一，冲突 409）。"""
    with service.grading_transaction(conn):
        from src.db.content_control import lock_lesson
        lock_lesson(conn,0)
        row = _row(conn, "SELECT id,course_id,default_campus_id FROM klass WHERE id=%s AND siyue_klass_visible(id) FOR UPDATE",
                   (klass_id,), ["id","course_id","default_campus_id"])
        if not row:
            raise HTTPException(404, f"班级不存在: {klass_id}")
        if "default_campus_id" in body.model_fields_set and body.default_campus_id != row["default_campus_id"]:
            raise HTTPException(409,"班级校区创建后固定；历史缺失或冲突需教务核对，不能通过普通编辑改变")
        if "name" in body.model_fields_set:
            import unicodedata
            if body.name is None:
                raise HTTPException(422,"班级名称不能为空")
            name=body.name.strip()
            if not name or len(name)>128 or any(unicodedata.category(ch) in ('Cc','Cf','Cs') for ch in name):
                raise HTTPException(422,"班级名称须为1—128个可见字符，不能包含控制字符")
        else:
            name=None
        if body.name is not None:
            dup = _row(conn, "SELECT id FROM klass WHERE course_id=%s AND name=%s AND id<>%s",
                       (row["course_id"],name,klass_id), ["id"])
            if dup:
                raise HTTPException(409, "同课程下已存在同名班级，请使用其他名称")
            conn.execute("UPDATE klass SET name=%s WHERE id=%s",(name,klass_id))

    return _row(conn, "SELECT id, course_id, name, active, default_campus_id FROM klass WHERE id=%s",
                (klass_id,), ["id", "course_id", "name", "active", "default_campus_id"])


# ===================== 管理写入（03B-2 模块②，复用阶段 02 幂等服务） =====================

@router.post("/courses", response_model=CourseOut, status_code=201)
def create_course(body: CourseCreate, request: Request, conn: Connection = Depends(get_conn)):
    """新增课程体系（按 code 幂等：已存在时返回现有记录，不重复创建）。"""
    from src.api.ownership import course
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 1397312838))",('course:'+body.code,))
    row = conn.execute("SELECT id FROM course WHERE code=%s",(body.code,)).fetchone()
    if row:
        cid=row[0]
        course(conn,request.state.teacher['id'],cid,manage=True)
    else:
        cid=conn.execute("INSERT INTO course(code,grade,term,track) VALUES (%s,%s,%s,%s) RETURNING id",(body.code,body.grade,body.term,body.track)).fetchone()[0]
        conn.execute("INSERT INTO teacher_course(teacher_id,course_id,can_manage) VALUES (%s,%s,true)",(request.state.teacher['id'],cid))
    conn.commit()
    return _row(conn,"SELECT id,code,grade,term,track FROM course WHERE id=%s",(cid,),['id','code','grade','term','track'])


@router.post("/courses/{course_id}/lessons", response_model=LessonOut, status_code=201)
def create_lesson(course_id: int, body: LessonCreate,
                  conn: Connection = Depends(get_conn)):
    """新增讲次。同课程同讲次号已存在 → 409（不允许覆盖）。"""
    if not _row(conn, "SELECT id FROM course WHERE id=%s", (course_id,), ["id"]):
        raise HTTPException(404, f"课程不存在: {course_id}")
    existed = _row(conn, "SELECT id FROM lesson WHERE course_id=%s AND lesson_no=%s",
                   (course_id, body.lesson_no), ["id"])
    if existed:
        raise HTTPException(409, f"第 {body.lesson_no} 讲已存在（课程 {course_id}），不允许覆盖")
    lid = service.get_or_create_lesson(conn, course_id, body.lesson_no, body.title or "")
    return _row(conn, "SELECT id, course_id, lesson_no, title FROM lesson WHERE id=%s",
                (lid,), ["id", "course_id", "lesson_no", "title"])


@router.post("/klasses", response_model=KlassOut, status_code=201)
def create_klass(body: KlassCreate, request: Request, conn: Connection = Depends(get_conn)):
    """名称与固定校区即可创建；内部关系和教师身份由服务器确定。"""
    from src.db.class_flow import create_class
    kid=create_class(conn,request.state.teacher['id'],body.name,body.default_campus_id,request_key=body.request_key,course_id=body.course_id)
    return _row(conn,"SELECT id,course_id,name,active,default_campus_id FROM klass WHERE id=%s",(kid,),['id','course_id','name','active','default_campus_id'])


@router.post("/klasses/{klass_id}/students", response_model=StudentOut, status_code=201)
def add_student(klass_id: int, body: StudentCreate,
                conn: Connection = Depends(get_conn)):
    """班级添加学生（提供学号时按 班级+姓名+学号 幂等）。"""
    if not _row(conn, "SELECT id FROM klass WHERE id=%s", (klass_id,), ["id"]):
        raise HTTPException(404, f"班级不存在: {klass_id}")
    if body.request_key:
        with service.grading_transaction(conn):
            from src.db.content_control import lock_lesson
            lock_lesson(conn,0)
            if not conn.execute('SELECT id FROM klass WHERE id=%s AND siyue_klass_visible(id) FOR UPDATE',(klass_id,)).fetchone():
                raise HTTPException(404,'班级不存在或已删除/归档')
            existing=conn.execute('SELECT id,name,student_no,session_only FROM student WHERE klass_id=%s AND creation_key=%s',(klass_id,body.request_key)).fetchone()
            if existing:
                if existing[1]!=body.name or (existing[2] or '')!=(body.student_no or '') or existing[3]:raise HTTPException(409,'相同学生请求键内容不同，未覆盖')
                sid=existing[0]
            else:
                sid=conn.execute('INSERT INTO student(klass_id,name,student_no,creation_key) VALUES(%s,%s,%s,%s) RETURNING id',(klass_id,body.name,body.student_no or '',body.request_key)).fetchone()[0]
    else:
        sid = service.get_or_create_student(conn, klass_id, body.name, body.student_no or "")
    return _row(conn, "SELECT id, klass_id, name, student_no, active FROM student WHERE id=%s",
                (sid,), ["id", "klass_id", "name", "student_no", "active"])


@router.patch("/students/{student_id}", response_model=StudentOut)
def update_student(student_id: int, body: StudentUpdate,
                   conn: Connection = Depends(get_conn)):
    """修改学生信息（原地 UPDATE，不做删除重建；active=false 为移出班级=软停用，
    保留全部历史作答与打印记录）。"""
    if not _row(conn, "SELECT id FROM student WHERE id=%s", (student_id,), ["id"]):
        raise HTTPException(404, f"学生不存在: {student_id}")
    sets, args = [], []
    if body.name is not None:
        sets.append("name=%s"); args.append(body.name)
    if body.student_no is not None:
        sets.append("student_no=%s"); args.append(body.student_no)
    if body.active is not None:
        sets.append("active=%s"); args.append(body.active)
    if sets:
        args.append(student_id)
        with conn.cursor() as cur:
            cur.execute(f"UPDATE student SET {', '.join(sets)}, updated_at=now() "
                        f"WHERE id=%s", tuple(args))
        conn.commit()
    return _row(conn, "SELECT id, klass_id, name, student_no, active FROM student WHERE id=%s",
                (student_id,), ["id", "klass_id", "name", "student_no", "active"])
