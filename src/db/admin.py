"""Narrow administration of accounts and routing metadata, never teaching data.

The administrator remains a teacher for every existing teaching/file route.
Assigning a class grants its owner read access to shared course materials only.
"""
from fastapi import HTTPException

from src.db.identity import hash_password
from src.db.service import grading_transaction


TEACHER_FIELDS = ('id', 'username', 'active', 'is_admin', 'created_at')
CLASS_FIELDS = ('id', 'course_id', 'course_code', 'name', 'active', 'owner_teacher_id',
                'owner_username', 'default_campus_id', 'campus_name')
CLASS_SELECT = '''SELECT k.id,k.course_id,c.code,k.name,k.active,k.owner_teacher_id,
                        t.username,k.default_campus_id,ca.name
                 FROM klass k JOIN course c ON c.id=k.course_id
                 LEFT JOIN teacher t ON t.id=k.owner_teacher_id
                 LEFT JOIN campus ca ON ca.id=k.default_campus_id'''


def rows(conn, query, args, fields):
    return [dict(zip(fields, row)) for row in conn.execute(query, args)]


def teachers(conn):
    return rows(conn, 'SELECT id,username,active,is_admin,created_at FROM teacher ORDER BY id', (), TEACHER_FIELDS)


def teacher(conn, teacher_id):
    result = rows(conn, 'SELECT id,username,active,is_admin,created_at FROM teacher WHERE id=%s',
                  (teacher_id,), TEACHER_FIELDS)
    if not result:
        raise HTTPException(404, '教师账号不存在')
    return result[0]


def create_teacher(conn, username, password):
    encoded = hash_password(password)
    with grading_transaction(conn):
        # No upsert: a retry must not replace an existing password or role.
        row = conn.execute('''INSERT INTO teacher(username,password_hash)
                              VALUES (%s,%s) ON CONFLICT (username) DO NOTHING RETURNING id''',
                           (username, encoded)).fetchone()
        if not row:
            raise HTTPException(409, '账号已存在，未改密码或权限')
    return teacher(conn, row[0])


def set_active(conn, teacher_id, active):
    with grading_transaction(conn):
        row = conn.execute('SELECT active,is_admin FROM teacher WHERE id=%s FOR UPDATE', (teacher_id,)).fetchone()
        if not row:
            raise HTTPException(404, '教师账号不存在')
        if row[1] and not active:
            raise HTTPException(409, '唯一管理员不能停用或降级')
        if row[0] != active:
            conn.execute('UPDATE teacher SET active=%s,auth_version=auth_version+1 WHERE id=%s', (active, teacher_id))
    return teacher(conn, teacher_id)


def reset_password(conn, teacher_id, password):
    encoded = hash_password(password)
    with grading_transaction(conn):
        row = conn.execute('UPDATE teacher SET password_hash=%s,auth_version=auth_version+1 WHERE id=%s RETURNING id',
                           (encoded, teacher_id)).fetchone()
        if not row:
            raise HTTPException(404, '教师账号不存在')
    return {'ok': True}


def campuses(conn):
    return rows(conn, 'SELECT id,code,name,queue_id,active FROM campus ORDER BY id', (),
                ('id', 'code', 'name', 'queue_id', 'active'))


def create_campus(conn, code, name):
    with grading_transaction(conn):
        row = conn.execute('INSERT INTO campus(code,name) VALUES (%s,%s) ON CONFLICT (code) DO NOTHING RETURNING id',
                           (code, name)).fetchone()
        if not row:
            raise HTTPException(409, '校区编码已存在，未覆盖原校区')
    return rows(conn, 'SELECT id,code,name,queue_id,active FROM campus WHERE id=%s', (row[0],),
                ('id', 'code', 'name', 'queue_id', 'active'))[0]


def devices(conn):
    # Only active hardware or the one current pending enrollment is meaningful.
    # No stale printer name is invented for an unbound campus.
    return rows(conn, '''SELECT a.id,c.id,c.name,c.queue_id,a.name,COALESCE(a.active,false),
        a.printer_name,a.last_seen_at,a.availability,
        CASE WHEN a.id IS NULL THEN 'unbound'
             WHEN NOT a.active THEN 'binding_pending'
             WHEN a.last_seen_at IS NULL OR a.last_seen_at<now()-interval '45 seconds' THEN 'offline'
             WHEN a.availability='paused' THEN 'paused'
             WHEN a.availability='attention' THEN 'attention'
             ELSE 'online' END,
        a.expires_at
        FROM campus c LEFT JOIN LATERAL (
          SELECT pa.*,e.expires_at FROM print_agent pa LEFT JOIN LATERAL (
            SELECT expires_at FROM print_enrollment pe WHERE pe.agent_id=pa.id
              AND pe.used_at IS NULL AND pe.expires_at>now() ORDER BY pe.expires_at DESC LIMIT 1
          ) e ON true
          WHERE pa.campus_id=c.id AND (pa.active OR e.expires_at IS NOT NULL)
          ORDER BY pa.active DESC,pa.created_at DESC LIMIT 1
        ) a ON true ORDER BY c.id''', (),
        ('id', 'campus_id', 'campus_name', 'queue_id', 'name', 'active', 'printer_name',
         'last_seen_at', 'availability', 'state', 'binding_expires_at'))


def issue_binding(conn, campus_id, expected_queue, name):
    from src.db.device_binding import issue
    with grading_transaction(conn):
        row = conn.execute('SELECT queue_id FROM campus WHERE id=%s AND active FOR NO KEY UPDATE',
                           (campus_id,)).fetchone()
        if not row or str(row[0]) != str(expected_queue):
            raise HTTPException(409, '校区身份未核对')
        if conn.execute('SELECT 1 FROM print_agent WHERE campus_id=%s AND active', (campus_id,)).fetchone():
            raise HTTPException(409, '已有有效设备，不能自动接管或轮换')
        if conn.execute('''SELECT 1 FROM print_enrollment e JOIN print_agent a ON a.id=e.agent_id
             WHERE a.campus_id=%s AND e.used_at IS NULL AND e.expires_at>now()''', (campus_id,)).fetchone():
            raise HTTPException(409, '已有未过期绑定码，请使用原绑定码或等待过期；未创建第二台设备')
        return issue(conn, campus_id, expected_queue, name)


def klasses(conn):
    return rows(conn, CLASS_SELECT + ' WHERE siyue_klass_visible(k.id) ORDER BY k.id', (), CLASS_FIELDS)


def klass(conn, klass_id):
    result = rows(conn, CLASS_SELECT + ' WHERE k.id=%s AND siyue_klass_visible(k.id)', (klass_id,), CLASS_FIELDS)
    if not result:
        raise HTTPException(404, '班级不存在')
    return result[0]


def _class_references(conn, course_id, owner, campus):
    if not conn.execute('SELECT 1 FROM course WHERE id=%s', (course_id,)).fetchone():
        raise HTTPException(409, '课程不存在')
    if not conn.execute('SELECT 1 FROM teacher WHERE id=%s AND active FOR SHARE', (owner,)).fetchone():
        raise HTTPException(409, '请选择有效教师')
    if not conn.execute('SELECT 1 FROM campus WHERE id=%s AND active FOR SHARE', (campus,)).fetchone():
        raise HTTPException(409, '请选择有效校区')


def _grant_material_read(conn, owner, course_id):
    conn.execute('''INSERT INTO teacher_course(teacher_id,course_id,can_manage) VALUES (%s,%s,false)
                    ON CONFLICT (teacher_id,course_id) DO NOTHING''', (owner, course_id))


def create_klass(conn, course_id, name, owner, campus):
    with grading_transaction(conn):
        _class_references(conn, course_id, owner, campus)
        row = conn.execute('''INSERT INTO klass(course_id,name,owner_teacher_id,default_campus_id)
             VALUES (%s,%s,%s,%s) ON CONFLICT (course_id,name) DO NOTHING RETURNING id''',
             (course_id, name, owner, campus)).fetchone()
        if not row:
            row = conn.execute('''SELECT id FROM klass WHERE course_id=%s AND name=%s AND siyue_klass_visible(id)
                  AND owner_teacher_id=%s AND default_campus_id=%s FOR SHARE''',
                  (course_id, name, owner, campus)).fetchone()
            if not row:
                raise HTTPException(409, '同名班级已存在，未改变其教师或校区')
        _grant_material_read(conn, owner, course_id)
    return klass(conn, row[0])


def update_klass(conn, klass_id, changes):
    with grading_transaction(conn):
        row = conn.execute('SELECT course_id,owner_teacher_id,default_campus_id,name FROM klass WHERE id=%s AND siyue_klass_visible(id) FOR UPDATE',
                           (klass_id,)).fetchone()
        if not row:
            raise HTTPException(404, '班级不存在')
        owner = changes.get('owner_teacher_id', row[1])
        campus = changes.get('default_campus_id', row[2])
        if row[2] is not None and campus != row[2]:
            raise HTTPException(409, '班级校区创建后固定，不能更换；旧任务目的地保持原状')
        # Explicit mappings may be supplied separately, never guessed from admin.
        if owner is not None:
            if not conn.execute('SELECT 1 FROM teacher WHERE id=%s AND active FOR SHARE', (owner,)).fetchone():
                raise HTTPException(409, '请选择有效教师')
        if campus is not None:
            if not conn.execute('SELECT 1 FROM campus WHERE id=%s AND active FOR SHARE', (campus,)).fetchone():
                raise HTTPException(409, '请选择有效校区')
        conn.execute('''UPDATE klass SET name=%s,owner_teacher_id=%s,default_campus_id=%s,updated_at=now()
                        WHERE id=%s''', (changes.get('name', row[3]), owner, campus, klass_id))
        if owner is not None:
            _grant_material_read(conn, owner, row[0])
    return klass(conn, klass_id)


def unmapped(conn):
    from src.db.history_archive import counts
    return {
        'archived':counts(conn),
        'klasses': rows(conn, '''SELECT id,course_id,name,owner_teacher_id,default_campus_id FROM klass
                   WHERE (owner_teacher_id IS NULL OR default_campus_id IS NULL) AND siyue_klass_visible(id) ORDER BY id''', (),
                   ('id', 'course_id', 'name', 'owner_teacher_id', 'default_campus_id')),
        'sessions': rows(conn, '''SELECT s.id,s.klass_id,s.campus_id,k.default_campus_id,
                 CASE WHEN s.campus_id IS NULL THEN 'missing_campus' ELSE 'campus_conflict' END
                 FROM classroom_session s JOIN klass k ON k.id=s.klass_id
                 WHERE (s.campus_id IS NULL OR k.default_campus_id IS NULL OR s.campus_id<>k.default_campus_id) AND siyue_session_visible(s.id)
                 ORDER BY s.id''', (), ('id', 'klass_id', 'campus_id', 'class_campus_id', 'reason')),
        'documents': rows(conn, "SELECT id,lesson_id FROM source_document WHERE owner_teacher_id IS NULL AND NOT EXISTS(SELECT 1 FROM history_archived_object a WHERE a.object_type='document' AND a.object_id=source_document.id) ORDER BY id",
                          (), ('id', 'lesson_id')),
        'legacy_tasks': {'owner_missing': conn.execute('SELECT count(*) FROM print_task WHERE owner_teacher_id IS NULL').fetchone()[0]},
        'policy': '仅列待映射元信息。班级设置不改历史课堂、答案、文件或任务；课堂及资料映射需另行明确确认。',
    }
