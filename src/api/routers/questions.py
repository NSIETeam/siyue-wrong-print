"""路由：题库查询与审核（阶段 03A）

安全要点：
- 预览资源只能读取数据库登记的资产路径（deps.safe_file_response 白名单管控）
- 审核在服务端重新核对同源裁片、版本、SHA和权限；有权限教师可用当前审核token确认所有机器内容判断；技术文件检查独立阻止不可打印文件。
- 保留原resolve_anomaly兼容字段，但它不能单独解除异常；本轮不提供裁切编辑器。
"""
from pathlib import Path

import pymupdf
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from psycopg import Connection
from src.db import assets
from src.content_files import ContentError

from src.api.deps import authorize_resources, validate_identifiers, ALLOWED_ROOTS, get_conn, safe_file_response
from src.api.schemas import (CropOut, DocumentMove, DocumentOut, DocumentExtractionRepair, QuestionDetail,
                             QuestionOut, ReviewUpdate)
from src.db.validate import LessonMismatchError  # noqa: F401（文档化引用）
from src.api.pdf_guard import PdfRoute

router = APIRouter(prefix="/api", dependencies=[Depends(validate_identifiers), Depends(authorize_resources)], tags=["题库"],route_class=PdfRoute)


def _rows(conn, sql, args, cols):
    with conn.cursor() as cur:
        cur.execute(sql, args)
        return [dict(zip(cols, r)) for r in cur.fetchall()]


def _row(conn, sql, args, cols):
    rs = _rows(conn, sql, args, cols)
    return rs[0] if rs else None


@router.get("/lessons/{lesson_id}/documents", response_model=list[DocumentOut])
def list_documents(lesson_id: int, request: Request, conn: Connection = Depends(get_conn)):
    return _rows(conn, """SELECT d.id, d.lesson_id, d.source_kind, d.file_type,
                                 d.original_name, d.convert_status, d.status,
                                 (SELECT COUNT(*) FROM question q WHERE q.source_document_id=d.id) AS question_count
                          FROM source_document d WHERE d.lesson_id=%s AND d.owner_teacher_id IS NOT NULL AND siyue_document_visible_for(d.id,%s)
                          ORDER BY d.id""", (lesson_id,request.state.teacher["id"]),
                 ["id", "lesson_id", "source_kind", "file_type", "original_name",
                  "convert_status", "status", "question_count"])


@router.get("/documents/{document_id}/questions", response_model=list[QuestionOut])
def list_questions(document_id: int, conn: Connection = Depends(get_conn)):
    if not _row(conn, "SELECT id FROM source_document WHERE id=%s", (document_id,), ["id"]):
        raise HTTPException(404, f"文档不存在: {document_id}")
    rows=_rows(conn, """SELECT id, qid, source_document_id, original_no, question_no,
                                 page_idx, review_status, review_note, is_anomaly, status
                          FROM question WHERE source_document_id=%s
                          ORDER BY page_idx, occurrence, id""", (document_id,),
                 ["id", "qid", "source_document_id", "original_no", "question_no",
                  "page_idx", "review_status", "review_note", "is_anomaly", "status"])
    from src.db.review import question_info
    for row in rows:row.update(question_info(conn,row['id']))
    return rows


@router.patch("/documents/{document_id}", response_model=DocumentOut)
def move_document(document_id: int, body: DocumentMove,
                  conn: Connection = Depends(get_conn)):
    """受控更正文档讲次归属（04-R1.5 P1：归属选错时的更正通道）。

    存在任一历史关联即拒绝（不静默修改导致历史错乱）：
    - 文档任一题目已有作答记录（answer_record）
    - 文档任一题目已被打印任务条目引用（print_task_item）
    - 文档当前讲次已创建课堂（classroom_session）
    全部无关联才允许原地 UPDATE lesson_id；不删除重建题目，不清空数据。
    """
    doc = _row(conn, "SELECT id, lesson_id FROM source_document WHERE id=%s",
               (document_id,), ["id", "lesson_id"])
    if not doc:
        raise HTTPException(404, f"文档不存在: {document_id}")
    if body.lesson_id != doc["lesson_id"]:
        if not _row(conn, "SELECT id FROM lesson WHERE id=%s", (body.lesson_id,), ["id"]):
            raise HTTPException(404, f"目标讲次不存在: {body.lesson_id}")
        with conn.cursor() as cur:
            cur.execute("""SELECT 1 FROM answer_record ar
                           JOIN question q ON q.id=ar.question_id
                           WHERE q.source_document_id=%s LIMIT 1""", (document_id,))
            if cur.fetchone():
                raise HTTPException(409, "该文档的题目已存在作答记录，不能更改讲次归属"
                                        "（避免历史批改数据错乱）")
            cur.execute("""SELECT 1 FROM print_task_item ti
                           JOIN question q ON q.id=ti.question_id
                           WHERE q.source_document_id=%s LIMIT 1""", (document_id,))
            if cur.fetchone():
                raise HTTPException(409, "该文档的题目已被打印任务引用，不能更改讲次归属")
            cur.execute("SELECT 1 FROM classroom_session WHERE lesson_id=%s LIMIT 1",
                        (doc["lesson_id"],))
            if cur.fetchone():
                raise HTTPException(409, "该文档当前讲次已创建课堂，不能更改讲次归属"
                                        "（如需在其他讲次使用，请重新上传该试卷）")
            cur.execute("UPDATE source_document SET lesson_id=%s WHERE id=%s",
                        (body.lesson_id, document_id))
        conn.commit()
    return _row(conn, """SELECT d.id, d.lesson_id, d.source_kind, d.file_type,
                                d.original_name, d.convert_status, d.status,
                                (SELECT COUNT(*) FROM question q WHERE q.source_document_id=d.id) AS question_count
                         FROM source_document d WHERE d.id=%s""", (document_id,),
                ["id", "lesson_id", "source_kind", "file_type", "original_name",
                 "convert_status", "status", "question_count"])


@router.get("/questions/{question_id}", response_model=QuestionDetail)
def get_question(question_id: int, conn: Connection = Depends(get_conn)):
    row = _row(conn, """SELECT q.id, q.qid, q.source_document_id, q.original_no, q.question_no,
                              q.page_idx, q.review_status, q.review_note, q.is_anomaly, q.status,
                              q.content_height_pt, q.template_height_pt, q.override_template,
                              c.seq, c.page_idx AS c_page, c.y_start, c.y_end,
                              (SELECT MAX(a.version) FROM question_asset a
                                WHERE a.question_id=q.id) AS asset_version
                       FROM question q
                       LEFT JOIN crop_region c ON c.question_id=q.id AND c.seq=0
                       WHERE q.id=%s""", (question_id,),
               ["id", "qid", "source_document_id", "original_no", "question_no", "page_idx",
                "review_status", "review_note", "is_anomaly", "status", "content_height_pt",
                "template_height_pt", "override_template", "seq", "c_page", "y_start",
                "y_end", "asset_version"])
    if not row:
        raise HTTPException(404, f"题目不存在: {question_id}")
    row["content_height_pt"] = float(row["content_height_pt"]) if row["content_height_pt"] is not None else None
    row["template_height_pt"] = float(row["template_height_pt"]) if row["template_height_pt"] is not None else None
    row["y_start"] = float(row["y_start"]) if row["y_start"] is not None else None
    row["y_end"] = float(row["y_end"]) if row["y_end"] is not None else None
    row["crop"] = (CropOut(seq=row.pop("seq") or 0, page_idx=row.pop("c_page") or 0,
                           y_start=row.pop("y_start") or 0.0, y_end=row.pop("y_end") or 0.0)
                   if row.get("seq") is not None else None)
    meta=None
    try:
        meta=assets.metadata(conn,question_id,candidate=True)
        row['asset_version']=meta['version']
        row['asset_url']=f"/api/questions/{question_id}/asset?content={meta['token']}"
        row['preview_url']=f"/api/questions/{question_id}/preview.png?content={meta['token']}"
        row['content_error']=('资产登记与内部校验记录冲突，需技术核查；未覆盖历史内容' if meta['status']=='approved' and meta['assets'] and not assets.binding_matches(meta) and not meta.get('manual_override') else None)
    except ContentError as error:
        row['asset_version']=None;row['asset_url']=None;row['content_error']=str(error)
    from src.db.review import question_info
    row.update(question_info(conn,question_id,meta))
    if row.get('content_error'):
        row['integrity_verified']=False
        row['technical_printable']=False;row['technical_blocked_reason']=row['content_error']
    return row


@router.get('/documents/{document_id}/original.pdf')
def original_pdf(document_id:int,content:str|None=None,conn:Connection=Depends(get_conn)):
    """Full registered source, distinct from the cropped question asset."""
    from src.content_files import verified_pdf
    value=conn.execute("SELECT COALESCE(converted_pdf_path,original_path),trim(CASE WHEN file_type='PDF' THEN original_sha256 ELSE converted_pdf_sha256 END) FROM source_document WHERE id=%s",(document_id,)).fetchone()
    if not value:raise HTTPException(404,'资料不存在')
    path,digest=value
    if content is not None and content!=digest:raise HTTPException(409,'原始PDF身份已变化，请刷新')
    if not digest:raise HTTPException(409,'原始PDF缺少完整性登记')
    if not path or not any(Path(path).resolve().is_relative_to(Path(root).resolve()) for root in ALLOWED_ROOTS):raise HTTPException(403,'原始PDF不在允许目录')
    data,_=verified_pdf(path,digest)
    return Response(data,media_type='application/pdf',headers={'Cache-Control':'no-store','Content-Disposition':'inline; filename="source.pdf"','ETag':'"'+digest+'"'})


@router.get('/documents/{document_id}/extraction-repair')
def extraction_repair_proposal(document_id:int,request:Request,conn:Connection=Depends(get_conn)):
    """Owner-managed, source-anchored proposal; no client-supplied coordinates."""
    from src.db.review_repair import proposal
    return proposal(conn,document_id,teacher=request.state.teacher['id'],roots=ALLOWED_ROOTS)


@router.post('/documents/{document_id}/extraction-repair')
def extraction_repair_apply(document_id:int,body:DocumentExtractionRepair,request:Request,conn:Connection=Depends(get_conn)):
    """Explicit current-token consent; history-aware repair owns all write gates."""
    from src.db.review_repair import repair
    return repair(conn,document_id,teacher=request.state.teacher['id'],document_token=body.document_token,roots=ALLOWED_ROOTS)


@router.get("/questions/{question_id}/asset")
def get_question_asset(question_id: int, inline: bool = False, content: str | None = None,
                       conn: Connection = Depends(get_conn)):
    """题目预览资源（单题 PDF）——路径来自数据库登记，白名单管控，不接受任意路径。

    默认 attachment（下载）；inline=true 时以内嵌方式返回（浏览器新窗口直接查看，
    供审核页「查看原始题目 PDF」辅助功能使用——Chrome 不在 iframe 内嵌 attachment 响应）。
    """
    try:
        meta=assets.metadata(conn,question_id,candidate=True)
        if content is not None and content!=meta['token']:raise ContentError('预览版本已变化，请刷新；未返回另一版本')
        data=assets.read_content(meta,candidate=True,roots=ALLOWED_ROOTS)
        return Response(data,media_type='application/pdf',headers={'Cache-Control':'no-store',
            'ETag':'"'+meta['token']+'"','Content-Disposition':('inline' if inline else 'attachment')+'; filename="question.pdf"'})
    except ContentError as error:raise HTTPException(getattr(error,"status",409),str(error)) from error


GAP_PT = 55   # 题干内容簇与书写区之间的典型大间隙（≥2 行行距）
WHITE_TH = 245  # 像素白阈值（≥ 视为白；抗锯齿浅灰仍算内容）


def _render_preview_png(pdf_path: Path, width: int) -> bytes:
    """只裁尾部空白；所有可见内容（含大间隙下的小问/图形）均保留。"""
    from src.content_files import verified_pdf,visible_box
    data,_=verified_pdf(pdf_path,single=True)
    box=visible_box(data)
    with pymupdf.open(stream=data,filetype='pdf') as doc:
        page=doc[0];rect=page.rect
        # Crop trailing blank only; a large internal blank is not an end marker.
        clip=pymupdf.Rect(0,0,rect.width,min(rect.height,box[3]+12))
        return page.get_pixmap(matrix=pymupdf.Matrix(width/rect.width,width/rect.width),clip=clip).tobytes('png')


@router.get("/questions/{question_id}/preview.png")
def get_question_preview_png(question_id: int, width: int = 900, content: str | None = None,
                             conn: Connection = Depends(get_conn)):
    """题目 PNG 预览（阶段 04 教师小程序·逐题批改页）。

    规则（04 第一轮用户契约）：
    - 渲染源为该题目**同一已核验** question_asset（无缺失版本回退），
      不重新用原始 crop 生成旧题图，不重新排版公式文字；
    - 资产文件只读渲染，不改动任何打印用 PDF 资产；
    - 路径白名单管控（同 asset 端点），不接受任意路径；
    - 仅做宽度缩放（默认 900px，范围 300~1600）并裁除题干下方空白，
      兼顾手机清晰度与网络传输；
    - 本接口仅用于批改预览，不改变题目审核/打印门禁（未审核题仍不能进入组卷）。
    """
    width = max(300, min(width, 1600))
    try:
        meta=assets.metadata(conn,question_id,candidate=True)
        if content is not None and content!=meta['token']:raise ContentError('预览版本已变化，请刷新；未返回另一版本')
        data=assets.read_content(meta,candidate=True,roots=ALLOWED_ROOTS)
        # Same bytes and all visible content as asset/compose, no first-cluster crop.
        from src.pdf_runtime import run
        png=run('preview',{'width':width},{'input.bin':data})['data']
        return Response(png,media_type='image/png',headers={'Cache-Control':'no-store','ETag':'"'+meta['token']+'"'})
    except ContentError as error:raise HTTPException(getattr(error,"status",409),str(error)) from error


@router.put("/questions/{question_id}/review", response_model=QuestionDetail)
def update_review(request: Request, question_id: int, body: ReviewUpdate,
                  conn: Connection = Depends(get_conn)):
    """Teacher content authority is separate from mandatory technical printing checks."""
    from src.db.review import manual_review
    manual_review(conn,question_id,body,request.state.teacher['id'],ALLOWED_ROOTS)
    return get_question(question_id, conn)
