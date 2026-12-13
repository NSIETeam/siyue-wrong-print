"""路由：错题历史 / PDF 生成 / 打印任务（阶段 03A）

安全与复用要点：
- 生成 PDF 的学生身份与姓名以数据库记录为准，不信任前端提交的姓名
- 不使用 skip_review 绕过审核（generate_student_pdf_from_db 内置四重门禁）
- 保留打印任务防重（唯一索引 → 409）；生成异常不留永久 pending（服务层已 failed）
- PDF 查看走受控接口（路径来自数据库登记 + 白名单）
"""
import hashlib
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from psycopg import Connection

from src.api.deps import authorize_resources, validate_identifiers, get_conn, safe_file_response
from src.api.schemas import (HistoryEntryOut, PrintGenerateOut, PrintTaskDetail,
                             PrintTaskOut, PrintTaskStatusUpdate)
from src.api.upload import MAX_BYTES, handle_upload, require_pdf_filename
from src.db import service
from src.api.pdf_guard import PdfRoute

router = APIRouter(prefix="/api", dependencies=[Depends(validate_identifiers), Depends(authorize_resources)], tags=["错题与打印"],route_class=PdfRoute)

BASE = Path(__file__).resolve().parents[3]
PRINT_DIR = BASE / "data" / "api_prints"


def _row(conn, sql, args, cols):
    with conn.cursor() as cur:
        cur.execute(sql, args)
        r = cur.fetchone()
        return dict(zip(cols, r)) if r else None


@router.get("/students/{student_id}/wrong-history", response_model=list[HistoryEntryOut])
def wrong_history(request: Request, student_id: int, date_from: str | None = None, date_to: str | None = None,
                  conn: Connection = Depends(get_conn)):
    """学生历史错题（跨课堂；归档题目/文档仍可查，附状态标注）。"""
    if not _row(conn, "SELECT id FROM student WHERE id=%s", (student_id,), ["id"]):
        raise HTTPException(404, f"学生不存在: {student_id}")
    rows = service.history_wrong_questions(conn, student_id, date_from, date_to)
    tid=request.state.teacher['id']
    visible={row[0] for row in conn.execute("SELECT cs.id FROM classroom_session cs JOIN klass k ON k.id=cs.klass_id WHERE k.owner_teacher_id=%s AND siyue_session_visible(cs.id)",(tid,))}
    materials={row[0] for row in conn.execute("SELECT q.id FROM question q JOIN source_document d ON d.id=q.source_document_id JOIN lesson l ON l.id=d.lesson_id JOIN teacher_course tc ON tc.course_id=l.course_id WHERE tc.teacher_id=%s AND d.owner_teacher_id IS NOT NULL AND siyue_document_visible_for(d.id,%s)",(tid,tid))}
    rows=[r for r in rows if r['session_id'] in visible and r['question_id'] in materials]
    for r in rows:
        r["session_date"] = str(r["session_date"])
    return rows


@router.get("/sessions/{session_id}/students/{student_id}/printable")
def printable(session_id: int, student_id: int, conn: Connection = Depends(get_conn)):
    """当堂可打印错题（正式打印数据源，四重门禁）。"""
    rows = service.session_wrong_questions(conn, session_id, student_id)
    return {"session_id": session_id, "student_id": student_id,
            "questions": rows, "count": len(rows)}


@router.post("/sessions/{session_id}/students/{student_id}/print", response_model=PrintGenerateOut)
def generate_pdf(session_id: int, student_id: int, conn: Connection = Depends(get_conn)):
    """生成学生专属错题 PDF（姓名以数据库为准；任务登记 + 防重 + 异常安全）。"""
    raise HTTPException(409,"旧版打印提交已停用；新版批量提交尚未实现，未创建任务")


@router.get("/print-tasks", response_model=list[PrintTaskOut])
def list_tasks(request: Request, student_id: int | None = None, session_id: int | None = None,
               active_only: bool = False, conn: Connection = Depends(get_conn)):
    rows = service.list_print_tasks(conn, student_id, session_id, active_only, owner_teacher_id=request.state.teacher["id"])
    for r in rows:
        r["created_at"] = str(r["created_at"]) if r.get("created_at") else None
        r["printed_at"] = str(r["printed_at"]) if r.get("printed_at") else None
    return rows


@router.get("/print-tasks/{task_id}", response_model=PrintTaskDetail)
def task_detail(task_id: int, conn: Connection = Depends(get_conn)):
    d = service.get_print_task_detail(conn, task_id)
    if not d:
        raise HTTPException(404, f"打印任务不存在: {task_id}")
    d["created_at"] = str(d["created_at"]) if d.get("created_at") else None
    d["printed_at"] = str(d["printed_at"]) if d.get("printed_at") else None
    return d


@router.get("/print-tasks/{task_id}/pdf")
def task_pdf(task_id: int, inline: bool = False, conn: Connection = Depends(get_conn)):
    """受控查看/下载生成的错题 PDF（路径来自数据库登记 + 白名单管控）。

    inline=true 时以内嵌方式返回（浏览器新窗口直接查看）；默认 attachment 下载。
    """
    d = service.get_print_task_detail(conn, task_id)
    if not d:
        raise HTTPException(404, f"打印任务不存在: {task_id}")
    if not d.get("pdf_path"):
        raise HTTPException(409, f"任务尚未生成 PDF（当前状态: {d['status']})")
    response = safe_file_response(d["pdf_path"],
                                  content_disposition_type="inline" if inline else "attachment")
    # 先执行既有目录白名单/存在性检查，再校验历史登记值；绝不改SHA来适配错误文件。
    expected = d.get("pdf_sha256")
    from src.pdf_runtime import run,limits,enabled
    path=Path(response.path)
    if path.stat().st_size>limits().output_bytes:raise HTTPException(413,'历史PDF超过受控读取上限，需管理员核验；未修改原件')
    data=path.read_bytes()
    if not expected or hashlib.sha256(data).hexdigest() != expected:
        raise HTTPException(409, "打印PDF与任务登记校验值不一致或缺失；"
                                 "已阻止下载，请联系管理员核实原文件，不要重试打印")
    if d.get('pdf_bytes') and len(data)!=d['pdf_bytes']:raise HTTPException(409,'PDF登记长度不一致；未修改原件')
    if enabled():checked=run('validate',{}, {'input.bin':data})
    else:
        from src.content_files import validate_pdf_bytes
        import pymupdf
        validate_pdf_bytes(data)
        with pymupdf.open(stream=data,filetype='pdf') as document:checked={'pages':len(document)}
    if d.get('page_count') and checked['pages']!=d['page_count']:raise HTTPException(409,'PDF登记页数不一致；未修改原件')
    # Serve the exact verified snapshot. FileResponse would reopen the pathname
    # after this check and could return different bytes under a concurrent write.
    from fastapi.responses import Response
    return Response(data,media_type='application/pdf',headers=dict(response.headers))


# 合法状态转移（05-A 收口：printing = 已开始提交打印命令、结果未确认，待人工核实；
# completed = 打印程序返回0；未独立核实 Windows 队列或出纸）
_STATUS_TRANSITIONS = {
    ("submitted_to_queue", "downloading"),
    ("downloading", "printing"),
    ("downloading", "failed"),
    ("printing", "completed"),
    ("printing", "failed"),          # 仅限明确未执行；非零/超时/结果不明不得自动使用
    ("submitted_to_queue", "failed"),
}


@router.post("/print-tasks/{task_id}/status")
def update_task_status(task_id: int, body: PrintTaskStatusUpdate,
                       conn: Connection = Depends(get_conn)):
    """打印助手状态回写（05-A；非回环访问须携带 X-Agent-Token）。

    - submitted_to_queue → downloading（助手领取）
    - downloading → printing（**即将执行打印命令**；结果不明时停留此态待人工核实）
    - printing → completed（打印程序返回0；**未独立核实队列作业或实体出纸**）
    - downloading/printing → failed（仅限明确未执行：下载/校验失败或命令前安全停止；
      超时与结果不明**禁止**标记 failed，防止可重打态导致盲目重打）
    - 其余转移一律 409；completed 终态不可自动变更（防重复打印）
    - 领取为**原子条件更新**（WHERE status=旧值）：并发请求只有一个成功
    """
    d = service.get_print_task_detail(conn, task_id)
    if not d:
        raise HTTPException(404, f"打印任务不存在: {task_id}")
    if (d["status"], body.status) not in _STATUS_TRANSITIONS:
        raise HTTPException(
            409, f"非法状态转移: {d['status']} → {body.status}"
                 "（completed 终态不可自动变更；printing 结果不明须人工核实处理）")
    # 原子条件更新：仅当状态仍为读取到的旧值时生效（防并发双领取）
    with conn.cursor() as cur:
        if body.status == "completed":
            cur.execute("""UPDATE print_task SET status='completed', printed_at=now(),
                                  failure_note=%s, updated_at=now()
                           WHERE id=%s AND status=%s""",
                        (body.failure_note, task_id, d["status"]))
        else:
            cur.execute("""UPDATE print_task SET status=%s, failure_note=%s,
                                  updated_at=now()
                           WHERE id=%s AND status=%s""",
                        (body.status, body.failure_note, task_id, d["status"]))
        if cur.rowcount == 0:
            # 并发窗口内状态已被其他请求变更
            raise HTTPException(409, "任务状态刚被其他请求变更（原子领取竞争失败），请重读后再试")
    conn.commit()
    row = service.get_print_task_detail(conn, task_id)
    row["created_at"] = str(row["created_at"]) if row.get("created_at") else None
    row["printed_at"] = str(row["printed_at"]) if row.get("printed_at") else None
    return row


@router.post("/documents/upload")
def upload_document(request: Request, lesson_id: int = Form(...,gt=0,le=9223372036854775807), source_kind: str = Form(...),
                    file: UploadFile = File(...),
                    confirm_paid: bool = Form(False),
                    conn: Connection = Depends(get_conn)):
    """首版仅上传PDF；Word/WPS/COS暂停，旧confirm_paid参数不启用转换。

    扩展名和实际PDF解析在去重/文件留档/业务写入之前核验。
    """
    try:
        filename = file.filename or "unnamed"
        require_pdf_filename(filename)
        if not _row(conn, "SELECT id FROM lesson WHERE id=%s", (lesson_id,), ["id"]):
            raise HTTPException(404, f"讲次不存在: {lesson_id}")
        content = file.file.read(MAX_BYTES + 1)
        return handle_upload(conn, lesson_id, source_kind, filename,
                             content, confirm_paid=confirm_paid,owner_teacher_id=request.state.teacher["id"])
    finally:
        # Close framework-owned spooled upload files on success and every reject.
        # Historical source/converted files and shared caches are never deleted.
        file.file.close()
