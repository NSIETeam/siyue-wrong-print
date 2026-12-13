"""思跃打印MVP身份协议2。所有环境均校验数据库身份，无回环免认证。

启动需独立配置PG与JWT密钥、完成迁移和另行获批的账号/归属初始化。
本地隔离验证入口见 docs/PRINT_MVP_PHASE1.md；不在导入时创建账号。
"""
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field, ConfigDict

from src.api.auth import create_token, is_dev_mode, teacher_auth_guard, validate_prod_env, verify_login, LoginLimiter
from src.api.deps import install_error_handlers
from src.api.routers import catalog, printing, questions, sessions
from src.api.pdf_guard import UploadBodyLimit
from src.pdf_runtime import limits
import os
import re
from fastapi import Depends
from src.api.deps import get_conn
from contextlib import asynccontextmanager
from starlette.concurrency import run_in_threadpool


@asynccontextmanager
async def print_lifespan(app):
    from src.db.print_queue import Generator
    worker=Generator();app.state.print_generator=worker;worker.start()
    try:yield
    finally:await run_in_threadpool(worker.close)


class LoginIn(BaseModel):
    model_config=ConfigDict(extra='forbid')
    username: str=Field(min_length=1,max_length=128)
    password: str=Field(min_length=1,max_length=1024)


def create_app() -> FastAPI:
    # 生产模式（默认）：缺必填环境变量 → RuntimeError，进程拒绝启动
    validate_prod_env()
    limits()
    dev = is_dev_mode()

    app = FastAPI(
        lifespan=print_lifespan,
        title="思跃错题打印系统 API",
        version="0.3.0-identity2",
        description="课程/班级/课堂、题库审核、作答记录、错题历史与个性化 PDF 生成。"
                    "数据库教师身份、资源归属、课堂校区与设备身份隔离。新版队列尚未开放。",
        # 交互式文档/API 描述仅开发模式开放；生产关闭（不暴露接口面）
        docs_url="/docs" if dev else None,
        redoc_url="/redoc" if dev else None,
        openapi_url="/openapi.json" if dev else None,
    )
    install_error_handlers(app)
    app.state.login_limiter=LoginLimiter()
    app.add_middleware(UploadBodyLimit)

    # 04-D：教师 JWT 认证（公网部署必须配置 SIYUE_JWT_SECRET）
    app.middleware("http")(teacher_auth_guard)
    app.include_router(catalog.router)
    app.include_router(questions.router)
    app.include_router(sessions.router)
    app.include_router(printing.router)
    from src.api.routers.identity import router as identity_router
    app.include_router(identity_router)
    from src.api.routers.print_v2 import router as print_router
    app.include_router(print_router)
    from src.api.routers.admin import router as admin_router
    app.include_router(admin_router)
    from src.api.routers.materials import router as materials_router
    app.include_router(materials_router)

    @app.get("/api/health", tags=["运维"])
    def health():
        build=os.environ.get('SIYUE_BUILD_ID','')
        return {"status": "ok", "service": "siyue-api", "stage": "print-mvp-phase1",
                'build':build if re.fullmatch(r'[0-9a-f]{7,40}',build) else 'unrecorded',
                'build_evidence':'configured' if re.fullmatch(r'[0-9a-f]{7,40}',build) else 'unrecorded'}

    @app.get('/api/ready',tags=['运维'])
    def ready(conn=Depends(get_conn)):
        # Teacher authentication required. No address, paths, user data or secrets.
        try:
            conn.execute('SELECT 1')
            versions={row[0] for row in conn.execute('SELECT version FROM schema_migrations')}
            from db.migrate import verified_sources
            expected={version for version,_ in verified_sources()}
            if versions!=expected:raise HTTPException(503,'依赖尚未就绪，请核对迁移清单')
            return {'status':'ready','checks':{'database':True,'schema':True},'build':health()['build'],
                    'build_evidence':health()['build_evidence']}
        except HTTPException:raise
        except Exception:raise HTTPException(503,'依赖尚未就绪，请联系管理员核查') from None

    @app.post("/api/auth/login", tags=["认证"])
    def login(body: LoginIn,request: Request, conn=Depends(get_conn)):
        """教师登录 → JWT token（有效期 24 小时）。"""
        app.state.login_limiter.check(request.client.host if request.client else 'unknown')
        teacher = verify_login(body.username, body.password, conn)
        if not teacher:
            raise HTTPException(401, "用户名或密码错误")
        token = create_token(teacher)
        return {"ok": True, "token": token, "expires_in": 86400,
                "role": "teacher", "username": teacher["username"], "teacher_id": teacher["id"], "identity_version": 2}

    return app


app = create_app()


if __name__ == "__main__":
    import os
    import uvicorn
    uvicorn.run("src.api.main:app", host=os.environ.get("SIYUE_API_HOST", "127.0.0.1"),
                port=int(os.environ.get("SIYUE_API_PORT", "8300")), reload=False)
