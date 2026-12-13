"""Explicit operator initialization, never imported as a startup seed.

The API cannot grant administrator status. Repeated initialization preserves
existing credentials and never promotes a pre-existing ordinary teacher.
"""
import secrets
from src.db.identity import hash_password

INITIAL_CAMPUSES = (('gd', '岗顶'), ('yy', '亚运城'), ('wb', '万博'), ('zh', '中华'))


def _username(value):
    if not isinstance(value, str) or not value.strip() or value != value.strip() or len(value) > 128:
        raise ValueError('账号名称须为1—128字符且无首尾空白')
    return value


def bootstrap_admin(conn, username, password):
    """Caller owns transaction and explicit target DB verification."""
    _username(username)
    conn.execute('SELECT pg_advisory_xact_lock(1397312839,8)')
    existing = conn.execute('SELECT id,username FROM teacher WHERE is_admin').fetchone()
    if existing:
        if existing[1] != username:
            raise ValueError('已存在唯一管理员，不自动更换或新增管理员')
        return {'id': existing[0], 'username': existing[1], 'created': False}
    if conn.execute('SELECT 1 FROM teacher WHERE username=%s', (username,)).fetchone():
        raise ValueError('该账号已存在，不自动提权；请核对初始化对象')
    identifier = conn.execute('INSERT INTO teacher(username,password_hash,is_admin) VALUES (%s,%s,true) RETURNING id',
                              (username, hash_password(password))).fetchone()[0]
    return {'id': identifier, 'username': username, 'created': True}


def initialize_campuses(conn):
    """Only explicit first-use records; no name-based merge or legacy mapping."""
    conn.execute('SELECT pg_advisory_xact_lock(1397312839,9)')
    result = []
    for code, name in INITIAL_CAMPUSES:
        row = conn.execute('SELECT id,name,active FROM campus WHERE code=%s', (code,)).fetchone()
        if row:
            if row[1] != name:
                raise ValueError('校区编码与已有记录冲突，需先核对；未改名或合并')
            result.append(row[0]); continue
        if conn.execute('SELECT 1 FROM campus WHERE name=%s', (name,)).fetchone():
            raise ValueError('存在其他编码的同名校区，需明确核对；未自动合并')
        result.append(conn.execute('INSERT INTO campus(code,name) VALUES (%s,%s) RETURNING id', (code, name)).fetchone()[0])
    return result


def seed_development(conn):
    """Synthetic 1+15 and owned demo classes; call only in a verified private DB.

    Passwords are returned only for newly created accounts and must be written
    to a protected local file, not logs. Repeated execution changes no password.
    """
    conn.execute('SELECT pg_advisory_xact_lock(1397312839,10)')
    accounts = []
    password = secrets.token_urlsafe(20)
    admin = bootstrap_admin(conn, 'synthetic_admin', password)
    accounts.append({**admin, 'is_admin': True, **({'password': password} if admin['created'] else {})})
    for number in range(1,16):
        username = f'synthetic_teacher{number:02d}'
        row = conn.execute('SELECT id,is_admin FROM teacher WHERE username=%s', (username,)).fetchone()
        if row:
            if row[1]:raise ValueError('合成教师名称已用于管理员，拒绝改动')
            account = {'id': row[0], 'username': username, 'created': False}
        else:
            password = secrets.token_urlsafe(20)
            identifier = conn.execute('INSERT INTO teacher(username,password_hash) VALUES (%s,%s) RETURNING id',
                                       (username,hash_password(password))).fetchone()[0]
            account = {'id': identifier, 'username': username, 'password': password, 'created': True}
        accounts.append({**account,'is_admin': False})
    campuses = initialize_campuses(conn)
    course = conn.execute("INSERT INTO course(code,grade,term,track) VALUES ('synthetic-admin-demo','合成年级','开发联调','合成班型') ON CONFLICT(code) DO NOTHING RETURNING id").fetchone()
    course = course[0] if course else conn.execute("SELECT id FROM course WHERE code='synthetic-admin-demo'").fetchone()[0]
    for number,account in enumerate(accounts):
        conn.execute('INSERT INTO teacher_course(teacher_id,course_id,can_manage) VALUES (%s,%s,true) ON CONFLICT DO NOTHING',(account['id'],course))
        name = '合成管理员自授班' if number == 0 else f'合成教师{number:02d}班'
        row = conn.execute('SELECT id,owner_teacher_id,default_campus_id FROM klass WHERE course_id=%s AND name=%s',(course,name)).fetchone()
        campus = campuses[number % len(campuses)]
        if row:
            if row[1:] != (account['id'],campus):raise ValueError('合成班级与已有归属冲突，未覆盖')
            kid=row[0]
        else:
            kid=conn.execute('INSERT INTO klass(course_id,name,owner_teacher_id,default_campus_id) VALUES (%s,%s,%s,%s) RETURNING id',(course,name,account['id'],campus)).fetchone()[0]
        account['klass_id']=kid;account['campus_id']=campus
    return accounts
