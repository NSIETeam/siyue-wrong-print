"""Ordered classroom materials and atomic, explicit multi-class PDF association.

Canonical immutable documents/questions are reused only within the caller's
existing material access. Links carry presentation category/order; never infer
identity, class, lesson or category from the filename.
"""
import hashlib
import json
import uuid
from pathlib import Path
from fastapi import HTTPException
from src.db import service

LABELS={'pretest':'课前测','classroom_test':'课堂训练','handout':'其他','other':'其他'}


def materials(conn,session_id):
    rows=conn.execute(f'''SELECT e.document_id,e.display_name,e.source_kind,e.position,trim(d.original_sha256),d.status,
      count(q.id),count(q.id) FILTER(WHERE {service.GRADABLE_QUESTION_SQL}),
      count(q.id) FILTER(WHERE q.status='active' AND (q.review_status='pending' OR (q.review_status='approved' AND NOT ({service.GRADABLE_QUESTION_SQL})))),
      count(q.id) FILTER(WHERE q.is_anomaly),count(q.id) FILTER(WHERE q.status='active')
      FROM effective_session_document e JOIN source_document d ON d.id=e.document_id
      LEFT JOIN question q ON q.source_document_id=d.id WHERE e.session_id=%s
      GROUP BY e.document_id,e.display_name,e.source_kind,e.position,d.original_sha256,d.status ORDER BY e.position,e.document_id''',(session_id,)).fetchall()
    return [{'document_id':r[0],'document_name':r[1],'source_kind':r[2],'position':r[3],'sha256':r[4],
             'status':r[5],'total':r[6],'gradable':r[7],'pending_review':r[8],'anomaly':r[9],
             'ready':r[5]=='active' and r[10]>0 and r[7]==r[10] and r[8]==0}
            for r in rows]


def require_ready(conn,session_id):
    rows=materials(conn,session_id)
    if not rows:
        raise service.AnswerValidationError('本讲暂无资料，请先上传PDF并完成审核')
    if any(not r['ready'] for r in rows):
        raise service.AnswerValidationError('本讲有关联资料尚未完成审核或存在异常/无有效题目，请先核对全部资料；未静默遗漏')
    return rows


def remove(conn,teacher,session_id,document_id):
    """Remove only this classroom's live association, preserving immutable history.

    The global content lock is shared by material admission, grading and print
    snapshots. Existing accepted jobs keep their frozen inputs and can never be
    rewritten by removing a live association. No source or filesystem writes.
    """
    if not all(service._positive_id(value) for value in (teacher,session_id,document_id)):
        raise HTTPException(422,'对象ID必须是有效正整数')
    with service.grading_transaction(conn):
        from src.db.content_control import lock_lesson
        lock_lesson(conn,0)
        if not conn.execute('SELECT id FROM teacher WHERE id=%s AND active FOR SHARE',(teacher,)).fetchone():
            raise HTTPException(404,'课堂不存在或无管理权限')
        target=conn.execute('''SELECT cs.lesson_id,cs.materials_managed FROM classroom_session cs
          JOIN klass k ON k.id=cs.klass_id WHERE cs.id=%s AND k.owner_teacher_id=%s
          AND k.active AND siyue_session_visible(cs.id) FOR UPDATE OF cs FOR SHARE OF k''',(session_id,teacher)).fetchone()
        if not target:raise HTTPException(404,'课堂不存在或无管理权限')
        old=conn.execute('SELECT removed_at FROM session_document WHERE session_id=%s AND document_id=%s FOR UPDATE',(session_id,document_id)).fetchone()
        if old and old[0] is not None:
            remaining=len(materials(conn,session_id))
            return {'session_id':session_id,'document_id':document_id,'removed':True,'changed':False,
                    'already_removed':True,'remaining_materials':remaining,'requires_upload':not remaining,
                    'message':'资料已从本讲移除；未恢复或改变历史记录'}
        # Legacy lessons can share a lesson_id across several classes. Freeze
        # exactly THIS classroom's effective set before turning off its fallback.
        before=conn.execute('SELECT document_id,source_kind,position,display_name FROM effective_session_document WHERE session_id=%s ORDER BY position,document_id',(session_id,)).fetchall()
        if document_id not in {row[0] for row in before}:
            raise HTTPException(404,'资料不在当前讲次中，未修改任何关联')
        if not target[1]:
            if len({row[0] for row in before})!=len(before):
                raise HTTPException(409,'本讲历史资料关联重复，请先核查；未移除或覆盖')
            conn.execute('''INSERT INTO session_document(session_id,document_id,source_kind,position,display_name)
              SELECT session_id,document_id,source_kind,position,display_name FROM effective_session_document
              WHERE session_id=%s ON CONFLICT(session_id,document_id) DO NOTHING''',(session_id,))
            conn.execute('UPDATE classroom_session SET materials_managed=true WHERE id=%s',(session_id,))
            frozen=conn.execute('SELECT document_id,source_kind,position,display_name FROM effective_session_document WHERE session_id=%s ORDER BY position,document_id',(session_id,)).fetchall()
            if frozen!=before:raise HTTPException(409,'本讲历史资料关联有冲突，请先核查；未移除或覆盖')
        changed=conn.execute('''UPDATE session_document SET removed_at=now(),removed_by=%s
          WHERE session_id=%s AND document_id=%s AND removed_at IS NULL RETURNING document_id''',(teacher,session_id,document_id)).fetchone()
        if not changed:raise HTTPException(409,'资料关联已变化，请刷新核对；未修改历史')
        conn.execute("UPDATE classroom_session SET status=CASE WHEN status='completed' THEN 'grading' ELSE status END,updated_at=now() WHERE id=%s",(session_id,))
        remaining=len(materials(conn,session_id))
        return {'session_id':session_id,'document_id':document_id,'removed':True,'changed':True,
                'already_removed':False,'remaining_materials':remaining,'requires_upload':not remaining,
                'message':'资料已从本讲移除；历史批改与打印文件保留'+('，请重新上传PDF' if not remaining else '')}


def authorized_document(conn,teacher,sha):
    return conn.execute('''SELECT d.id,d.lesson_id,d.original_name,d.source_kind FROM source_document d
      JOIN lesson l ON l.id=d.lesson_id WHERE d.original_sha256=%s AND d.status='active' AND d.file_type='PDF'
      AND d.owner_teacher_id IS NOT NULL AND siyue_document_visible_for(d.id,%s) AND (d.owner_teacher_id=%s OR EXISTS(
        SELECT 1 FROM teacher_course tc WHERE tc.teacher_id=%s AND tc.course_id=l.course_id) OR EXISTS(
        SELECT 1 FROM effective_session_document e JOIN classroom_session cs ON cs.id=e.session_id
        JOIN klass k ON k.id=cs.klass_id WHERE e.document_id=d.id AND k.owner_teacher_id=%s AND siyue_session_visible(cs.id)))
      ORDER BY d.id LIMIT 1''',(sha,teacher,teacher,teacher,teacher)).fetchone()


def prepare(conn,teacher,items):
    """Expensive processing before admission locks; every new output is private."""
    from src.api import upload
    from src.content_files import verified_pdf
    from src.db import assets
    from src.question_manifest import read_questions
    from src.file_state import file_lock
    from src.pdf_runtime import ensure_output_space
    prepared=[];seen={}
    for filename,kind,raw in items:
        upload.validate_pdf_upload(filename,raw)
        if kind not in ('pretest','classroom_test','other'):raise HTTPException(422,'每份PDF请选择课堂训练、课前测或其他')
        sha=hashlib.sha256(raw).hexdigest()
        if sha in seen:
            prepared.append({**seen[sha],'filename':filename,'kind':kind});continue
        existing=authorized_document(conn,teacher,sha)
        if existing:
            qids=[r[0] for r in conn.execute('SELECT id FROM question WHERE source_document_id=%s ORDER BY id',(existing[0],))]
            if not qids:raise HTTPException(409,'已有资料没有题目，需核查；未覆盖或重拆')
            meta=assets.metadata_many(conn,qids);conn.commit()
            for value in meta.values():assets.read_content(value,candidate=True)
            item={'sha':sha,'filename':filename,'kind':kind,'existing':existing[0]};seen[sha]=item;prepared.append(item);continue
        conn.commit()
        ensure_output_space(upload.UPLOAD_DIR);upload.UPLOAD_DIR.mkdir(parents=True,exist_ok=True)
        saved=upload.UPLOAD_DIR/(sha+'.pdf')
        with file_lock(saved):
            if saved.exists():
                if hashlib.sha256(saved.read_bytes()).hexdigest()!=sha:raise HTTPException(409,'源文件内容冲突，未覆盖')
            else:
                with saved.open('xb') as stream:stream.write(raw)
        work=upload.UPLOAD_DIR/(sha+'_materials_'+uuid.uuid4().hex);work.mkdir(mode=0o700)
        result=upload.import_pdf(str(saved),output_dir=str(work),source_type='PDF')
        if 'error' in result:raise HTTPException(422,'PDF无法完整拆题，请核对原生PDF/题号；未建立课堂或资料关联')
        manifest=work/'questions.json';manifest.write_text(json.dumps(result,ensure_ascii=False))
        questions=read_questions(str(manifest))
        if not questions:raise HTTPException(422,'PDF没有可识别题目，未建立资料关联')
        for question in questions:
            if question.asset_pdf:verified_pdf(question.asset_pdf,question.asset_sha256,question.asset_bytes,single=True)
        rows=[q.to_dict() for q in questions]
        from src.pdf_runtime import run
        checks=run('review',{'source':str(saved),'source_sha256':sha,'questions':[
            {'question_id':q['qid'],'qid':q['qid'],'original_no':q['original_no'],'crop':[[0,*q['crop']]],
             'assets':[[1,q['asset_pdf'],q['asset_sha256'],q['asset_bytes'],{'anomaly_codes':q['anomaly_codes']}]]} for q in rows]})['results']
        if len(checks)!=len(rows) or any(r['question_id']!=q['qid'] for r,q in zip(checks,rows)):
            raise HTTPException(409,'自动检查结果身份不一致，全部未关联')
        for row,check in zip(rows,checks):row['auto_review_check']=check
        item={'sha':sha,'filename':filename,'kind':kind,'manifest':str(manifest),'questions':rows};seen[sha]=item;prepared.append(item)
    return prepared


def admit(conn,teacher,klass_ids,lesson_no,key,request_hash,prepared):
    """One transaction for all authorization, lessons, sessions, links and receipt."""
    from src.db.content_control import lock_lesson
    from src.db.import_json import import_questions_json
    from datetime import date
    try:
        lock_lesson(conn,0)
        conn.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,9))',(str(teacher)+':'+str(key),))
        classes=conn.execute('SELECT id,course_id,default_campus_id FROM klass WHERE id=ANY(%s) AND owner_teacher_id=%s AND active AND siyue_klass_visible(id) ORDER BY id FOR SHARE',(klass_ids,teacher)).fetchall()
        if {r[0] for r in classes}!=set(klass_ids):raise HTTPException(404,'部分班级不存在或无权限；全部未关联')
        old=conn.execute('SELECT request_hash,response FROM lesson_import_request WHERE teacher_id=%s AND request_key=%s',(teacher,key)).fetchone()
        if old:
            if old[0]!=request_hash:raise HTTPException(409,'同一导入请求键内容不同，未改变原记录')
            if any(not conn.execute('SELECT siyue_session_visible(%s)',(target['session_id'],)).fetchone()[0] for target in old[1]['sessions']):
                raise HTTPException(409,'原导入请求对应的班级或讲次已删除/归档，未恢复或重新关联；请刷新')
            if conn.execute('''SELECT 1 FROM session_document WHERE session_id=ANY(%s)
              AND document_id=ANY(%s) AND removed_at IS NOT NULL LIMIT 1''',
              ([target['session_id'] for target in old[1]['sessions']],[doc['document_id'] for doc in old[1]['documents']])).fetchone():
                raise HTTPException(409,'原导入请求的资料已从本讲移除，未自动恢复；请选择正确资料重新上传')
            conn.commit();return old[1]
        sessions=[]
        for kid,cid,campus in classes:
            lid=conn.execute('INSERT INTO lesson(course_id,lesson_no,title) VALUES(%s,%s,%s) ON CONFLICT(course_id,lesson_no) DO NOTHING RETURNING id',(cid,lesson_no,f'第{lesson_no}讲')).fetchone()
            lid=lid[0] if lid else conn.execute('SELECT id FROM lesson WHERE course_id=%s AND lesson_no=%s',(cid,lesson_no)).fetchone()[0]
            rows=conn.execute('SELECT id,materials_managed FROM classroom_session WHERE klass_id=%s AND lesson_id=%s AND deleted_at IS NULL ORDER BY id FOR UPDATE',(kid,lid)).fetchall()
            if len(rows)>1:raise HTTPException(409,'该班该讲有多个历史课堂，请先明确对应课堂；全部未关联')
            if rows:
                sid,managed=rows[0]
                if not conn.execute('SELECT siyue_session_visible(%s)',(sid,)).fetchone()[0]:raise HTTPException(409,'该班该讲的历史课堂已归档，请先受控核查；未重新关联')
            else:
                sid=conn.execute('INSERT INTO classroom_session(klass_id,lesson_id,session_date,campus_id,materials_managed) VALUES(%s,%s,%s,%s,true) RETURNING id',(kid,lid,date.today(),campus)).fetchone()[0];managed=True
                conn.execute("INSERT INTO session_student(session_id,student_id,attendance) SELECT %s,id,'present' FROM student WHERE klass_id=%s AND active AND NOT session_only",(sid,kid))
            if not managed:
                # Preserve the exact legacy effective set before adding a link.
                if conn.execute('SELECT 1 FROM source_document WHERE lesson_id=%s AND owner_teacher_id IS NULL',(lid,)).fetchone():raise HTTPException(409,'该讲存在未映射历史资料，未接管')
                conn.execute('INSERT INTO session_document(session_id,document_id,source_kind,position,display_name) SELECT session_id,document_id,source_kind,position,display_name FROM effective_session_document WHERE session_id=%s ON CONFLICT DO NOTHING',(sid,))
                conn.execute('UPDATE classroom_session SET materials_managed=true WHERE id=%s',(sid,))
            sessions.append({'klass_id':kid,'lesson_id':lid,'session_id':sid})
        docs=[];touched=set()
        for item in prepared:
            # Recheck under the common short lock: a concurrent request may have
            # published identical bytes after preparation. Never append questions.
            existing=authorized_document(conn,teacher,item['sha'])
            if existing:did=existing[0];reused=True
            else:
                if 'manifest' not in item:raise HTTPException(409,'可复用资料资格已变化，请刷新；全部未关联')
                stats=import_questions_json(conn,item['manifest'],sessions[0]['lesson_id'],source_kind=item['kind'],owner_teacher_id=teacher,commit=False,validate_assets=False,prepared_questions=item['questions'])
                if len(stats['documents'])!=1:raise HTTPException(409,'资料来源不唯一，未关联')
                did=stats['documents'][0][0];reused=bool(stats.get('documents_reused'))
                if not reused:conn.execute('UPDATE source_document SET original_name=%s,association_only=true WHERE id=%s',(item['filename'],did))
            for target in sessions:
                sid=target['session_id']
                before=conn.execute('SELECT source_kind,display_name,removed_at FROM session_document WHERE session_id=%s AND document_id=%s',(sid,did)).fetchone()
                if before and before[2] is not None:
                    raise HTTPException(409,'相同PDF已从本讲移除，未自动恢复；请选择正确资料上传')
                if not before:
                    position=conn.execute('SELECT COALESCE(max(position)+1,0) FROM session_document WHERE session_id=%s',(sid,)).fetchone()[0]
                    conn.execute('INSERT INTO session_document(session_id,document_id,source_kind,position,display_name) VALUES(%s,%s,%s,%s,%s)',(sid,did,item['kind'],position,item['filename']));touched.add(sid)
            effective_kinds=sorted({r[0] for r in conn.execute('SELECT source_kind FROM session_document WHERE session_id=ANY(%s) AND document_id=%s',([t['session_id'] for t in sessions],did))})
            # A duplicate import retains each classroom's existing category;
            # its receipt must not claim the newly selected label replaced it.
            docs.append({'document_id':did,'name':item['filename'],'source_kind':effective_kinds[0],
                         'source_kinds':effective_kinds,'reused':reused})
        if touched:conn.execute("UPDATE classroom_session SET status=CASE WHEN status='completed' THEN 'grading' ELSE status END,updated_at=now() WHERE id=ANY(%s)",(list(touched),))
        response={'ok':True,'sessions':sessions,'documents':docs,'note':'相同文件沿用原资料及各课堂原分类；新资料已追加，需完成审核后批改整讲'}
        conn.execute('INSERT INTO lesson_import_request(teacher_id,request_key,request_hash,response) VALUES(%s,%s,%s,%s::jsonb)',(teacher,key,request_hash,json.dumps(response)))
        conn.commit();return response
    except BaseException:conn.rollback();raise
