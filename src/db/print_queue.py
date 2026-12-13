"""Protocol-2 immutable input/output and campus FIFO. Never reads legacy queues."""
import hashlib
import json
import os
from pathlib import Path
import threading
import uuid
from fastapi import HTTPException
from src.config import DATA_DIR
from src.db import service, assets
from src.db.connection import connect
from src.pdf_runtime import bounded_request, limits, run, ensure_output_space
from src.pdf_layout import (LEGACY_RENDER_VERSION, DEFAULT_RENDER_VERSION, SOURCE_LABEL_RENDER_VERSIONS,
                            MATERIAL_RENDER_VERSIONS, PERSONAL_RENDER_VERSIONS)

ROOT = DATA_DIR / 'print_v2'
ACTIVE = ('generating','queued','claimed','dispatching','spooling','uncertain')
PARAMETERS = {'paper':'A4','color':'monochrome','duplex':'long-edge','driver_copies':1}
RENDER_SCALE = .85

# Only fixed, non-sensitive diagnostics are returned or logged. Exceptions from
# source files and renderers may contain paths/names and must never be echoed.
FAILURE_INFO = {
    'generation_layout': ('layout', '题目超出安全排版范围，未发布半成品；请联系教务核查任务'),
    'generation_asset': ('source_validation', '题目素材完整性校验失败，未发布文件；请联系教务核查任务'),
    'generation_validation': ('output_validation', '生成文件校验失败，未进入打印队列；请联系教务核查任务'),
    'generation_resource': ('resource_limit', 'PDF处理超过安全资源限制，未进入打印队列；请联系教务核查任务'),
    'task_page_limit': ('page_budget', '含学生、副本和补白的总页数超过单任务上限，请减少学生或份数后另行提交'),
    'generation_internal': ('generation', 'PDF生成未完成，未进入打印队列；请联系教务核查任务，不要连续重试'),
    'generation_incomplete': ('generation', 'PDF生成失败，未进入打印队列；请联系教务核查任务，不要连续重试'),
}


class GenerationFailure(HTTPException):
    def __init__(self, code, *, question_ids=(), reason=None):
        if code not in FAILURE_INFO:
            raise ValueError('Unknown safe generation failure code')
        self.code = code
        self.reason = reason if reason in {'layout_width_unreadable','layout_no_safe_break','layout_invalid','layout_identity_mismatch','needs_manual','invalid_layout'} else None
        self.stage, message = FAILURE_INFO[code]
        self.question_ids = tuple(sorted({qid for qid in question_ids if type(qid) is int and qid > 0}))
        super().__init__(413 if code == 'task_page_limit' else 409, message)


def safe_failure(error):
    if isinstance(error, GenerationFailure):
        return error
    from src.pdf_runtime import PdfResourceError
    if isinstance(error, PdfResourceError):
        return GenerationFailure('generation_resource')
    return GenerationFailure('generation_internal')


def failure_info(code):
    return FAILURE_INFO.get(code, ('generation', '任务未完成，请联系教务核查任务')) if code else (None, None)


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()).hexdigest()


def snapshot(conn, teacher, session, students):
    """Caller owns this short transaction; same lesson -> session lock as grading."""
    if not students or len(students)>100 or len(set(students))!=len(students):raise HTTPException(422,'请选择1—100名不重复学生')
    klass, lesson, _ = service.lock_grading_session(conn,session)
    lesson_no,lesson_title=conn.execute('SELECT l.lesson_no,COALESCE(s.title_override,l.title) FROM classroom_session s JOIN lesson l ON l.id=s.lesson_id WHERE s.id=%s',(session,)).fetchone()
    row=conn.execute('SELECT owner_teacher_id,default_campus_id FROM klass WHERE id=%s FOR SHARE',(klass,)).fetchone()
    if not row or row[0]!=teacher:raise HTTPException(404,'课堂不存在或无权限')
    from src.api.ownership import lesson as allow_lesson
    allow_lesson(conn,teacher,lesson)
    if conn.execute('SELECT 1 FROM effective_session_document e JOIN source_document d ON d.id=e.document_id WHERE e.session_id=%s AND d.owner_teacher_id IS NULL LIMIT 1',(session,)).fetchone():
        raise HTTPException(409,'存在未核对归属的历史资料，未创建任务')
    from src.db.lesson_materials import require_ready
    documents=require_ready(conn,session)
    qids=service.locked_gradable_questions(conn,lesson,session)
    if not qids:raise HTTPException(409,'没有可批改的已审核完整题目')
    meta=assets.metadata_many(conn,qids)
    selected=[];skipped=[]
    for sid in sorted(students):
        owner=conn.execute('SELECT s.name,k.owner_teacher_id FROM student s JOIN klass k ON k.id=s.klass_id WHERE s.id=%s AND siyue_klass_visible(k.id)',(sid,)).fetchone()
        if not owner or owner[1]!=teacher:raise HTTPException(404,'学生不存在或无权限')
        service.require_grading_student(conn,session,sid)
        answers=dict(conn.execute('SELECT question_id,result FROM answer_record WHERE session_id=%s AND student_id=%s AND question_id=ANY(%s) ORDER BY question_id',(session,sid,qids)).fetchall())
        if set(answers)!=set(qids):raise HTTPException(409,'尚有未保存或未批改题目，请先核对完成批改')
        wrong=service.session_wrong_questions(conn,session,sid)
        if not wrong:skipped.append(sid);continue
        selected.append({'student_id':sid,'name':owner[0],'answers':sorted(answers.items()),'wrong':wrong})
    campus=conn.execute('SELECT cs.campus_id,c.name,c.active FROM classroom_session cs LEFT JOIN campus c ON c.id=cs.campus_id WHERE cs.id=%s',(session,)).fetchone()
    class_campus=row[1]
    blocked = ('班级尚未核对固定校区，请联系教务；仍可批改或下载' if class_campus is None else
               '课堂尚未核对校区，请联系教务；仍可批改或下载' if campus[0] is None else
               '班级与课堂校区不一致，请联系教务核对；未改变任何目的地' if class_campus!=campus[0] else
               '固定校区当前不可用，请联系教务；仍可批改或下载' if not campus[2] else None)
    roster=[list(r[:3])+[r[3].isoformat()] for r in conn.execute('SELECT ss.student_id,ss.attendance,s.active,ss.updated_at FROM session_student ss JOIN student s ON s.id=ss.student_id WHERE ss.session_id=%s ORDER BY ss.student_id',(session,))]
    return {'documents':documents,'roster':roster,'teacher_id':teacher,'session_id':session,'campus_id':campus[0],'campus_name':campus[1],
            'render_version':DEFAULT_RENDER_VERSION,'lesson_no':lesson_no,'lesson_title':lesson_title,'render_scale':RENDER_SCALE,
            'class_campus_id':class_campus,'can_print':blocked is None,'print_blocked_reason':blocked,
            'selected_ids':sorted(students),'students':selected,'skipped_ids':skipped,
            'content':{str(q):meta[q] for q in qids}}


def verify_current_technical(data,roots):
    """After SQL snapshot locks are released; immutable files are checked again
    by generation. This does not run for already-accepted idempotent retries.
    """
    for meta in data['content'].values():
        if meta.get('manual_override'):assets.verify_technical(meta,roots=roots)


def confirmation(data):
    return {'confirmation':digest(data),'campus_id':data['campus_id'],'campus_name':data['campus_name'],
            'class_campus_id':data['class_campus_id'],'can_print':data['can_print'],
            'print_blocked_reason':data['print_blocked_reason'],'student_ids':data['selected_ids'],
            'printable_students':len(data['students']),'skipped_ids':data['skipped_ids'],
            'questions':sum(len(s['wrong']) for s in data['students'])}


def submit(conn,teacher,session,body):
    request={'session_id':session,'students':sorted(body.student_ids),'campus_id':body.campus_id,'copies':body.copies,'confirmation':body.confirmation}
    request_hash=digest(request)
    try:
        # Teacher request lock precedes any grading locks; retries never create a new job.
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,2))",(str(teacher)+':'+str(body.request_key),))
        previous=conn.execute('SELECT id,request_hash FROM print_job WHERE owner_teacher_id=%s AND request_key=%s',(teacher,body.request_key)).fetchone()
        if previous:
            if previous[1]!=request_hash:raise HTTPException(409,'同一请求键内容不同，未创建新任务')
            conn.commit();return str(previous[0])
        # Serialize admission before the snapshot, not by PDF completion speed.
        # NO KEY UPDATE remains compatible with session FK key-share checks.
        row=conn.execute('SELECT active FROM campus WHERE id=%s FOR NO KEY UPDATE',(body.campus_id,)).fetchone()
        if not row or not row[0]:raise HTTPException(409,'校区不可用')
        data=snapshot(conn,teacher,session,body.student_ids)
        if not data['can_print']:raise HTTPException(409,data['print_blocked_reason'])
        if digest(data)!=body.confirmation:raise HTTPException(409,'保存、名单、题目或校区已变化，请重新核对后确认')
        if not data['students']:raise HTTPException(409,'所选学生没有可打印错题，未创建任务')
        if data['campus_id']!=body.campus_id:raise HTTPException(409,'本次课堂校区已变化，请重新确认')
        data['copies']=body.copies;data['parameters']=PARAMETERS;data['page_limit']=min(limits().pages,200)
        job=conn.execute("INSERT INTO print_job(owner_teacher_id,session_id,campus_id,request_key,request_hash,state,snapshot) VALUES (%s,%s,%s,%s,%s,'generating',%s::jsonb) RETURNING id",(teacher,session,body.campus_id,body.request_key,request_hash,json.dumps(data))).fetchone()[0]
        conn.commit();return str(job)
    except BaseException:conn.rollback();raise


def checked_bytes(path,sha,size,pages,roots):
    p=Path(path).resolve()
    if not any(p.is_relative_to(Path(r).resolve()) for r in roots):raise HTTPException(403,'文件路径不在允许目录')
    if not p.is_file():raise HTTPException(409,'登记文件缺失，未重新生成或改变登记')
    if not sha or not size or not pages or p.stat().st_size!=size or size>limits().output_bytes:raise HTTPException(409,'文件完整性登记不一致')
    data=p.read_bytes()
    if hashlib.sha256(data).hexdigest()!=sha or run('validate',{}, {'input.bin':data})['pages']!=pages:raise HTTPException(409,'文件校验失败，未改变原登记')
    return data


def render_options(data):
    """Missing version is a pre-header snapshot, never an implicit upgrade."""
    version=data.get('render_version',LEGACY_RENDER_VERSION)
    if version==LEGACY_RENDER_VERSION:return version,RENDER_SCALE,None
    if version not in PERSONAL_RENDER_VERSIONS:raise HTTPException(409,'文件排版版本不受支持，未生成或替换文件')
    number=data.get('lesson_no');scale=data.get('render_scale')
    if type(number) is not int or number<=0 or scale!=RENDER_SCALE:
        raise HTTPException(409,'文件页眉或排版快照不完整，未猜测当前资料')
    return version,scale,f'第{number}讲'


def personal_identity(data,student):
    """Keep pre-version cache keys exact; new files bind all header/layout inputs."""
    version,scale,_=render_options(data)
    content={str(w['question_id']):data['content'][str(w['question_id'])] for w in student['wrong']}
    identity={'teacher_id':data['teacher_id'],'session_id':data['session_id'],'student':student,'content':content}
    if version!=LEGACY_RENDER_VERSION:
        identity.update(render_version=version,lesson_no=data['lesson_no'],render_scale=scale)
    if version in MATERIAL_RENDER_VERSIONS:
        identity['documents'] = data['documents']
    return identity


def personal(conn,data,student,roots,prepared=None):
    """Reuse only this teacher/session/pupil AND exact answer/content snapshot."""
    version,scale,lesson_label=render_options(data)
    identity=personal_identity(data,student);content=identity['content']
    key=digest(identity)
    conn.commit()
    try:
        existing=conn.execute('SELECT id,file_path,sha256,bytes,pages FROM print_file WHERE owner_teacher_id=%s AND session_id=%s AND student_id=%s AND snapshot_hash=%s',(data['teacher_id'],data['session_id'],student['student_id'],key)).fetchone();conn.commit()
        if existing:
            raw=checked_bytes(*existing[1:],roots);return str(existing[0]),raw,existing[4]
        directory=ROOT/'files'/uuid.uuid4().hex;ensure_output_space(directory);directory.mkdir(parents=True,mode=0o700)
        questions=([prepared[w['question_id']] for w in student['wrong']] if prepared is not None else
                   service.load_question_objects(conn,student['wrong'],snapshot={int(k):v for k,v in content.items()},roots=roots))
        if version in MATERIAL_RENDER_VERSIONS:
            for question, wrong in zip(questions, student['wrong']):
                question.source_label = wrong.get('source_label', '')
                if version in SOURCE_LABEL_RENDER_VERSIONS:
                    # The category belongs to the frozen session association,
                    # not the current shared asset or a parsed display name.
                    question.source_kind = wrong.get('source_kind')
        from src.composers import compose_student_pdf
        try:
            result=compose_student_pdf(questions,student['name'],scale,None,str(directory/'generating.pdf'),
                                       render_version=version,lesson_label=lesson_label)
        except Exception as error:
            from src.content_files import ContentError
            from src.pdf_runtime import PdfResourceError
            if isinstance(error, PdfResourceError):raise
            if isinstance(error, ContentError):raise GenerationFailure('generation_asset') from error
            raise
        if result.get('errors') or not result.get('pages'):
            # Stable database IDs only; renderer qid strings and free-form errors
            # are deliberately not copied into logs or the task response.
            by_qid={question.qid:wrong['question_id'] for question,wrong in zip(questions,student['wrong'])}
            errors=result.get('errors') or []
            failing_ids=[by_qid[error.get('qid')] for error in errors
                         if isinstance(error,dict) and error.get('qid') in by_qid]
            reason=next((error.get('code') for error in errors if isinstance(error,dict)),None)
            raise GenerationFailure('generation_layout', question_ids=failing_ids, reason=reason)
        raw=(directory/'generating.pdf').read_bytes()
        try:pages=run('validate',{}, {'input.bin':raw})['pages']
        except Exception as error:raise GenerationFailure('generation_validation') from error
        if pages!=result['pages']:raise GenerationFailure('generation_validation')
        path=directory/'student.pdf';os.replace(directory/'generating.pdf',path)
        with path.open('rb') as f:os.fsync(f.fileno())
        fid=conn.execute('INSERT INTO print_file(owner_teacher_id,session_id,student_id,file_path,sha256,bytes,pages,snapshot_hash) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING id',(data['teacher_id'],data['session_id'],student['student_id'],str(path),hashlib.sha256(raw).hexdigest(),len(raw),pages,key)).fetchone()
        if not fid:
            conn.commit()
            existing=conn.execute('SELECT id,file_path,sha256,bytes,pages FROM print_file WHERE owner_teacher_id=%s AND session_id=%s AND student_id=%s AND snapshot_hash=%s',(data['teacher_id'],data['session_id'],student['student_id'],key)).fetchone();conn.commit()
            import shutil
            shutil.rmtree(directory)  # only this unpublished, exclusively created output
            return str(existing[0]),checked_bytes(*existing[1:],roots),existing[4]
        conn.commit();return str(fid[0]),raw,pages
    finally:
        conn.rollback()


def generate(conn,job,roots):
    data=conn.execute("SELECT snapshot FROM print_job WHERE id=%s AND state='generating'",(job,)).fetchone()
    conn.commit()
    if not data:return
    data=data[0];render_options(data);blobs={};order=[]
    unique={w['question_id']:w for student in data['students'] for w in student['wrong']}
    prepared={};total=0
    for qid,question in unique.items():
        try:obj=service.load_question_objects(conn,[question],snapshot={qid:data['content'][str(qid)]},roots=roots)[0]
        except Exception as error:
            from src.content_files import ContentError
            from src.pdf_runtime import PdfResourceError
            if isinstance(error, PdfResourceError):raise
            if isinstance(error,(ContentError,HTTPException,service.AnswerValidationError)):raise GenerationFailure('generation_asset',question_ids=[qid]) from error
            raise
        total+=len(obj.render_pdf)
        if total>limits().output_bytes:raise GenerationFailure('generation_resource')
        prepared[qid]=obj
    for student in data['students']:
        fid,raw,pages=personal(conn,data,student,roots,prepared=prepared)
        if sum(map(len,blobs.values()))+len(raw)>limits().output_bytes:raise GenerationFailure('generation_resource')
        name='p'+str(student['student_id'])+'.pdf';blobs[name]=raw
        order.append({'input':name,'student_id':student['student_id'],'pages':pages,'file_id':fid})
    # Final-task budget includes every pupil, copy and blank back; not campus totals.
    expanded=sum(s['pages']+s['pages']%2 for s in order)*data['copies']
    maximum=min(data.get('page_limit',200),limits().pages,200)
    if expanded>maximum:
        raise GenerationFailure('task_page_limit')
    bundled=run('bundle',{'students':order,'copies':data['copies']},blobs)
    directory=ROOT/'jobs'/str(job)/uuid.uuid4().hex;ensure_output_space(directory);directory.mkdir(parents=True,mode=0o700)
    path=directory/'print.pdf';raw=bundled['data'];path.write_bytes(raw)
    with path.open('rb') as f:os.fsync(f.fileno())
    try:pages=run('validate',{}, {'input.bin':raw})['pages']
    except Exception as error:raise GenerationFailure('generation_validation') from error
    if pages!=bundled['pages']:raise GenerationFailure('generation_validation')
    conn.execute("UPDATE print_job SET state='queued',pdf_path=%s,pdf_sha256=%s,pdf_bytes=%s,pages=%s,page_manifest=%s::jsonb,updated_at=now() WHERE id=%s AND state='generating'",(str(path),hashlib.sha256(raw).hexdigest(),len(raw),pages,json.dumps(bundled['manifest']),job));conn.commit()


class Generator:
    """One bounded generator per DB, persistent pending rows, no printing consumer."""
    def __init__(self):self.stop=threading.Event();self.wake=threading.Event();self.budget=None;self.thread=None
    def start(self):
        self.thread=threading.Thread(target=self.loop,name='siyue-pdf-generation',daemon=True);self.thread.start()
    def close(self):
        self.stop.set();self.wake.set()
        if self.budget:self.budget.cancelled.set()
        if self.thread:self.thread.join(10)
        if self.thread and self.thread.is_alive():raise RuntimeError('自有生成线程尚未退出')
    def loop(self):
        while not self.stop.is_set():
            try:
                with connect() as conn:
                    conn.execute("SET statement_timeout='3000ms'")
                    locked=conn.execute("SELECT pg_try_advisory_lock(1397312838,2)").fetchone()[0];conn.commit()
                    if locked:
                        row=conn.execute("SELECT id FROM print_job WHERE state='generating' AND snapshot IS NOT NULL AND request_key IS NOT NULL ORDER BY seq LIMIT 1").fetchone();conn.commit()
                        if row and not self.stop.is_set():
                            try:
                                from src.api.deps import ALLOWED_ROOTS
                                with bounded_request() as self.budget:
                                    if not self.stop.is_set():generate(conn,row[0],ALLOWED_ROOTS)
                            except Exception as error:
                                conn.rollback()
                                from src.pdf_runtime import PdfResourceError
                                if self.stop.is_set():pass  # safe pre-execution resume on next startup
                                elif isinstance(error,PdfResourceError) and error.status==503:
                                    self.stop.wait(1)  # pre-execution only; never replay dispatching
                                else:
                                    failure=safe_failure(error);code=failure.code
                                    conn.execute("UPDATE print_job SET state='failed',failure_code=%s,updated_at=now() WHERE id=%s AND state='generating'",(code,row[0]));conn.commit()
                                    import logging
                                    logging.getLogger(__name__).error('PDF job %s failed code=%s stage=%s question_ids=%s reason=%s exception=%s',row[0],code,failure.stage,list(failure.question_ids),failure.reason,type(error).__name__)
                            finally:self.budget=None
                            continue
            except Exception:
                # Do not expose DSN/stack or hot-loop while DB is unavailable.
                pass
            self.wake.wait(2);self.wake.clear()
