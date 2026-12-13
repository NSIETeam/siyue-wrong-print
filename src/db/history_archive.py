"""Explicit historical visibility, never deletion, ownership repair or replay.

Only the restricted operator calls apply(); HTTP administration is read-only.
The event ledger is append-only and does not alter a business row or file.
"""
import hashlib
import json
import uuid
from fastapi import HTTPException
from src.db import service

KINDS={'klasses':('klass','klass'), 'sessions':('session','classroom_session'),
       'documents':('document','source_document')}


def normalize(objects):
    if not isinstance(objects,dict) or set(objects)!=set(KINDS):
        raise ValueError('Explicit klass/session/document lists are required')
    out={}
    for key,values in objects.items():
        if (not isinstance(values,list) or len(values)>1000 or
            any(type(i) is not int or not 0<i<=9223372036854775807 for i in values)
            or len(set(values))!=len(values)):
            raise ValueError('Invalid explicit archive object list')
        out[key]=sorted(values)
    if not any(out.values()):raise ValueError('Empty archive scope')
    return out


def inspect(conn,objects):
    """Read-only checkpoint; digest covers direct rows and changing associations.

    Names in this result are class/document metadata only, never student names,
    answer contents, credentials, filesystem paths or task snapshots.
    """
    objects=normalize(objects)
    selected={}
    for key,(_,table) in KINDS.items():
        # Closed internal table names. A JSON digest notices every column change
        # without serializing its values into reports (including private rows).
        rows=conn.execute(f'SELECT id,md5(row_to_json(t)::text) FROM {table} t WHERE id=ANY(%s) ORDER BY id',
                          (objects[key],)).fetchall()
        if [r[0] for r in rows]!=objects[key]:raise ValueError('An archive object is missing')
        selected[key]=rows
    k=objects['klasses'];s=objects['sessions'];d=objects['documents']
    queries={
      'students':('SELECT id,md5(row_to_json(t)::text) FROM student t WHERE klass_id=ANY(%s) ORDER BY id',(k,)),
      'roster':('SELECT session_id,student_id,md5(row_to_json(t)::text) FROM session_student t WHERE session_id=ANY(%s) ORDER BY session_id,student_id',(s,)),
      'answers':('SELECT id,md5(row_to_json(t)::text) FROM answer_record t WHERE session_id=ANY(%s) ORDER BY id',(s,)),
      'questions':('SELECT id,md5(row_to_json(t)::text) FROM question t WHERE source_document_id=ANY(%s) ORDER BY id',(d,)),
      'assets':('SELECT t.id,md5(row_to_json(t)::text) FROM question_asset t JOIN question q ON q.id=t.question_id WHERE q.source_document_id=ANY(%s) ORDER BY t.id',(d,)),
      'legacy_tasks':('SELECT id,md5(row_to_json(t)::text) FROM print_task t WHERE session_id=ANY(%s) ORDER BY id',(s,)),
      'jobs':('SELECT t.id,md5(row_to_json(t)::text) FROM print_job t JOIN classroom_session cs ON cs.id=t.session_id WHERE t.session_id=ANY(%s) OR cs.klass_id=ANY(%s) ORDER BY t.id',(s,k)),
      'files':('SELECT t.id,md5(row_to_json(t)::text) FROM print_file t JOIN classroom_session cs ON cs.id=t.session_id WHERE t.session_id=ANY(%s) OR cs.klass_id=ANY(%s) ORDER BY t.id',(s,k)),
      'effective_links':('SELECT e.session_id,e.document_id,e.source_kind,e.position FROM effective_session_document e JOIN classroom_session cs ON cs.id=e.session_id WHERE e.document_id=ANY(%s) OR e.session_id=ANY(%s) OR cs.klass_id=ANY(%s) ORDER BY e.session_id,e.position,e.document_id',(d,s,k)),
      'class_sessions':('SELECT id,md5(row_to_json(cs)::text) FROM classroom_session cs WHERE klass_id=ANY(%s) ORDER BY id',(k,)),
    }
    related={key:conn.execute(sql,args).fetchall() for key,(sql,args) in queries.items()}
    cross={
      'other_sessions_of_classes':[r[0] for r in related['class_sessions'] if r[0] not in s],
      'shared_documents':[{'session_id':r[0],'document_id':r[1]} for r in related['effective_links'] if r[1] in d and r[0] not in s],
    }
    token=hashlib.sha256(json.dumps({'objects':selected,'related':related},sort_keys=True,default=str,separators=(',',':')).encode()).hexdigest()
    return {'objects':objects,'counts':{key:len(value) for key,value in related.items()},'cross_references':cross,'digest':token}


def counts(conn):
    found=dict(conn.execute('SELECT object_type,count(*) FROM history_archived_object GROUP BY object_type').fetchall())
    return {key:found.get(kind,0) for key,(kind,_) in KINDS.items()}


def apply(conn,objects,expected_digest,actor_id,reason,*,restore=False):
    """Operator-only: all-or-nothing, current administrator and exact checkpoint.

    A publication lock serializes content/grading admission. No rendering, file
    writes, task mutation or authentication creation occurs here.
    """
    objects=normalize(objects)
    if not isinstance(reason,str) or not 3<=len(reason)<=512:raise ValueError('A bounded reason is required')
    if not isinstance(expected_digest,str) or len(expected_digest)!=64:raise ValueError('Expected checkpoint required')
    batch=uuid.uuid4();operation='restore' if restore else 'archive';changed=0
    with service.grading_transaction(conn):
        from src.db.content_control import lock_lesson
        lock_lesson(conn,0)
        if not conn.execute('SELECT 1 FROM teacher WHERE id=%s AND active AND is_admin FOR SHARE',(actor_id,)).fetchone():
            raise HTTPException(403,'仅当前有效管理员可执行受控归档')
        # Lock targets deterministically. Re-read the entire checkpoint AFTER
        # locking, refusing newly linked classes/data rather than guessing scope.
        for key,(_,table) in KINDS.items():
            conn.execute(f'SELECT id FROM {table} WHERE id=ANY(%s) ORDER BY id FOR UPDATE',(objects[key],)).fetchall()
        checked=inspect(conn,objects)
        if checked['digest']!=expected_digest:raise HTTPException(409,'对象或关联已变化，未归档；请重新只读核对')
        if not restore:
            if checked['cross_references']['other_sessions_of_classes']:
                raise HTTPException(409,'班级还有未列入的课堂，请先核对归档范围')
            if conn.execute('''SELECT 1 FROM print_job j JOIN classroom_session cs ON cs.id=j.session_id
               WHERE (j.session_id=ANY(%s) OR cs.klass_id=ANY(%s))
                 AND j.state IN ('generating','queued','claimed','dispatching','spooling','uncertain') LIMIT 1''',
                 (objects['sessions'],objects['klasses'])).fetchone():
                raise HTTPException(409,'范围内有新版活跃任务，保留现场；未归档或改变任务')
        for key,(kind,_) in KINDS.items():
            for oid in objects[key]:
                active=conn.execute('SELECT 1 FROM history_archived_object WHERE object_type=%s AND object_id=%s',(kind,oid)).fetchone()
                if bool(active)==(not restore):continue
                conn.execute('''INSERT INTO history_archive_event(object_type,object_id,operation,batch_id,
                  actor_teacher_id,observed_sha256,reason) VALUES(%s,%s,%s,%s,%s,%s,%s)''',
                  (kind,oid,operation,batch,actor_id,expected_digest,reason));changed+=1
        summary=counts(conn)
    return {'operation':operation,'changed':changed,'batch_id':str(batch),'archived':summary}


def listing(conn):
    def rows(sql,fields):return [dict(zip(fields,r)) for r in conn.execute(sql)]
    return {
      'klasses':rows('''SELECT k.id,k.name,k.course_id,a.archived_at FROM history_archived_object a
         JOIN klass k ON k.id=a.object_id WHERE a.object_type='klass' ORDER BY k.id''',('id','name','course_id','archived_at')),
      'sessions':rows('''SELECT s.id,s.klass_id,s.lesson_id,a.archived_at FROM history_archived_object a
         JOIN classroom_session s ON s.id=a.object_id WHERE a.object_type='session' ORDER BY s.id''',('id','klass_id','lesson_id','archived_at')),
      'documents':rows('''SELECT d.id,d.lesson_id,a.archived_at FROM history_archived_object a
         JOIN source_document d ON d.id=a.object_id WHERE a.object_type='document' ORDER BY d.id''',('id','lesson_id','archived_at')),
      'legacy_tasks':rows('''SELECT t.id,t.session_id,t.status,t.pdf_sha256,t.pdf_bytes FROM print_task t
         JOIN classroom_session s ON s.id=t.session_id WHERE NOT siyue_session_visible(s.id) ORDER BY t.id''',('id','session_id','status','pdf_sha256','pdf_bytes')),
      'policy':'仅核查归档元信息及原任务登记；未修改答案、文件、归属或任务状态。解除归档仅通过显式受控操作，不恢复任务领取资格。',
    }
