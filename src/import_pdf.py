#!/usr/bin/env python3
"""入口 A：导入原生 PDF → 识别题目 → 生成题目清单 + 单题资源
用法：python -m src.import_pdf <pdf_path> [--output-dir <dir>]
输出：题目 JSON 清单 + 单题 PDF 资产 + 异常报告
"""
import argparse
import hashlib
import json
import re
import sys
import uuid
from pathlib import Path

import pymupdf

from src.extractors import find_question_markers, extract_question, find_answer_zone, question_risks
from src.models import Question, CropRegion
from src.config import ASSETS_DIR, SCALE


def make_qid(pdf_path: Path, page_idx: int, tag: str, occurrence: int = 1,
             source_type: str = "PDF", source_sha: str = "") -> str:
    """稳定唯一 ID：
    PDF 来源（默认）：Q-PDF-{源PDF的SHA256前8}-p{页码}-{题号}[-rN]
    DOCX 来源：Q-DOCX-{原始DOCX的SHA256前8}-p{页码}-{题号}[-rN]
      （source_sha 由调用方传入原始 DOCX 哈希——同一 DOCX 重复转换/重复导入 ID 稳定，
        不依赖转换后 PDF 的文件哈希；与 PDF 来源天然隔离）
    同页重复题号 → 第 2+ 次出现追加 -rN 后缀（occurrence 按 marks 文档顺序计数）
    """
    if source_type == "DOCX" and source_sha:
        prefix = f"Q-DOCX-{source_sha[:8]}"
    else:
        sha = hashlib.sha256(pdf_path.read_bytes()).hexdigest()[:8]
        prefix = f"Q-PDF-{sha}"
    clean_tag = tag.replace("．", "").replace(".", "").strip()
    suffix = f"-r{occurrence}" if occurrence > 1 else ""
    return f"{prefix}-p{page_idx}-{clean_tag}{suffix}"


def import_pdf(pdf_path: str, output_dir: str = "",
               source_type: str = "PDF", source_file: str = "", source_sha: str = "") -> dict:
    """导入一份 PDF（原生或 DOCX 转换产物），识别全部题目，生成题目清单和单题资产。

    来源身份（E3-03B）：
    - 默认 source_type="PDF"：行为与既往完全一致，ID 锚定本 PDF 哈希
    - source_type="DOCX"：传入原始 DOCX 的 source_sha（SHA-256 十六进制）与
      source_file（DOCX 文件名）；ID 锚定原始 DOCX（Q-DOCX-...），source_file 记录
      DOCX 名而非转换后 PDF 名——同一 DOCX 重新转换后导入，题目 ID 保持稳定

    去重策略（E3-02 修复 seen_tags 静默漏题）：
    - 非答案区的题号一律保留——分节重编号 / 同页重复编号均为独立真实题目
      （同页同题号的第 2+ 次出现 ID 追加 -rN 后缀）
    - 答案区（参考答案/试题解析标题之后）的题号不提取为题目，
      记录 anomaly 交由人工审核——不静默删除
    - 保留的重复题号同样记录提示性 anomaly，供人工确认非答案区重复
    """
    from src.pdf_runtime import enabled,run,limits
    if enabled():
        return run('extract',{'source':str(pdf_path),'output':str(output_dir),
            'source_type':source_type,'source_file':source_file,'source_sha':source_sha})['result']
    from src.content_files import verified_pdf,ContentError
    verified_pdf(pdf_path)
    pdf_path = Path(pdf_path)
    if not pdf_path.exists():
        return {"error": f"文件不存在: {pdf_path}"}
    out_dir = Path(output_dir) if output_dir else ASSETS_DIR
    if not out_dir.exists():
        out_dir.mkdir(parents=True)
    # One immutable attempt directory; re-import never overwrites an approved asset.
    out_dir=out_dir/('import_'+uuid.uuid4().hex)
    out_dir.mkdir(mode=0o750)

    doc = pymupdf.open(str(pdf_path))
    marks = find_question_markers(doc)
    if len(marks)>limits().questions:
        doc.close();raise ContentError('源文件题目数量超过处理上限，需拆分后核对')
    if not marks:
        doc.close()
        return {"error": "未识别到任何题目标记", "markers": 0}

    answer_zone = find_answer_zone(doc)

    def _in_answer_zone(pi: int, y0: float) -> bool:
        if answer_zone is None:
            return False
        api, ay = answer_zone
        return pi > api or (pi == api and y0 >= ay)

    # 提取每道题
    questions = []
    anomalies = []
    occurrences = {}  # (page_idx, clean_tag) -> 该页该题号已出现次数
    for mi, (pi, bbox, tag_text) in enumerate(marks):
        tag = tag_text.strip()
        # 答案区：不提取为题目，记录 anomaly 交人工审核（不静默删除）
        if _in_answer_zone(pi, bbox[1]):
            anomalies.append({
                "tag": tag, "page": pi, "type": "answer_zone_skipped",
                "note": "题号位于参考答案/解析区，未提取为题目；如需保留请人工处理",
            })
            continue
        # 同页重复题号：保留为独立题目（不凭题号相同删除）
        clean = tag.replace("．", "").replace(".", "").strip()
        occ = occurrences.get((pi, clean), 0) + 1
        occurrences[(pi, clean)] = occ
        if occ > 1:
            anomalies.append({
                "tag": tag, "page": pi, "type": "duplicate_tag_kept",
                "note": f"同页第 {occ} 次出现，已保留为独立题目（ID 后缀 -r{occ}）；"
                        f"请人工确认为分节重编号的真实题目而非答案区重复",
            })
        try:
            crop = extract_question(doc, tag, "auto", mark_idx=mi)
            q = Question(
                qid=make_qid(pdf_path, crop.page_idx, tag, occ,
                             source_type=source_type, source_sha=source_sha),
                source_type=source_type,
                source_file=source_file or pdf_path.name,
                original_no=tag,
                source_pdf=str(pdf_path),
                crop=crop,
                content_height_pt=crop.height,
                occurrence=occ,question_no=int(re.match(r'\d+',tag).group()) if re.match(r'\d+',tag) else None,
                validation_version=1,anomaly_codes=question_risks(doc,marks,mi,crop),
            )
            # 跨页检测（当前仅支持单页）
            if crop.cross_page:
                q.review_status = "pending"
                q.review_note = "跨页题目，V1 不支持自动处理，需人工审核"
                anomalies.append({"qid": q.qid, "type": "cross_page", "note": q.review_note})
            # 生成单题资产
            for code in q.anomaly_codes:
                anomalies.append({'qid':q.qid,'type':code,'blocking':True,'note':'自动处理不支持该版式，需人工核验完整原页'})
            asset_path = out_dir / f"{q.qid}.pdf"
            adoc = pymupdf.open()
            apage = adoc.new_page(width=doc[crop.page_idx].rect.width, height=max(842,60+crop.height))
            apage.show_pdf_page(
                pymupdf.Rect(0,60,doc[crop.page_idx].rect.width,60+crop.height),doc,crop.page_idx,
                clip=pymupdf.Rect(0,crop.y_start,doc[crop.page_idx].rect.width,crop.y_end))
            adoc.save(str(asset_path))
            adoc.close()
            if sum(p.stat().st_size for p in out_dir.iterdir() if p.is_file())>limits().output_bytes:
                raise ContentError('题目资产总量超过处理上限，需拆分文件后核对')
            q.asset_pdf = str(asset_path)
            q.asset_sha256=hashlib.sha256(asset_path.read_bytes()).hexdigest();q.asset_bytes=asset_path.stat().st_size
            row=q.to_dict()
            row['source_anchor']={'page_idx':pi,'bbox':list(bbox),'label':tag}
            questions.append(row)
        except ContentError:
            doc.close();raise
        except Exception as e:
            anomalies.append({"tag": tag, "type": "extraction_error", "note": str(e)[:150]})

    # Content before the first identifiable question cannot be silently discarded
    # as a cover page. Known answer pages and explicit headers are separate.
    from src.extractors import _visible_objects
    for page_index in range(marks[0][0]):
        if answer_zone and page_index>=answer_zone[0]:continue
        if any(_visible_objects(doc[page_index])):
            anomalies.append({'type':'unassigned_content_page','page':page_index,'blocking':True,
                              'note':'存在无题号且无法可靠归属的页面，整份内容需人工核验'})
    blocking=any(a['type'] in ('extraction_error','unassigned_content_page') for a in anomalies)
    if blocking:
        for q in questions:
            q['anomaly_codes']=list(dict.fromkeys([*q['anomaly_codes'],'document_extraction_incomplete']))
            q['is_anomaly']=True;q['review_status']='pending'
    doc.close()
    if not questions:
        return {'error':'未得到可完整登记的题目，需人工核验原页','anomalies':anomalies,'markers':len(marks)}
    return {"schema_version":2,"questions": questions, "anomalies": anomalies, "total": len(questions),
            'requires_manual':blocking or any(q['is_anomaly'] for q in questions),
            "source_file": pdf_path.name}


def main():
    parser = argparse.ArgumentParser(description="导入原生 PDF 并识别题目")
    parser.add_argument("pdf_path", help="PDF 文件路径")
    parser.add_argument("--output-dir", default="", help="输出目录（默认 data/assets/）")
    parser.add_argument("--save-json", default="", help="保存题目清单 JSON 的路径")
    args = parser.parse_args()

    result = import_pdf(args.pdf_path, args.output_dir)
    if "error" in result:
        print(f"❌ {result['error']}")
        sys.exit(1)

    print(f"✅ 识别到 {result['total']} 道题目")
    for q in result["questions"]:
        print(f"  {q['qid']:<30} {q['original_no']:<8} 高{q['content_height_pt']:>6.1f}pt "
              f"H={q['template_height']:>6.1f}pt 资产={Path(q['asset_pdf']).name}")
    if result["anomalies"]:
        print(f"\n⚠️ {len(result['anomalies'])} 个异常需人工审核:")
        for a in result["anomalies"]:
            print(f"  {a.get('qid', a.get('tag'))}: {a['type']} — {a['note']}")
    if args.save_json:
        Path(args.save_json).write_text(json.dumps(result, ensure_ascii=False, indent=2))
        print(f"\n题目清单已保存: {args.save_json}")


if __name__ == "__main__":
    main()
