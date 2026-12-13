"""统一异常处理、数据库身份依赖与受控文件访问；不按来源或DEV_MODE绕过。"""
from __future__ import annotations

import re
from pathlib import Path

import psycopg
import psycopg.errors
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.exceptions import RequestValidationError

from src.config import PROJECT_ROOT, DATA_DIR
from src.db.connection import connect
from src.db.service import AnswerValidationError
from src.db.validate import LessonMismatchError, SessionConsistencyError
from src.content_files import ContentError
from src.pdf_runtime import PdfResourceError

# 受控文件访问白名单：仅允许读取项目内数据/实验目录（路径必须来自数据库记录）
ALLOWED_ROOTS = [DATA_DIR.resolve(), (PROJECT_ROOT / "stage01").resolve()]

# 仅为旧导入者保留拒绝函数；主应用不注册它，不再提供全局Token回写。
AGENT_STATUS_PATTERN = re.compile(r"^/api/print-tasks/\d+/status$")


def get_conn(request: Request):
    """每请求一个数据库连接（读 SIYUE_PG_DSN 环境变量）。"""
    conn = connect()
    try:
        conn.execute("SET statement_timeout='15000ms'")
        conn.commit()
        from src.api.ownership import authenticate_database_identity
        authenticate_database_identity(request, conn)
        yield conn
    finally:
        conn.close()


def validate_identifiers(request: Request):
    for key,value in request.path_params.items():
        if key.endswith('_id') and (not re.fullmatch(r'[0-9]{1,19}',str(value)) or not 0<int(value)<=9223372036854775807):
            raise HTTPException(422,'对象ID必须为有效正整数')
    for key in ('course_id','lesson_id','klass_id','student_id','session_id'):
        values=request.query_params.getlist(key)
        if values and (len(values)!=1 or not re.fullmatch(r'[0-9]{1,19}',values[0]) or not 0<int(values[0])<=9223372036854775807):
            raise HTTPException(422,'查询ID必须为唯一的有效正整数')


async def agent_token_guard(request: Request, call_next):
    """退役接口始终拒绝；兼容旧函数导入，不接受任何旧凭据。"""
    if request.method != "POST" or not AGENT_STATUS_PATTERN.match(request.url.path):
        return await call_next(request)
    return JSONResponse(status_code=401, content={"detail": "旧全局打印协议已停用", "type": "AgentTokenError"})


def safe_file_response(path: str, media_type: str = "application/pdf",
                       content_disposition_type: str = "attachment") -> FileResponse:
    """受控文件响应：路径须位于白名单目录内且文件存在（防任意路径读取）。

    content_disposition_type：默认 attachment（下载）；预览内嵌场景显式传 "inline"。
    """
    p = Path(path).resolve()
    if not any(p.is_relative_to(Path(r).resolve()) for r in ALLOWED_ROOTS):
        raise HTTPException(403, "拒绝访问白名单之外的路径")
    if not p.is_file():
        raise HTTPException(404, "文件不存在（可能已被清理）")
    return FileResponse(str(p), media_type=media_type, filename=p.name,
                        content_disposition_type=content_disposition_type,
                        headers={"Cache-Control":"no-store","X-Content-Type-Options":"nosniff"})


def install_error_handlers(app: FastAPI) -> None:
    """统一异常 → HTTP 状态码（不泄露数据库密码/密钥/本地敏感路径）。"""

    @app.exception_handler(PdfResourceError)
    async def _pdf_resource(request: Request,exc: PdfResourceError):
        return JSONResponse(status_code=exc.status,content={'detail':str(exc),'type':'PdfResourceError'},headers={'Retry-After':'5'} if exc.status==503 else None)

    @app.exception_handler(LessonMismatchError)
    @app.exception_handler(SessionConsistencyError)
    @app.exception_handler(AnswerValidationError)
    @app.exception_handler(ContentError)
    async def _business_conflict(request: Request, exc: Exception):
        return JSONResponse(status_code=409, content={"detail": str(exc), "type": type(exc).__name__})

    @app.exception_handler(psycopg.errors.UniqueViolation)
    async def _duplicate(request: Request, exc: psycopg.errors.UniqueViolation):
        return JSONResponse(status_code=409, content={
            "detail": "唯一性冲突（如打印任务防重：该学生在此课堂已有活跃任务）",
            "type": "UniqueViolation"})

    @app.exception_handler(psycopg.Error)
    async def _db_error(request: Request, exc: psycopg.Error):
        # 数据库错误细节不透出（可能含连接信息）
        return JSONResponse(status_code=503, content={
            "detail": "数据库请求未完成；请先刷新核对结果，勿重复提交", "type": "DatabaseError"})

    @app.exception_handler(psycopg.errors.CheckViolation)
    @app.exception_handler(psycopg.errors.InvalidTextRepresentation)
    @app.exception_handler(psycopg.errors.NumericValueOutOfRange)
    async def _invalid_data(request: Request, exc: Exception):
        return JSONResponse(status_code=422,content={'detail':'输入值不符合约束','type':'InputValidationError'})

    @app.exception_handler(psycopg.errors.ForeignKeyViolation)
    async def _reference(request: Request,exc: Exception):
        return JSONResponse(status_code=409,content={'detail':'引用对象不存在或已变化，请刷新核对','type':'ReferenceConflict'})

    @app.exception_handler(RequestValidationError)
    async def _validation(request: Request,exc: RequestValidationError):
        return JSONResponse(status_code=422,content={'detail':[{'loc':e['loc'],'type':e['type'],'msg':'输入格式或范围不符合要求'} for e in exc.errors()]})

    @app.exception_handler(RuntimeError)
    async def _runtime(request: Request, exc: RuntimeError):
        # PDF 生成等运行时失败（任务已被服务层标记 failed）
        return JSONResponse(status_code=500, content={
            "detail": "处理失败，请保留任务编号并联系管理员核查，勿盲目重试", "type": "RuntimeError"})


from src.api.ownership import resource_dependency
authorize_resources = resource_dependency(get_conn)
