"""Teacher-only v2 jobs/files and campus-bound device protocol. No legacy queue."""
import uuid
import json
import secrets
from typing import Annotated, Literal
from fastapi import APIRouter,Depends,HTTPException,Path,Query,Request
from fastapi.responses import Response
from pydantic import BaseModel,ConfigDict,Field
from src.api.deps import get_conn,ALLOWED_ROOTS
from src.db import print_queue as queue
from src.pdf_runtime import bounded_request

router=APIRouter(prefix='/api/v2',tags=['校区打印'])
Id=Annotated[int,Field(strict=True,gt=0,le=9223372036854775807)]
Sid=Annotated[int,Path(gt=0,le=9223372036854775807)]


class Selection(BaseModel):
    model_config=ConfigDict(extra='forbid')
    student_ids:list[Id]=Field(min_length=1,max_length=100)


class Submit(Selection):
    request_key:uuid.UUID
    campus_id:Id
    copies:int=Field(default=1,strict=True,ge=1,le=10)
    confirmation:str=Field(pattern='^[0-9a-f]{64}$')


class Download(BaseModel):
    model_config=ConfigDict(extra='forbid')
    confirmation:str=Field(pattern='^[0-9a-f]{64}$')


class Receipt(BaseModel):
    model_config=ConfigDict(extra='forbid')
    queue_id:uuid.UUID
    pdf_sha256:str=Field(pattern='^[0-9a-f]{64}$')
    pdf_bytes:int=Field(strict=True,gt=0)
    state:Literal['dispatching','spooling','submitted','uncertain','failed']
    not_executed:bool=False
    execution_key:uuid.UUID|None=None
    evidence:dict|None=None


class Resolution(BaseModel):
    model_config=ConfigDict(extra='forbid')
    queue_id:uuid.UUID
    pdf_sha256:str=Field(pattern='^[0-9a-f]{64}$')
    pdf_bytes:int=Field(strict=True,gt=0)
    execution_key:uuid.UUID
    conclusion:Literal['confirmed_output','closed_without_reprint']
    source:Literal['onsite_operator']
    operator:str=Field(min_length=1,max_length=80)
    note:str=Field(min_length=3,max_length=512)
    spooler_check:Literal['terminal','missing_checked']


class Enrollment(BaseModel):
    model_config=ConfigDict(extra='forbid')
    code:str=Field(pattern='^[0-9a-f]{32}$')


from src.api.auth import LoginLimiter
enrollment_limiter=LoginLimiter(limit=6,global_limit=30)


@router.post('/agent/enroll')
def enroll(body:Enrollment,request:Request):
    # Possession of a developer-issued one-use code is the only public exception.
    enrollment_limiter.check(request.client.host if request.client else 'unknown')
    from src.db.connection import connect
    from src.db.identity import device_hash
    with connect() as conn:
        row=conn.execute('''SELECT e.agent_id,a.campus_id,c.queue_id,c.name FROM print_enrollment e
          JOIN print_agent a ON a.id=e.agent_id JOIN campus c ON c.id=a.campus_id
          WHERE e.code_hash=%s AND e.used_at IS NULL AND e.expires_at>now() AND c.active AND NOT a.active
          FOR UPDATE OF e,a,c''',(device_hash(body.code),)).fetchone()
        if not row:raise HTTPException(401,'绑定码无效、已用或过期，请联系开发者重新签发')
        if conn.execute('SELECT 1 FROM print_agent WHERE campus_id=%s AND active',(row[1],)).fetchone():
            raise HTTPException(409,'该校区已有接单设备，不能自动接管')
        secret=secrets.token_urlsafe(40)
        conn.execute('UPDATE print_agent SET credential_hash=%s,active=true WHERE id=%s',(device_hash(secret),row[0]))
        conn.execute('UPDATE print_enrollment SET used_at=now() WHERE code_hash=%s',(device_hash(body.code),))
    return Response(json.dumps({'credential':str(row[0])+'.'+secret,'id':str(row[0]),'campus_id':row[1],
       'campus_name':row[3],'queue_id':str(row[2]),'protocol_version':2}),media_type='application/json',headers={'Cache-Control':'no-store'})


class Heartbeat(BaseModel):
    model_config=ConfigDict(extra='forbid')
    availability:Literal['ready','paused','attention']='ready'


def owned(conn,tid,job):
    row=conn.execute('''SELECT j.id,j.seq,j.campus_id,j.state,j.snapshot,j.pdf_path,j.pdf_sha256,j.pdf_bytes,j.pages,j.failure_code,j.page_manifest,c.name,c.queue_id,j.agent_id
       ,j.updated_at,j.created_at,j.resolution,j.session_id,k.name FROM print_job j JOIN classroom_session cs ON cs.id=j.session_id JOIN klass k ON k.id=cs.klass_id JOIN campus c ON c.id=j.campus_id
       WHERE j.id=%s AND j.owner_teacher_id=%s AND k.owner_teacher_id=%s AND siyue_session_visible(cs.id)''',(job,tid,tid)).fetchone()
    if not row:raise HTTPException(404,'任务不存在或无权限')
    students=(row[4] or {}).get('selected_ids',[])
    count=conn.execute('SELECT count(*) FROM student s JOIN klass k ON k.id=s.klass_id WHERE s.id=ANY(%s) AND k.owner_teacher_id=%s AND siyue_klass_visible(k.id)',(students,tid)).fetchone()[0]
    if count!=len(students):raise HTTPException(404,'任务关联对象无访问权限')
    return row


def output(conn,row):
    ahead=conn.execute('SELECT count(*) FROM print_job WHERE campus_id=%s AND seq<%s AND state=ANY(%s)',(row[2],row[1],list(queue.ACTIVE))).fetchone()[0]
    device=conn.execute("SELECT CASE WHEN last_seen_at IS NULL OR last_seen_at<now()-interval '45 seconds' THEN 'offline' ELSE availability END FROM print_agent WHERE campus_id=%s AND active",(row[2],)).fetchone()
    data=row[4] or {}
    failure_stage,failure_message=queue.failure_info(row[9])
    return {'protocol_version':2,'session_id':row[17],'klass_name':row[18],
            'lesson_no':data.get('lesson_no'),'lesson_title':data.get('lesson_title'),
            'selected_student_count':len(data.get('selected_ids',[])),
            'output_student_count':len(data.get('students',[])),
            'failure_stage':failure_stage,'failure_message':failure_message,
            'id':str(row[0]),'number':row[1],'campus_id':row[2],'campus_name':data.get('campus_name',row[11]),'queue_id':str(row[12]),
            'state':row[3],'student_count':len(data.get('students',[])),'student_ids':data.get('selected_ids',[]),
            'copies':data.get('copies',1),'pages':row[8],'sheets':row[8]//2 if row[8] else None,
            'ahead':ahead if row[3] in queue.ACTIVE else None,'rank':ahead+1 if row[3] in queue.ACTIVE else None,
            'device':device[0] if device else 'offline','failure_code':row[9],
            'pdf_sha256':row[6],'pdf_bytes':row[7],'parameters':queue.PARAMETERS,
            'page_manifest':row[10] or [],'updated_at':row[14].isoformat(),'created_at':row[15].isoformat(),
            'pdf_page_limit':data.get('page_limit',200),
            'resolution':({'conclusion':row[16]['conclusion'],'at':row[16]['at']} if row[16] else None)}


@router.post('/sessions/{session_id}/print-confirmation')
def prepare(session_id:Sid,body:Selection,request:Request,conn=Depends(get_conn)):
    try:
        data=queue.snapshot(conn,request.state.teacher['id'],session_id,body.student_ids)
        conn.commit()
        with bounded_request():queue.verify_current_technical(data,ALLOWED_ROOTS)
        return queue.confirmation(data)
    finally:conn.rollback()


@router.post('/sessions/{session_id}/print-jobs',status_code=202)
def create(session_id:Sid,body:Submit,request:Request,conn=Depends(get_conn)):
    if not hasattr(request.app.state,'print_generator'):raise HTTPException(503,'生成服务未启动，未接收新任务')
    job=queue.submit(conn,request.state.teacher['id'],session_id,body)
    request.app.state.print_generator.wake.set()
    return output(conn,owned(conn,request.state.teacher['id'],job))


@router.get('/print-jobs')
def jobs(request:Request,session_id:int|None=Query(None,gt=0,le=9223372036854775807),after:int=Query(0,ge=0,le=9223372036854775807),order:Literal['asc','desc']=Query('asc'),conn=Depends(get_conn)):
    if after<0 or (session_id is not None and session_id<=0):raise HTTPException(422,'查询ID无效')
    # Preserve the original ascending cursor contract. UI clients explicitly
    # choose newest-first; all SQL fragments below are fixed enum branches.
    if order == 'desc':
        rows=conn.execute('SELECT id,seq FROM print_job WHERE owner_teacher_id=%s AND (%s::bigint IS NULL OR session_id=%s) AND (%s=0 OR seq<%s) ORDER BY seq DESC LIMIT 101',(request.state.teacher['id'],session_id,session_id,after,after)).fetchall()
    else:
        rows=conn.execute('SELECT id,seq FROM print_job WHERE owner_teacher_id=%s AND (%s::bigint IS NULL OR session_id=%s) AND seq>%s ORDER BY seq LIMIT 101',(request.state.teacher['id'],session_id,session_id,after)).fetchall()
    result=[]
    for jid,_ in rows[:100]:
        try:result.append(output(conn,owned(conn,request.state.teacher['id'],jid)))
        except HTTPException as e:
            if e.status_code!=404:raise
    return {'items':result,'next':rows[99][1] if len(rows)>100 else None}


@router.get('/print-jobs/{job_id}')
def detail(job_id:uuid.UUID,request:Request,conn=Depends(get_conn)):
    return output(conn,owned(conn,request.state.teacher['id'],job_id))


@router.post('/sessions/{session_id}/students/{student_id}/pdf')
def download(session_id:Sid,student_id:Sid,body:Download,request:Request,conn=Depends(get_conn)):
    try:
        data=queue.snapshot(conn,request.state.teacher['id'],session_id,[student_id]);conn.commit()
        if queue.digest(data)!=body.confirmation:raise HTTPException(409,'内容已变化，请重新核对下载')
        if not data['students']:raise HTTPException(409,'该学生没有错题，未生成空PDF')
        with bounded_request():fid,_,_=queue.personal(conn,data,data['students'][0],ALLOWED_ROOTS)
        return {'file_id':fid,'url':f'/api/v2/print-files/{fid}/pdf'}
    except BaseException:conn.rollback();raise


@router.get('/print-files/{file_id}/pdf')
def file_pdf(file_id:uuid.UUID,request:Request,conn=Depends(get_conn)):
    row=conn.execute('''SELECT f.file_path,f.sha256,f.bytes,f.pages FROM print_file f JOIN student s ON s.id=f.student_id JOIN klass k ON k.id=s.klass_id
     JOIN classroom_session cs ON cs.id=f.session_id JOIN klass sk ON sk.id=cs.klass_id WHERE f.id=%s AND f.owner_teacher_id=%s AND k.owner_teacher_id=%s AND sk.owner_teacher_id=%s AND siyue_session_visible(cs.id) AND siyue_klass_visible(k.id)''',(file_id,request.state.teacher['id'],request.state.teacher['id'],request.state.teacher['id'])).fetchone()
    if not row:raise HTTPException(404,'文件不存在或无权限')
    with bounded_request():raw=queue.checked_bytes(*row,ALLOWED_ROOTS)
    return pdf_response(raw,'student.pdf')


def pdf_response(raw,name):
    return Response(raw,media_type='application/pdf',headers={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff','Content-Disposition':f'inline; filename="{name}"'})


def device_job(conn,device,jid,lock=False):
    row=conn.execute('SELECT id,state,pdf_path,pdf_sha256,pdf_bytes,pages,execution_key,execution,resolution,created_at FROM print_job WHERE id=%s AND agent_id=%s AND campus_id=%s AND protocol_version=2'+(' FOR UPDATE' if lock else ''),(jid,device['id'],device['campus_id'])).fetchone()
    if not row:raise HTTPException(404,'设备无权访问此任务')
    return row


def device_output(row,device,reconcile=True):
    return {'id':str(row[0]),'queue_id':device['queue_id'],'protocol_version':2,'state':row[1],
            'pdf_sha256':row[3],'pdf_bytes':row[4],'pages':row[5],'parameters':queue.PARAMETERS,
            'pdf_url':f'/api/v2/agent/jobs/{row[0]}/pdf','reconcile_only':reconcile,
            'execution_key':str(row[6]) if row[6] else None,'execution':row[7], 'resolution':row[8], 'created_at':row[9].isoformat()}


@router.post('/agent/heartbeat')
def heartbeat(body:Heartbeat,request:Request,conn=Depends(get_conn)):
    device=request.state.device
    conn.execute('UPDATE print_agent SET last_seen_at=now(),availability=%s WHERE id=%s',(body.availability,device['id']));conn.commit()
    return {'ok':True}


@router.post('/agent/claim')
def claim(request:Request,conn=Depends(get_conn)):
    d=request.state.device
    conn.execute('SELECT id FROM campus WHERE id=%s FOR NO KEY UPDATE',(d['campus_id'],))
    availability=conn.execute('UPDATE print_agent SET last_seen_at=now() WHERE id=%s RETURNING availability',(d['id'],)).fetchone()[0]
    row=conn.execute('SELECT id,state,agent_id FROM print_job WHERE campus_id=%s AND state=ANY(%s) ORDER BY seq LIMIT 1 FOR UPDATE',(d['campus_id'],list(queue.ACTIVE))).fetchone()
    if not row or availability!='ready':conn.commit();return {'job':None,'reason':'empty' if not row else 'paused'}
    if row[1]=='generating':conn.commit();return {'job':None,'reason':'head_generating'}
    first=row[1]=='queued'
    if first:conn.execute("UPDATE print_job SET state='claimed',agent_id=%s,updated_at=now() WHERE id=%s",(d['id'],row[0]))
    elif str(row[2])!=d['id']:conn.commit();return {'job':None,'reason':'manual_check_required'}
    conn.commit();return {'job':device_output(device_job(conn,d,row[0]),d,reconcile=not first)}


@router.get('/agent/jobs/{job_id}')
def agent_detail(job_id:uuid.UUID,request:Request,conn=Depends(get_conn)):
    return device_output(device_job(conn,request.state.device,job_id),request.state.device)


@router.get('/agent/jobs/{job_id}/pdf')
def agent_pdf(job_id:uuid.UUID,request:Request,conn=Depends(get_conn)):
    row=device_job(conn,request.state.device,job_id)
    with bounded_request():raw=queue.checked_bytes(*row[2:6],ALLOWED_ROOTS)
    return pdf_response(raw,'job.pdf')


@router.post('/agent/jobs/{job_id}/status')
def receipt(job_id:uuid.UUID,body:Receipt,request:Request,conn=Depends(get_conn)):
    d=request.state.device
    row=device_job(conn,d,job_id,lock=True)
    if str(body.queue_id)!=d['queue_id'] or body.pdf_sha256!=row[3] or body.pdf_bytes!=row[4]:raise HTTPException(409,'任务来源或文件登记矛盾，停止自动处置')
    key=str(body.execution_key) if body.execution_key else None
    if row[6] and key!=str(row[6]):raise HTTPException(409,'执行身份冲突，保留现场')
    if body.state in ('dispatching','spooling','submitted','uncertain') and not key:raise HTTPException(422,'缺少持久执行标识')
    evidence=body.evidence
    if evidence is not None:validate_evidence(evidence,body.state)
    if body.state in ('spooling','submitted'):
        validate_evidence(evidence,body.state)
        previous=row[7]
        if previous and any(previous.get(k)!=evidence.get(k) for k in ('job_id','document','printer','user','machine')):
            raise HTTPException(409,'Windows作业关联冲突，未改变原记录')
    if row[1]==body.state:
        if key and not row[6]:raise HTTPException(409,'执行标识尚未登记')
        conn.commit();return {'state':row[1],'transition_applied':False}
    allowed={("claimed","dispatching"),("dispatching","spooling"),("spooling","submitted"),
             ("dispatching","uncertain"),("claimed","uncertain"),("spooling","uncertain")}
    if (row[1],body.state) not in allowed and not (row[1]=='claimed' and body.state=='failed' and body.not_executed):
        raise HTTPException(409,'状态不允许自动恢复或重打，请人工核查')
    conn.execute('UPDATE print_job SET state=%s,execution_key=COALESCE(execution_key,%s),execution=COALESCE(%s::jsonb,execution),updated_at=now() WHERE id=%s',
                 (body.state,key,json.dumps(evidence) if evidence else None,job_id))
    conn.execute('INSERT INTO print_job_event(job_id,agent_id,kind,evidence) VALUES (%s,%s,%s,%s::jsonb)',
                 (job_id,d['id'],body.state,json.dumps({'execution_key':key,'evidence':evidence,'not_executed':body.not_executed})))
    conn.commit()
    return {'state':body.state,'transition_applied':True}


def validate_evidence(e,state):
    if not isinstance(e,dict) or len(json.dumps(e))>4096:raise HTTPException(422,'缺少有界Windows作业证据')
    required={'job_id','document','printer','user','machine','terminal'}
    if set(e)!=required or type(e['job_id']) is not int or not 0<e['job_id']<=4294967295:
        raise HTTPException(422,'Windows作业证据格式错误')
    if any(not isinstance(e[k],str) or not 1<=len(e[k])<=256 for k in ('document','printer','user','machine')):
        raise HTTPException(422,'Windows作业关联字段无效')
    if not e['document'].startswith('SiyueV2-') or e['terminal'] not in ('none','printed','complete'):
        raise HTTPException(422,'Windows作业证据无效')
    if state=='submitted' and e['terminal']=='none':raise HTTPException(409,'尚无原作业终态，不能放行后续任务')


@router.post('/agent/jobs/{job_id}/resolve')
def resolve(job_id:uuid.UUID,body:Resolution,request:Request,conn=Depends(get_conn)):
    d=request.state.device;row=device_job(conn,d,job_id,lock=True)
    never_dispatched=row[1]=='claimed' and row[6] is None and body.conclusion=='closed_without_reprint'
    if (str(body.queue_id)!=d['queue_id'] or body.pdf_sha256!=row[3] or body.pdf_bytes!=row[4]
         or not never_dispatched and str(body.execution_key)!=str(row[6])):raise HTTPException(409,'身份或文件矛盾，未解除阻塞')
    value=body.model_dump(mode='json');value.pop('queue_id');value.pop('pdf_sha256');value.pop('pdf_bytes')
    if row[1]=='resolved':
        old=dict(row[8]);old.pop('at');old.pop('agent_id')
        if old!=value:raise HTTPException(409,'已有人工作出不同结论，保留原记录')
        conn.commit();return {'state':'resolved','transition_applied':False,'resolution':row[8]}
    if row[1] not in ('uncertain','dispatching','spooling') and not never_dispatched:raise HTTPException(409,'此状态不允许人工收尾')
    value['agent_id']=d['id'];value['at']=conn.execute('SELECT now()').fetchone()[0].isoformat()
    conn.execute("UPDATE print_job SET state='resolved',resolution=%s::jsonb,execution_key=COALESCE(execution_key,%s),updated_at=now() WHERE id=%s",(json.dumps(value),body.execution_key,job_id))
    conn.execute("INSERT INTO print_job_event(job_id,agent_id,kind,evidence) VALUES (%s,%s,'resolved',%s::jsonb)",(job_id,d['id'],json.dumps(value)));conn.commit()
    return {'state':'resolved','transition_applied':True,'resolution':value}
