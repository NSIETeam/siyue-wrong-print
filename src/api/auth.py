"""Database teachers and protocol-2 device boundary; DEV_MODE never bypasses identity."""
from __future__ import annotations
import os,re,time,hmac,threading
from collections import OrderedDict,deque
import jwt
from fastapi import HTTPException,Request

JWT_ALGO='HS256'
JWT_TTL=24*3600
DEV_JWT_SECRET='dev-only-secret-do-not-use-in-prod'
# Historical names remain unusable, for explicit compatibility diagnostics only.
DEV_TEACHER_USERNAME='admin'
DEV_TEACHER_PASSWORD='dev-password'
REQUIRED_PROD_VARS=('SIYUE_PG_DSN','SIYUE_JWT_SECRET')
PUBLIC_ROUTES={('GET','/api/health'),('POST','/api/auth/login'),('POST','/api/v2/agent/enroll')}
DEVICE_ROUTES={('GET','/api/v2/agent/identity')}
DEVICE_PATTERNS=(('POST',r'/api/v2/agent/(?:claim|heartbeat)'),
                 ('GET',r'/api/v2/agent/jobs/[0-9a-fA-F-]{36}(?:/pdf)?'),
                 ('POST',r'/api/v2/agent/jobs/[0-9a-fA-F-]{36}/(?:status|resolve)'))
AGENT_ALLOWED_ROUTES=()

def is_dev_mode():
    return os.environ.get('SIYUE_ENV','production')=='development' and os.environ.get('SIYUE_DEV_MODE','').lower() in ('1','true','yes','on')

def validate_prod_env():
    requested=os.environ.get('SIYUE_DEV_MODE','').lower()
    if os.environ.get('SIYUE_ENV','production') not in ('production','development','test') or requested not in ('','0','false','no','off','1','true','yes','on'):
        raise RuntimeError('运行模式配置无效')
    if requested in ('1','true','yes','on') and not is_dev_mode():raise RuntimeError('生产/测试禁止DEV_MODE')
    for name in REQUIRED_PROD_VARS:
        value=os.environ.get(name,'')
        if not value or 'CHANGE_ME' in value or (name=='SIYUE_JWT_SECRET' and (len(value)<32 or value==DEV_JWT_SECRET)):
            raise RuntimeError('缺少有效的数据库/JWT配置，拒绝启动')

def _get_jwt_secret():
    value=os.environ.get('SIYUE_JWT_SECRET','')
    if len(value)<32 or value==DEV_JWT_SECRET or 'CHANGE_ME' in value:raise RuntimeError('JWT配置无效')
    return value

def verify_login(username,password,conn):
    from src.db.identity import verify_password
    row=conn.execute('SELECT id,username,password_hash,active,auth_version FROM teacher WHERE username=%s',(username,)).fetchone()
    encoded=row[2] if row else 'pbkdf2_sha256$600000$'+'00'*16+'$'+'00'*32
    valid=verify_password(password,encoded)
    if not row or not row[3] or not valid:return None
    return {'id':row[0],'username':row[1],'auth_version':row[4]}

class LoginLimiter:
    """Bounded per-process limits; client IP is the trusted ASGI peer, never XFF."""
    def __init__(self,limit=10,window=60,max_clients=256,global_limit=60,clock=time.monotonic):
        self.limit,self.window,self.max_clients,self.global_limit=limit,window,max_clients,global_limit
        self.clock=clock;self.clients=OrderedDict();self.global_attempts=deque();self.lock=threading.Lock()

    def check(self,client):
        now=self.clock()
        with self.lock:
            for key in list(self.clients):
                events=self.clients[key]
                while events and events[0]<=now-self.window:events.popleft()
                if not events:del self.clients[key]
            while self.global_attempts and self.global_attempts[0]<=now-self.window:self.global_attempts.popleft()
            events=self.clients.get(client,deque())
            if len(events)>=self.limit or len(self.global_attempts)>=self.global_limit:
                raise HTTPException(429,'登录尝试过于频繁，请稍后再试',headers={'Retry-After':str(max(1,int(self.window)))})
            if client not in self.clients and len(self.clients)>=self.max_clients:
                raise HTTPException(429,'登录请求暂忙，请稍后再试',headers={'Retry-After':str(max(1,int(self.window)))})
            events.append(now);self.clients[client]=events;self.global_attempts.append(now)


def create_token(teacher):
    if not isinstance(teacher,dict) or type(teacher.get('id')) is not int:raise ValueError('需要数据库教师身份')
    now=int(time.time())
    return jwt.encode({'sub':str(teacher['id']),'teacher_id':teacher['id'],'role':'teacher','identity_version':2,
                       'auth_version':teacher['auth_version'],'iat':now,'exp':now+JWT_TTL},_get_jwt_secret(),algorithm=JWT_ALGO)

def verify_token(token):
    try:
        p=jwt.decode(token,_get_jwt_secret(),algorithms=[JWT_ALGO],options={'require':['sub','teacher_id','role','identity_version','auth_version','iat','exp']})
        if (p['role']!='teacher' or p['identity_version']!=2 or type(p['teacher_id']) is not int or p['teacher_id']<=0
                or p['sub']!=str(p['teacher_id']) or type(p['auth_version']) is not int or p['auth_version']<=0
                or type(p['iat']) is not int or type(p['exp']) is not int):raise HTTPException(401,'无效教师身份')
        return p
    except jwt.InvalidTokenError:raise HTTPException(401,'登录已失效，请重新登录') from None

def _agent_route_allowed(method,path):return False

async def teacher_auth_guard(request: Request,call_next):
    from fastapi.responses import JSONResponse
    path=request.url.path
    if not path.startswith('/api/') or (request.method,path) in PUBLIC_ROUTES:return await call_next(request)
    try:
        if request.headers.get('X-Agent-Token'):raise HTTPException(401,'旧全局Agent凭据不适用于此版本')
        device=request.headers.get('X-Print-Agent-Token')
        device_route=(request.method,path) in DEVICE_ROUTES or any(request.method==m and re.fullmatch(p,path) for m,p in DEVICE_PATTERNS)
        if device:
            if not device_route:raise HTTPException(403,'设备没有教师业务权限')
            request.state.device_token=device
        else:
            if device_route:raise HTTPException(403,'此接口仅限新版设备')
            auth=request.headers.get('Authorization','')
            if not auth.startswith('Bearer '):raise HTTPException(401,'请先登录')
            request.state.teacher_claims=verify_token(auth[7:])
            if request.method=='POST' and re.fullmatch(r'/api/print-tasks/\d+/status',path):raise HTTPException(403,'教师不能回写接单端状态')
    except HTTPException as error:
        return JSONResponse({'detail':error.detail},status_code=error.status_code,headers={'Cache-Control':'no-store'})
    return await call_next(request)
