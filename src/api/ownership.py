"""Request-scoped authorization. No environment credentials or loopback bypass.

Teaching-material sharing requires an explicit teacher_course grant. A grant
never grants access to another teacher's class, pupils, answers or print files.
"""
import hashlib
import hmac
import re
import uuid
from fastapi import Depends, HTTPException, Request
from starlette.concurrency import run_in_threadpool


def denied():
    raise HTTPException(404, '对象不存在或无访问权限')


def authenticate_database_identity(request, conn):
    if request.url.path == '/api/auth/login':
        return
    claims = getattr(request.state, 'teacher_claims', None)
    if claims:
        row = conn.execute('SELECT id,username,active,auth_version,is_admin FROM teacher WHERE id=%s', (claims['teacher_id'],)).fetchone()
        if not row or not row[2] or row[3] != claims['auth_version']:
            raise HTTPException(401, '教师身份已失效')
        request.state.teacher = {'id': row[0], 'username': row[1], 'is_admin': row[4]}
        return
    token = getattr(request.state, 'device_token', '')
    try:
        agent, secret = token.split('.', 1)
        agent = str(uuid.UUID(agent))
    except (ValueError, AttributeError):
        raise HTTPException(401, '需要有效身份') from None
    row = conn.execute('''SELECT a.id,a.campus_id,a.credential_hash,a.credential_version,a.active,
                                c.active,c.queue_id,a.protocol_version,a.printer_name,c.name
                         FROM print_agent a JOIN campus c ON c.id=a.campus_id WHERE a.id=%s''', (agent,)).fetchone()
    if (not 32 <= len(secret) <= 256 or not row or not row[4] or not row[5] or row[7] != 2
            or not hmac.compare_digest(hashlib.sha256(secret.encode()).hexdigest(), row[2])):
        raise HTTPException(401, '设备身份已失效')
    request.state.device = {'id': str(row[0]), 'campus_id': row[1], 'credential_version': row[3],
                            'queue_id': str(row[6]), 'protocol_version': 2, 'printer_name': row[8],'campus_name':row[9]}


def course(conn, tid, cid, *, manage=False):
    if not conn.execute('SELECT 1 FROM teacher_course WHERE teacher_id=%s AND course_id=%s AND siyue_course_visible(course_id)' +
                        (' AND can_manage' if manage else ''), (tid, cid)).fetchone():
        denied()


def lesson(conn, tid, lid, *, manage=False):
    row = conn.execute('SELECT course_id FROM lesson WHERE id=%s AND siyue_lesson_visible(id)', (lid,)).fetchone()
    if not row: denied()
    course(conn, tid, row[0], manage=manage)


def document(conn, tid, did, *, manage=False):
    row=conn.execute("SELECT lesson_id,owner_teacher_id FROM source_document WHERE id=%s AND owner_teacher_id IS NOT NULL AND siyue_document_visible_for(id,%s)",(did,tid)).fetchone()
    if not row:denied()
    if row[1]==tid:return
    allowed=conn.execute("SELECT 1 FROM lesson l JOIN teacher_course tc ON tc.course_id=l.course_id WHERE l.id=%s AND tc.teacher_id=%s"+(' AND tc.can_manage' if manage else ''),(row[0],tid)).fetchone()
    if not allowed and not manage:
        allowed=conn.execute("SELECT 1 FROM effective_session_document e JOIN classroom_session cs ON cs.id=e.session_id JOIN klass k ON k.id=cs.klass_id WHERE e.document_id=%s AND k.owner_teacher_id=%s AND siyue_session_visible(cs.id)",(did,tid)).fetchone()
    if not allowed:denied()


def check_ids(request, conn, body):
    tid = request.state.teacher['id']
    method, path = request.method, request.url.path
    for reserved in ('teacher_id','owner_teacher_id','created_by','recorded_by','role','credential_hash'):
        if reserved in body or reserved in request.query_params:
            raise HTTPException(422, '身份和归属由服务器决定')
    identifiers = dict(request.query_params)
    identifiers.update({k:v for k,v in body.items() if k.endswith('_id')})
    # Check path IDs separately too: body must not shadow the enclosing object.
    sources = [identifiers, request.path_params]
    manage_material = method != 'GET' and (
        '/courses' in path or '/documents' in path or '/questions/' in path)
    for source in sources:
        for key, value in source.items():
            if key not in {'course_id','lesson_id','klass_id','student_id','session_id','question_id','document_id','task_id','campus_id','default_campus_id'} or value is None:
                continue
            if isinstance(value, bool) or not re.fullmatch(r'[0-9]{1,19}',str(value)) or not 0 < int(value) <= 9223372036854775807:
                raise HTTPException(422, '对象ID必须是有效正整数')
            value = int(value)
            if key == 'course_id': course(conn, tid, value, manage=manage_material)
            elif key == 'lesson_id': lesson(conn, tid, value, manage=manage_material)
            elif key == 'document_id': document(conn, tid, value, manage=manage_material)
            elif key == 'question_id':
                row = conn.execute('SELECT source_document_id FROM question WHERE id=%s',(value,)).fetchone()
                if not row: denied()
                document(conn, tid, row[0], manage=manage_material)
            elif key == 'klass_id':
                visibility='' if method=='DELETE' and re.fullmatch(r'/api/klasses/[0-9]+',path) else ' AND siyue_klass_visible(id)'
                if not conn.execute('SELECT 1 FROM klass WHERE id=%s AND owner_teacher_id=%s'+visibility,(value,tid)).fetchone(): denied()
            elif key == 'student_id':
                if not conn.execute('SELECT 1 FROM student s JOIN klass k ON k.id=s.klass_id WHERE s.id=%s AND k.owner_teacher_id=%s AND siyue_klass_visible(k.id)',(value,tid)).fetchone(): denied()
            elif key == 'session_id':
                visibility='' if method=='DELETE' and re.fullmatch(r'/api/sessions/[0-9]+',path) else ' AND siyue_session_visible(cs.id)'
                if not conn.execute('SELECT 1 FROM classroom_session cs JOIN klass k ON k.id=cs.klass_id WHERE cs.id=%s AND k.owner_teacher_id=%s'+visibility,(value,tid)).fetchone(): denied()
            elif key == 'task_id':
                if not conn.execute('''SELECT 1 FROM print_task t JOIN student s ON s.id=t.student_id JOIN klass k ON k.id=s.klass_id
                                       JOIN classroom_session cs ON cs.id=t.session_id JOIN klass sk ON sk.id=cs.klass_id
                                       WHERE t.id=%s AND t.owner_teacher_id=%s AND k.owner_teacher_id=%s AND sk.owner_teacher_id=%s AND siyue_session_visible(cs.id) AND siyue_klass_visible(k.id)''',(value,tid,tid,tid)).fetchone(): denied()
            else:
                if not conn.execute('SELECT 1 FROM campus WHERE id=%s AND active',(value,)).fetchone():
                    raise HTTPException(409,'校区不可用')
    # Body collections (finalize) must receive the same object checks.
    collections=[body.get('confirmed_question_ids',[]),body.get('confirmed_unmarked_ids',[])]
    if any(not isinstance(v,list) or len(v)>800 for v in collections):raise HTTPException(422,'题目集合格式无效')
    values=collections[0]+collections[1]
    if any(type(v) is not int for v in values):raise HTTPException(422,'题目ID无效')
    ids = set(values)
    if ids:
        if any(type(i) is not int or not 0 < i <= 9223372036854775807 for i in ids): raise HTTPException(422,'题目ID无效')
        rows=conn.execute('SELECT id,source_document_id FROM question WHERE id=ANY(%s)',(list(ids),)).fetchall()
        if {r[0] for r in rows}!=ids:denied()
        for did in {r[1] for r in rows}:document(conn,tid,did)
    # Old curricula lacking provenance must not enter grading indirectly through a session.
    sid = request.path_params.get('session_id')
    if sid and re.search(r'/(questions|question-stats|answers|finalize|wrong-questions|printable|print)(?:/|$)',path):
        row = conn.execute('SELECT lesson_id FROM classroom_session WHERE id=%s',(sid,)).fetchone()
        lesson(conn,tid,row[0])
        if conn.execute('SELECT 1 FROM effective_session_document e JOIN source_document d ON d.id=e.document_id WHERE e.session_id=%s AND d.owner_teacher_id IS NULL LIMIT 1',(sid,)).fetchone():
            raise HTTPException(409,'课堂资料有未映射的历史归属，需教务核对；未修改记录')


def resource_dependency(get_conn):
    async def authorize(request: Request, conn=Depends(get_conn)):
        body = {}
        if request.method in ('POST','PATCH','PUT'):
            if request.url.path == '/api/documents/upload':
                form = await request.form()
                body = {'lesson_id': form.get('lesson_id')}
            elif request.headers.get('content-type','').split(';')[0] == 'application/json':
                if await request.body():
                    try: body = await request.json()
                    except ValueError: raise HTTPException(422,'JSON格式无效') from None
                    if not isinstance(body,dict): raise HTTPException(422,'请求必须为对象')
        await run_in_threadpool(check_ids, request, conn, body)
    return authorize
