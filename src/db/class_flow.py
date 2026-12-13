"""Small teacher-owned class/lesson flow; no historical identity is reused.

The content lock precedes class/session locks. Rendering and filesystem work
never happen here. Teacher deletion is separate from operator history archive.
"""
from datetime import date
import hashlib
import json
import uuid

from fastapi import HTTPException
from src.db import service
from src.db.content_control import lock_lesson


def _hash(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()


def _receipt(conn,teacher,kind,key,identity,oid):
    if key:conn.execute('INSERT INTO catalog_creation_request(teacher_id,object_type,request_key,request_hash,object_id) VALUES(%s,%s,%s,%s,%s)',(teacher,kind,key,identity,oid))
    return oid


def create_class(conn, teacher, name, campus, *, request_key=None, course_id=None):
    name=name.strip()
    identity=_hash({'name':name,'campus':campus,'course_id':course_id})
    with service.grading_transaction(conn):
        lock_lesson(conn,0)
        if request_key:
            old=conn.execute("SELECT r.object_id,r.request_hash,k.deleted_at,k.owner_teacher_id FROM catalog_creation_request r JOIN klass k ON k.id=r.object_id WHERE r.teacher_id=%s AND r.object_type='klass' AND r.request_key=%s FOR UPDATE OF k",(teacher,request_key)).fetchone()
            if old:
                if old[3]!=teacher:raise HTTPException(404,'班级不存在或无访问权限')
                if old[1]!=identity:raise HTTPException(409,'相同班级请求键内容不同，未覆盖原班级')
                if old[2] is not None or not conn.execute('SELECT siyue_klass_visible(%s)',(old[0],)).fetchone()[0]:raise HTTPException(409,'该请求对应班级已删除或归档，未恢复；新建请重新提交')
                return old[0]
        if not conn.execute('SELECT id FROM campus WHERE id=%s AND active FOR SHARE',(campus,)).fetchone():
            raise HTTPException(409,'请选择有效校区')
        if course_id is not None:
            # Legacy clients may supply an explicitly authorized curriculum.
            from src.api.ownership import course
            course(conn,teacher,course_id)
            old=conn.execute('SELECT id,owner_teacher_id,default_campus_id,deleted_at FROM klass WHERE course_id=%s AND name=%s FOR UPDATE',(course_id,name)).fetchone()
            if old:
                if old[1]!=teacher or old[2]!=campus or old[3] is not None or not conn.execute('SELECT siyue_klass_visible(%s)',(old[0],)).fetchone()[0]:
                    raise HTTPException(409,'该课程已有同名班级或已删除记录，未覆盖归属或历史')
                return _receipt(conn,teacher,'klass',request_key,identity,old[0])
        else:
            # Preserve required relational tables without exposing setup work.
            course_id=conn.execute("INSERT INTO course(code,grade,term,track) VALUES(%s,'','','') RETURNING id",('class-'+uuid.uuid4().hex,)).fetchone()[0]
            conn.execute('INSERT INTO teacher_course(teacher_id,course_id,can_manage) VALUES(%s,%s,true)',(teacher,course_id))
        oid=conn.execute('''INSERT INTO klass(course_id,name,owner_teacher_id,default_campus_id)
          VALUES(%s,%s,%s,%s) RETURNING id''',(course_id,name,teacher,campus)).fetchone()[0]
        return _receipt(conn,teacher,'klass',request_key,identity,oid)


def session_row(conn,sid):
    row=conn.execute('''SELECT s.id,s.klass_id,s.lesson_id,s.session_date,s.status,s.campus_id,
      l.lesson_no,COALESCE(s.title_override,l.title) FROM classroom_session s JOIN lesson l ON l.id=s.lesson_id WHERE s.id=%s''',(sid,)).fetchone()
    return dict(zip(('id','klass_id','lesson_id','session_date','status','campus_id','lesson_no','title'),row))


def create_lesson(conn,teacher,klass_id,number,title,*,request_key=None):
    title=title.strip()
    identity=_hash({'klass_id':klass_id,'lesson_no':number,'title':title})
    with service.grading_transaction(conn):
        lock_lesson(conn,0)
        klass=conn.execute('SELECT course_id,default_campus_id FROM klass WHERE id=%s AND owner_teacher_id=%s AND active AND siyue_klass_visible(id) FOR UPDATE',(klass_id,teacher)).fetchone()
        if not klass:raise HTTPException(404,'班级不存在或无访问权限')
        if request_key:
            old=conn.execute("SELECT r.object_id,r.request_hash,s.deleted_at FROM catalog_creation_request r JOIN classroom_session s ON s.id=r.object_id WHERE r.teacher_id=%s AND r.object_type='session' AND r.request_key=%s FOR UPDATE OF s",(teacher,request_key)).fetchone()
            if old:
                if old[1]!=identity:raise HTTPException(409,'相同讲次请求键内容不同，未覆盖')
                if old[2] is not None or not conn.execute('SELECT siyue_session_visible(%s)',(old[0],)).fetchone()[0]:raise HTTPException(409,'该请求对应讲次已删除或归档，未恢复；新建请重新提交')
                return session_row(conn,old[0])
        lesson=conn.execute('INSERT INTO lesson(course_id,lesson_no,title) VALUES(%s,%s,%s) ON CONFLICT(course_id,lesson_no) DO NOTHING RETURNING id',(klass[0],number,title)).fetchone()
        lid=lesson[0] if lesson else conn.execute('SELECT id FROM lesson WHERE course_id=%s AND lesson_no=%s',(klass[0],number)).fetchone()[0]
        existing=conn.execute('SELECT s.id,COALESCE(s.title_override,l.title) FROM classroom_session s JOIN lesson l ON l.id=s.lesson_id WHERE s.klass_id=%s AND s.lesson_id=%s AND s.deleted_at IS NULL ORDER BY s.id FOR UPDATE OF s',(klass_id,lid)).fetchall()
        if existing:
            if len(existing)!=1 or not conn.execute('SELECT siyue_session_visible(%s)',(existing[0][0],)).fetchone()[0]:raise HTTPException(409,'该班该讲已有历史课堂，需先核对；未覆盖或恢复')
            if existing[0][1]!=title:raise HTTPException(409,'该班该讲已存在且标题不同，未覆盖原讲次')
            return session_row(conn,_receipt(conn,teacher,'session',request_key,identity,existing[0][0]))
        sid=conn.execute('''INSERT INTO classroom_session(klass_id,lesson_id,session_date,campus_id,materials_managed,title_override)
          VALUES(%s,%s,%s,%s,true,%s) RETURNING id''',(klass_id,lid,date.today(),klass[1],title)).fetchone()[0]
        conn.execute("INSERT INTO session_student(session_id,student_id,attendance) SELECT %s,id,'present' FROM student WHERE klass_id=%s AND active AND NOT session_only",(sid,klass_id))
        return session_row(conn,_receipt(conn,teacher,'session',request_key,identity,sid))


def delete(conn,teacher,kind,oid):
    if kind not in ('klass','session'):raise HTTPException(404,'对象不存在')
    table='klass' if kind=='klass' else 'classroom_session'
    with service.grading_transaction(conn):
        lock_lesson(conn,0)
        kid=oid if kind=='klass' else (conn.execute('SELECT klass_id FROM classroom_session WHERE id=%s',(oid,)).fetchone() or (None,))[0]
        klass=conn.execute('SELECT id,deleted_at FROM klass WHERE id=%s AND owner_teacher_id=%s FOR UPDATE',(kid,teacher)).fetchone()
        if not klass:raise HTTPException(404,'对象不存在或无访问权限')
        target=klass if kind=='klass' else conn.execute('SELECT id,deleted_at FROM classroom_session WHERE id=%s FOR UPDATE',(oid,)).fetchone()
        if not target:raise HTTPException(404,'对象不存在或无访问权限')
        if target[1] is not None:return {'ok':True,'object_type':kind,'object_id':oid,'deleted':True,'changed':False}
        visible='siyue_klass_visible' if kind=='klass' else 'siyue_session_visible'
        if not conn.execute(f'SELECT {visible}(%s)',(oid,)).fetchone()[0]:raise HTTPException(409,'对象已归档或班级已删除，未改变历史归档')
        if kind=='klass':conn.execute('SELECT id FROM classroom_session WHERE klass_id=%s ORDER BY id FOR UPDATE',(kid,)).fetchall()
        if conn.execute('''SELECT 1 FROM print_job j JOIN classroom_session s ON s.id=j.session_id
          WHERE (CASE WHEN %s='klass' THEN s.klass_id=%s ELSE s.id=%s END)
          AND j.state IN ('generating','queued','claimed','dispatching','spooling','uncertain') LIMIT 1''',(kind,kid,oid)).fetchone():
            raise HTTPException(409,'关联打印任务尚未结束或结果待核实，请先处理；未删除或取消任何任务')
        conn.execute(f'UPDATE {table} SET deleted_at=now() WHERE id=%s',(oid,))
        conn.execute("INSERT INTO teacher_deletion_event(object_type,object_id,operation,actor_teacher_id,reason) VALUES(%s,%s,'delete',%s,'教师确认删除，保留历史批改和打印记录')",(kind,oid,teacher))
    return {'ok':True,'object_type':kind,'object_id':oid,'deleted':True,'changed':True}


def listing(conn):
    def rows(sql,fields):return [dict(zip(fields,row)) for row in conn.execute(sql)]
    return {'klasses':rows('''SELECT k.id,k.name,k.owner_teacher_id,k.default_campus_id,k.deleted_at FROM klass k WHERE k.deleted_at IS NOT NULL ORDER BY k.id''',('id','name','owner_teacher_id','default_campus_id','deleted_at')),
      'sessions':rows('''SELECT s.id,s.klass_id,k.name,l.lesson_no,COALESCE(s.title_override,l.title),s.deleted_at FROM classroom_session s JOIN klass k ON k.id=s.klass_id JOIN lesson l ON l.id=s.lesson_id WHERE s.deleted_at IS NOT NULL ORDER BY s.id''',('id','klass_id','klass_name','lesson_no','title','deleted_at')),
      'events':rows('SELECT id,object_type,object_id,operation,actor_teacher_id,reason,created_at FROM teacher_deletion_event ORDER BY id DESC',('id','object_type','object_id','operation','actor_teacher_id','reason','created_at'))}


def restore(conn,actor,kind,oid,reason):
    if kind not in ('klass','session'):raise HTTPException(404,'对象不存在')
    table='klass' if kind=='klass' else 'classroom_session'
    with service.grading_transaction(conn):
        lock_lesson(conn,0)
        kid=oid if kind=='klass' else (conn.execute('SELECT klass_id FROM classroom_session WHERE id=%s',(oid,)).fetchone() or (None,))[0]
        klass=conn.execute('SELECT id,deleted_at FROM klass WHERE id=%s FOR UPDATE',(kid,)).fetchone()
        if not klass:raise HTTPException(404,'对象不存在')
        row=klass if kind=='klass' else conn.execute('SELECT id,deleted_at,lesson_id FROM classroom_session WHERE id=%s FOR UPDATE',(oid,)).fetchone()
        if not row:raise HTTPException(404,'对象不存在')
        if conn.execute('SELECT 1 FROM history_archived_object WHERE (object_type=%s AND object_id=%s) OR (object_type=\'klass\' AND object_id=%s)',(kind,oid,kid)).fetchone():raise HTTPException(409,'历史归档需原受控归档流程核查，不通过教师删除恢复入口改变')
        if kind=='session':
            if klass[1] is not None:raise HTTPException(409,'请先核对并恢复所属班级')
            if conn.execute('SELECT 1 FROM classroom_session WHERE klass_id=%s AND lesson_id=%s AND id<>%s AND deleted_at IS NULL',(kid,row[2],oid)).fetchone():raise HTTPException(409,'该班该讲已有新课堂，不能覆盖或复用历史ID')
        if row[1] is None:return {'ok':True,'object_type':kind,'object_id':oid,'restored':True,'changed':False}
        conn.execute(f'UPDATE {table} SET deleted_at=NULL WHERE id=%s',(oid,))
        conn.execute("INSERT INTO teacher_deletion_event(object_type,object_id,operation,actor_teacher_id,reason) VALUES(%s,%s,'restore',%s,%s)",(kind,oid,actor,reason))
    return {'ok':True,'object_type':kind,'object_id':oid,'restored':True,'changed':True}
