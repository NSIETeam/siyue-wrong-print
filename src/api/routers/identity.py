"""Current DB identity and active campuses. Management uses a separate guard."""
from fastapi import APIRouter, Depends, HTTPException, Request
from src.api.deps import get_conn, authorize_resources, validate_identifiers
from src.api.schemas import SessionCampusUpdate, SessionOut
from src.db import service

router = APIRouter(prefix='/api', dependencies=[Depends(validate_identifiers)])


@router.get('/v2/me')
def me(request: Request, conn=Depends(get_conn)):
    return {**request.state.teacher, 'role': 'teacher', 'identity_version': 2}


@router.get('/v2/agent/identity')
def agent_identity(request: Request, conn=Depends(get_conn)):
    return {**request.state.device,'protocol_revision':3}


@router.get('/campuses')
def campuses(conn=Depends(get_conn)):
    return [dict(zip(('id','code','name'), row)) for row in
            conn.execute('SELECT id,code,name FROM campus WHERE active ORDER BY id')]


@router.patch('/sessions/{session_id}/campus', response_model=SessionOut,
              dependencies=[Depends(authorize_resources)])
def change_campus(session_id: int, body: SessionCampusUpdate, conn=Depends(get_conn)):
    # Compatibility endpoint: only a no-op is allowed. It must never repair an
    # unverified legacy relationship or move old task destinations implicitly.
    with service.grading_transaction(conn):
        service.lock_grading_session(conn,session_id)
        row=conn.execute('''SELECT id,klass_id,lesson_id,session_date,status,campus_id
                            FROM classroom_session WHERE id=%s''',(session_id,)).fetchone()
        if body.campus_id!=row[5]:
            raise HTTPException(409,'课堂继承班级固定校区，不能单独修改；历史冲突需教务核对')
    return dict(zip(('id','klass_id','lesson_id','session_date','status','campus_id'),row))
