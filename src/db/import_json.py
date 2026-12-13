"""questions.json → 数据库迁移导入器（阶段 02）

数据源结构（import_pdf 产物，E3 已验收）：
  {"questions": [Question.to_dict() ...], "anomalies": [...], ...}
  Question dict: qid / source_type / source_file / original_no / source_pdf /
                 crop=[page,y0,y1] / content_height_pt / asset_pdf /
                 template_height / review_status / review_note / override_template

导入规则（DATA_MODEL.md V1.1）：
  - 按 source_pdf 分组，每组一个 source_document 行
    · source_type=DOCX：original_path 指向原始 DOCX（调用方提供），converted=source_pdf
    · source_type=PDF：original_path 即 source_pdf
  - qid / 审核状态 / override_template 原样保留（审核要求 8）
  - 幂等：ON CONFLICT DO NOTHING（document 层 UNIQUE(lesson,sha)；question 层 UNIQUE(doc,qid)）
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import psycopg


def _sha256_file(p) -> str:
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def _import_questions_json(conn, json_path: str, lesson_id: int,
                          docx_path: str | None = None,
                          source_kind: str | None = None,
                          strict: bool = True, owner_teacher_id=None, *, commit=True, validate_assets=True, prepared_questions=None) -> dict:
    """导入一份 questions.json 到指定讲次。

    docx_path：source_type=DOCX 时必填（原始 DOCX 路径，用于来源身份）。
    strict=False：DOCX 组缺失原始 DOCX（如 E2 旧基准数据）时，
    以转换后 PDF 为文件身份降级导入（qid 原样保留，不影响唯一性）。
    返回 {documents: [(doc_id, name, 导入题数)], questions_new, questions_skipped}
    """
    from src.question_manifest import read_questions
    from src.content_files import verified_pdf
    qs = prepared_questions if prepared_questions is not None else [q.to_dict() for q in read_questions(json_path)]
    if source_kind is not None and source_kind not in ('pretest','classroom_test','handout','other'):raise ValueError('source_kind无效')
    # Validate every asset before any database write, including malformed last rows.
    for q in qs:
        if validate_assets and q.get('asset_pdf'):
            verified_pdf(q['asset_pdf'],q.get('asset_sha256',''),q.get('asset_bytes') or None,single=True)
    if not qs:
        return {"documents": [], "questions_new": 0, "questions_skipped": 0}

    # 按 source_pdf 分组（同一 JSON 可能含多来源文件，如 questions_p5.json）
    groups: dict[str, list[dict]] = {}
    for q in qs:
        groups.setdefault(q["source_pdf"], []).append(q)

    for group in groups.values():
        if len({q['source_type'] for q in group})!=1:raise ValueError('同一source_pdf不能混合来源类型')
    stats = {"documents": [], "questions_new": 0, "questions_skipped": 0,"documents_reused":[]}
    from src.db.content_control import lock_lesson,invalidate_completed
    lock_lesson(conn,lesson_id)
    published=False
    for src_pdf, group in groups.items():
        # The teacher's first upload selection wins. For a CLI without an
        # explicit selection, retain the manifest's first document grouping.
        # Classification is not a content gate and never changes a duplicate.
        effective_kind=source_kind if source_kind is not None else group[0].get('source_kind','other')
        src_type = group[0]["source_type"]
        if src_type == "DOCX" and docx_path and Path(docx_path).exists():
            original_path = str(Path(docx_path).resolve())
            original_name = Path(docx_path).name
            converted_path = str(Path(src_pdf).resolve())
            convert_status = "success"
        elif src_type == "DOCX" and strict:
            raise ValueError(f"DOCX 来源需提供存在的 docx_path（source_pdf={src_pdf}）")
        else:  # PDF 来源，或 DOCX 降级（原始件缺失，以转换 PDF 为身份）
            original_path = str(Path(src_pdf).resolve())
            original_name = Path(src_pdf).name
            converted_path = None
            convert_status = "not_needed" if src_type == "PDF" else "success"
        sha = _sha256_file(original_path)
        doc_bytes = Path(original_path).stat().st_size

        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO source_document
                   (lesson_id, source_kind, file_type, original_name, original_sha256,
                    original_bytes, original_path, converted_pdf_path, convert_status,converted_pdf_sha256,owner_teacher_id)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (lesson_id, original_sha256) DO NOTHING
                   RETURNING id""",
                (lesson_id, effective_kind, src_type, original_name, sha,
                 doc_bytes, original_path, converted_path, convert_status,_sha256_file(src_pdf) if src_type=="DOCX" else None,owner_teacher_id))
            row = cur.fetchone()
            if row:
                doc_id = row[0]
            else:
                cur.execute(
                    """SELECT id,source_kind,owner_teacher_id FROM source_document
                       WHERE lesson_id=%s AND original_sha256=%s""",
                    (lesson_id, sha))
                existing=cur.fetchone();doc_id=existing[0]
                if owner_teacher_id is not None and not conn.execute('SELECT siyue_document_visible_for(%s,%s)',(doc_id,owner_teacher_id)).fetchone()[0]:
                    from src.content_files import ContentError
                    raise ContentError('相同内容的原资料已归档，未恢复或覆盖；请管理员受控核查')
                if owner_teacher_id is not None and existing[2] is None:raise ValueError('历史文档归属未映射，未接管原记录')
                stats['documents_reused'].append(doc_id)
                # File identity is immutable. A newer extractor must not append a
                # second interpretation of the same registered source silently.
                cur.execute('SELECT COUNT(*) FROM question WHERE source_document_id=%s',(doc_id,))
                stats['documents'].append((doc_id,original_name,cur.fetchone()[0]))
                stats['questions_skipped']+=len(group)
                continue

        for q in group:
            with conn.cursor() as cur:
                # Structured facts survive import; prose or approved cannot
                # erase an extraction/geometry anomaly.
                is_anomaly = bool(q['is_anomaly'])
                cur.execute(
                    """INSERT INTO question
                       (source_document_id, qid, original_no, page_idx, occurrence,
                        content_height_pt, template_height_pt, override_template,
                        review_status, review_note, is_anomaly,question_no)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                       ON CONFLICT (source_document_id, qid) DO NOTHING
                       RETURNING id""",
                    (doc_id, q["qid"], q["original_no"], q["crop"][0],q['occurrence'],
                     q["content_height_pt"], q.get("template_height", 0),
                     q.get("override_template", "auto"),
                     'pending' if is_anomaly else q.get("review_status", "pending"), q.get("review_note", ""),
                     is_anomaly,q.get('question_no')))
                row = cur.fetchone()
                if not row:
                    stats["questions_skipped"] += 1
                    continue
                qdb_id = row[0]
                cur.execute(
                    """INSERT INTO crop_region (question_id, seq, page_idx, y_start, y_end)
                       VALUES (%s, 0, %s, %s, %s)""",
                    (qdb_id, q["crop"][0], q["crop"][1], q["crop"][2]))
                for sequence,region in enumerate(q['crop_metadata']['extra_pages'],1):
                    cur.execute('INSERT INTO crop_region(question_id,seq,page_idx,y_start,y_end) VALUES (%s,%s,%s,%s,%s)',(qdb_id,sequence,*region))
                ap = q.get("asset_pdf", "")
                if ap and Path(ap).exists():
                    cur.execute(
                        """INSERT INTO question_asset
                           (question_id, version, asset_path, asset_sha256, asset_bytes,render_info)
                           VALUES (%s, 1, %s, %s, %s,%s::jsonb)""",
                        (qdb_id, ap, _sha256_file(ap), Path(ap).stat().st_size,
                         json.dumps({'validation_version':q['validation_version'],'anomaly_codes':q['anomaly_codes'],'crop_metadata':q['crop_metadata']})))
                stats["questions_new"] += 1
                if prepared_questions is not None and q.get('auto_review_check'):
                    from src.db.review import publish_prechecked
                    publish_prechecked(conn,qdb_id,q['auto_review_check'])
                published=published or (not is_anomaly and q.get('review_status')=='approved')
        stats["documents"].append((doc_id, original_name, len(group)))
    if published:invalidate_completed(conn,lesson_id)
    if commit:conn.commit()
    return stats


def import_questions_json(conn,json_path,lesson_id,docx_path=None,source_kind=None,strict=True,owner_teacher_id=None, *, commit=True, validate_assets=True, prepared_questions=None):
    try:
        return _import_questions_json(conn,json_path,lesson_id,docx_path=docx_path,source_kind=source_kind,strict=strict,owner_teacher_id=owner_teacher_id,commit=commit,validate_assets=validate_assets,prepared_questions=prepared_questions)
    except BaseException:
        conn.rollback()
        raise
