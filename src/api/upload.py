"""首版仅接受完整PDF：格式校验 → 去重 → 不可变留档 → 拆题入库。

Word/WPS/COS明确暂缓。保留的转换辅助代码不在上传调用链中，
缓存命中和旧客户端confirm_paid均不能重新启用转换。历史合法PDF照常读取。
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from fastapi import HTTPException

from src.import_pdf import import_pdf
from src.db.import_json import import_questions_json

BASE = Path(__file__).resolve().parents[2]
UPLOAD_DIR = BASE / "data" / "uploads"
CACHE_MANIFEST = BASE / "data" / "converted" / "cache_manifest.json"

ALLOWED_SOURCE_KIND = {"pretest", "classroom_test", "handout", "other"}
MAX_BYTES = 50 * 1024 * 1024  # 50MB
WORD_NOT_SUPPORTED = "暂不支持Word，请先导出为PDF后上传。"


def require_pdf_filename(filename: str):
    if len(filename)>256 or any(char in filename for char in ('\x00','/','\\')):
        raise HTTPException(422,'文件名过长或包含路径字符，请使用普通PDF文件名')
    suffix = Path(filename).suffix.lower()
    if suffix in ('.doc', '.docx'):
        raise HTTPException(400, WORD_NOT_SUPPORTED)
    if suffix != '.pdf':
        raise HTTPException(400, '仅支持PDF文件。' + WORD_NOT_SUPPORTED)


def validate_pdf_upload(filename: str, content: bytes):
    # Before SQL/dedup, cache lookup, conversion, source files or business rows.
    require_pdf_filename(filename)
    if not content:
        raise HTTPException(400, '文件为空')
    if len(content) > MAX_BYTES:
        raise HTTPException(400, '文件超过50MB上限')
    if not content.startswith(b'%PDF-'):
        raise HTTPException(422, '文件内容不是PDF；改名不能转换格式。' + WORD_NOT_SUPPORTED)
    from src.content_files import ContentError, validate_pdf_bytes
    try:
        validate_pdf_bytes(content)
    except ContentError as error:
        raise HTTPException(getattr(error,"status",422), str(error)) from error


def _safe_name(name: str) -> str:
    return re.sub(r"[^\w.．-]+", "_", name, flags=re.UNICODE)[:80]


def _load_cache() -> dict[str, dict]:
    if not CACHE_MANIFEST.exists():
        return {}
    m = json.loads(CACHE_MANIFEST.read_text())
    return {p["docx_sha256"]: p for p in m.get("pairs", [])}


def _convert_live(docx_path: Path, filename: str, sha: str) -> Path:
    """历史可选实现，首版上传不调用；不是获批的转换/恢复入口。

    实时 WPS 云端转换（converters/wps_cloud.convert_docx：
    幂等 tag=内容SHA前12 / 防重复提交保护 / COS 清理 / 脱敏全部内置）。

    成功契约（convert_docx 源码核对）：ok=True 且带 pdf_path 的状态有三种——
    success（本次新转换）/ already_done（幂等命中既有任务）/ recovered（恢复下载），
    均视为成功。状态不明（needs_manual_check）绝不自动重新提交，交人工核实。
    """
    from src.converters.wps_cloud import convert_docx
    # 仅保留历史可选实现；PDF主服务不读取这些配置，不要求配置转换凭据。
    env = BASE / ".env"
    if not env.exists():
        env = BASE / "stage01/e1c3_wps_retest/.env"
    r = convert_docx(str(docx_path), env_path=str(env))
    if r.get("ok") and r.get("pdf_path"):
        return Path(r["pdf_path"])   # success / already_done / recovered 三种成功态
    status = r.get("status")
    if status == "needs_manual_check":
        # 提交状态不明：可能已被 WPS 接受——绝不自动重新提交，交人工核实
        raise HTTPException(
            409, {"code": "needs_manual_check",
                  "message": "WPS 转换提交状态不明（网络中断），已保留现场未重复提交。"
                             "请稍后在控制台核实该文件是否已转换，或联系管理员处理后重试"})
    err = r.get("error") or f"status={status}"
    raise HTTPException(502, {"code": "convert_failed", "message": f"WPS 转换失败：{err}"})


def _register_cache(sha: str, filename: str, pdf_path: Path):
    """实时转换成功后回写缓存清单（下次同文件零额度复用）。

    稳定锁覆盖重读、合并、唯一临时文件与原子替换，避免并发丢条目。
    """
    try:
        rel = str(pdf_path.relative_to(BASE))
    except ValueError:            # 产物在项目目录之外：登记绝对路径
        rel = str(pdf_path.resolve())
    from src.file_state import update_json
    from src.content_files import verified_pdf
    data,digest=verified_pdf(pdf_path)
    def merge(manifest):
        pairs=manifest.setdefault('pairs',[])
        if not isinstance(pairs,list):raise ValueError('转换缓存格式损坏，未覆盖')
        old=next((pair for pair in pairs if pair['docx_sha256']==sha),None)
        if old:
            if old.get('pdf_sha256') and old['pdf_sha256']!=digest:
                raise HTTPException(409,'同一DOCX的已登记转换内容冲突，未覆盖')
            return
        pairs.append({'docx_sha256':sha,'docx_name':filename,'pdf_path':rel,
                      'pdf_sha256':digest,'pdf_bytes':len(data),'converted_by':'WPS 云端（Web 上传实时转换）'})
    update_json(CACHE_MANIFEST,merge,{'pairs':[]})


def handle_upload(conn, lesson_id: int, source_kind: str,
                  filename: str, content: bytes, confirm_paid: bool = False, *, owner_teacher_id=None) -> dict:
    """仅处理PDF。confirm_paid为旧客户端兼容参数，不启用任何转换。"""
    validate_pdf_upload(filename, content)
    if source_kind not in ALLOWED_SOURCE_KIND:
        raise HTTPException(400, f"非法来源类型: {source_kind}（允许 pretest/classroom_test/handout/other）")

    sha = hashlib.sha256(content).hexdigest()
    # Only verified PDF bytes reach dedup. Never reuse an uploaded Word record
    # as a way to bypass the disabled conversion path.
    with conn.cursor() as cur:
        cur.execute('SELECT id,original_name,file_type,owner_teacher_id FROM source_document WHERE lesson_id=%s AND original_sha256=%s',(lesson_id,sha))
        existing=cur.fetchone()
        if existing:
            cur.execute('SELECT id FROM question WHERE source_document_id=%s ORDER BY id',(existing[0],))
            question_ids=[row[0] for row in cur.fetchall()]
    if existing:
        if owner_teacher_id is not None and existing[3] is None:raise HTTPException(409,"历史文档归属未映射，未接管或重复入库")
        if owner_teacher_id is not None and not conn.execute("SELECT siyue_document_visible_for(%s,%s)",(existing[0],owner_teacher_id)).fetchone()[0]:raise HTTPException(409,"相同文件的原记录已归档，未恢复、接管或覆盖；请联系管理员核查")
        from src.db import assets
        from src.content_files import ContentError
        try:
            if not question_ids:raise ContentError('原记录没有题目，需技术核查；未重拆或覆盖')
            inputs=assets.metadata_many(conn,question_ids)
            conn.commit()
            for meta in inputs.values():assets.read_content(meta,candidate=True)
        except ContentError as error:
            raise HTTPException(409,str(error)) from error
        return {'ok':True,'file_name':filename,'file_sha256':sha,'file_type':existing[2],
                'cached':False,'conversion':'already_uploaded',
                'documents':[{'document_id':existing[0],'name':existing[1],'questions':len(question_ids)}],
                'questions_new':0,'questions_skipped':len(question_ids),'documents_reused':[existing[0]],
                'anomalies':[],'requires_manual':any(meta['anomaly'] for meta in inputs.values()),
                'note':'文件已上传，沿用原记录及分类'}
    conn.commit()  # No row lock/SQL transaction held during PDF extraction.

    # 通过全部前置校验后才保存源文件留档
    from src.pdf_runtime import ensure_output_space
    ensure_output_space(UPLOAD_DIR)
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    saved = UPLOAD_DIR / f"{sha}_{_safe_name(filename)}"
    # The stable lock protects the complete read/check/write, including a first
    # writer's open-to-close interval. Exclusive creation alone allowed a second
    # request to hash a partially written source.
    from src.file_state import file_lock
    with file_lock(saved):
        if saved.exists():
            if hashlib.sha256(saved.read_bytes()).hexdigest()!=sha:
                raise HTTPException(409,'原始文件登记路径内容冲突，未覆盖')
        else:
            with saved.open('xb') as stream:stream.write(content)
    pdf_path = saved

    import uuid
    work = UPLOAD_DIR / (sha+"_assets_"+uuid.uuid4().hex)
    work_existed = work.exists()
    work.mkdir(parents=True, exist_ok=True)
    try:
        result = import_pdf(str(pdf_path), output_dir=str(work),source_type="PDF")
        if "error" in result:
            raise HTTPException(422, f"拆题失败：{result['error']}（扫描件/无题号文件不支持）")

        json_path = work / "questions.json"
        json_path.write_text(json.dumps(result, ensure_ascii=False, indent=2))
        stats = import_questions_json(
            conn, str(json_path), lesson_id,
            source_kind=source_kind,owner_teacher_id=owner_teacher_id)
    except Exception:
        # 失败隔离：仅处理本次新产生且未被数据库引用的文件（导入失败时事务未提交，
        # 不会产生引用）；已存在的同名文件/资产目录属于历史成功上传，保留不动。
        # 沙箱/安全策略下不做物理删除——移入 _quarantine 隔离区（可人工定期清理）。
        qdir = UPLOAD_DIR / "_quarantine"
        if not work_existed and work.exists():
            qdir.mkdir(parents=True, exist_ok=True)
            work.rename(qdir / work.name)
        raise

    # Registration above has committed. A failed integrity check must never
    # quarantine files already referenced by that committed registration.
    from src.db.review import recheck_document
    from src.api.deps import ALLOWED_ROOTS
    for document_id,_,_ in stats['documents']:
        recheck_document(conn,document_id,teacher=owner_teacher_id,source='system_auto',roots=ALLOWED_ROOTS)

    return {
        "ok": True,
        "file_name": filename,
        "file_sha256": sha,
        "file_type": "PDF",
        "cached": False,   # 兼容字段；首版不进入转换缓存
        "conversion": "native_pdf",
        "documents": [{"document_id": d[0], "name": d[1], "questions": d[2]}
                      for d in stats["documents"]],
        "questions_new": stats["questions_new"],
        "questions_skipped": stats["questions_skipped"],
        "anomalies": result.get("anomalies", []),
        'requires_manual':result.get('requires_manual',False),
        "documents_reused":stats.get('documents_reused',[]),
        "note": '文件已上传，沿用原记录及分类' if stats.get('documents_reused') else '原生 PDF 直接拆题',
    }
