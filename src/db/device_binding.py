"""Developer-only provisioning primitive. No HTTP teacher/admin management API."""
import secrets
from fastapi import HTTPException
from .identity import device_hash


def issue(conn,campus,expected_queue,name):
    if type(campus) is not int or campus<=0 or not isinstance(name,str) or not 1<=len(name.strip())<=128:
        raise ValueError('Invalid binding metadata')
    row=conn.execute('SELECT queue_id,name FROM campus WHERE id=%s AND active FOR NO KEY UPDATE',(campus,)).fetchone()
    if not row or str(row[0])!=str(expected_queue):raise HTTPException(409,'校区身份未核对')
    if conn.execute('SELECT 1 FROM print_agent WHERE campus_id=%s AND active',(campus,)).fetchone():
        raise HTTPException(409,'已有有效设备，不能自动接管或轮换')
    aid=conn.execute('INSERT INTO print_agent(campus_id,name,credential_hash,active) VALUES (%s,%s,%s,false) RETURNING id',
                     (campus,name.strip(),device_hash(secrets.token_urlsafe(40)))).fetchone()[0]
    code=secrets.token_hex(16)
    expiry=conn.execute("INSERT INTO print_enrollment(code_hash,agent_id,expires_at) VALUES (%s,%s,now()+interval '10 minutes') RETURNING expires_at",
                        (device_hash(code),aid)).fetchone()[0]
    return {'code':code,'campus_id':campus,'campus_name':row[1],'queue_id':str(row[0]),'expires_at':expiry.isoformat()}
