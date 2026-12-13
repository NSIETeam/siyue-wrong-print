"""组卷：按分页计划生成最终 A4 PDF（含压缩、渲染）"""
from pathlib import Path
from dataclasses import replace
import pymupdf
from src.config import PDF_SAVE_OPTS
from src.templates import (TemplateRenderer, PERSONAL_DOUBLE_CAPACITY, PERSONAL_SINGLE_CAPACITY,
                           PERSONAL_CONTINUED_CAPACITY, LayoutError)
from src.assigners import plan
from src.pdf_layout import (LEGACY_RENDER_VERSION, CURRENT_RENDER_VERSION, SUPPORTED_RENDER_VERSIONS,
                            PERSONAL_RENDER_VERSIONS, MATERIAL_RENDER_VERSION, FIT_RENDER_VERSIONS)


def _layout_failure(error):
    return {'qid': error.qid, 'stage': error.stage, 'code': error.code, 'error': str(error)}


def compose_student_pdf(questions: list, student_name: str, threshold_ratio: float = 0.85,
                        overrides: dict | None = None, output_path: str = "",
                        skip_review: bool = False, *, render_version=LEGACY_RENDER_VERSION,
                        lesson_label=None) -> dict:
    """统一入口 B：根据题目列表生成个人错题 PDF。
    skip_review=False（默认）：拒绝 review_status != "approved" 的题目
    skip_review=True（测试模式）：跳过审核检查
    返回 {"pdf_path", "pages", "page_plan", "errors"}
    """
    from src.config import C_DOUBLE
    from src.pdf_runtime import enabled,compose,limits
    if render_version not in SUPPORTED_RENDER_VERSIONS:
        raise ValueError('不支持的PDF排版版本，未替换历史模板')
    if enabled():
        if skip_review:raise ValueError('API处理不得跳过审核')
        return compose(questions,student_name,threshold_ratio,overrides,output_path,
                       render_version=render_version,lesson_label=lesson_label)

    # 审核状态检查（正式模式必须 approved）
    if not skip_review:
        unapproved = [q.qid for q in questions if q.review_status != "approved"]
        if unapproved:
            return {"pdf_path": "", "pages": 0, "page_plan": [],
                    "errors": [{"qid": qid, "error": f"题目未审核通过（状态: {next(q.review_status for q in questions if q.qid == qid)}），使用 skip_review=True 可跳过（测试模式）"} for qid in unapproved]}

    from src.content_files import freeze_question, ContentError
    if not questions:
        return {"pdf_path":"","pages":0,"page_plan":[],"errors":[{"error":"没有题目，未生成空白PDF"}]}
    try:
        # Freeze every selected input before rendering any page. No DB locks here.
        for question in questions:freeze_question(question)
        tpl = TemplateRenderer(student_name=student_name,render_version=render_version,lesson_label=lesson_label)
    except (ContentError,ValueError,TypeError) as error:
        return {"pdf_path":"","pages":0,"page_plan":[],"errors":[{"error":str(error)}]}
    if render_version in PERSONAL_RENDER_VERSIONS:
        # Reuse the established order/pair/last-empty-slot rules with actual
        # normalised vector heights. Never mutate persisted source metadata.
        try:
            planning = [replace(q, template_height=tpl.layout(q).height) for q in questions]
        except LayoutError as error:
            return {'pdf_path': '', 'pages': 0, 'page_plan': [], 'errors': [_layout_failure(error)]}
        threshold = round(PERSONAL_DOUBLE_CAPACITY * threshold_ratio, 1)
        pages_plan, errors = plan(planning, threshold, overrides,
                                 double_capacity=PERSONAL_DOUBLE_CAPACITY,
                                 single_capacity=PERSONAL_SINGLE_CAPACITY,
                                 continuation_capacity=PERSONAL_CONTINUED_CAPACITY if render_version in FIT_RENDER_VERSIONS else None)
    else:
        threshold = round(C_DOUBLE * threshold_ratio, 1)
        pages_plan, errors = plan(questions, threshold, overrides)
    expected_pages = sum(2 if p['type'] == 'continued' else 1 for p in pages_plan)
    if expected_pages>limits().pages:raise ContentError('打印PDF页数超过处理上限，未发布')
    if errors:
        return {"pdf_path": "", "pages": 0, "page_plan": pages_plan, "errors": errors}
    if [q.qid for p in pages_plan for q in p['questions']] != [q.qid for q in questions]:
        return {'pdf_path': '', 'pages': 0, 'page_plan': [], 'errors': [
            {'stage': 'layout', 'code': 'layout_identity_mismatch', 'error': '分页题目身份或顺序不一致，未发布文件'}]}

    final = pymupdf.open()
    try:
        for p in pages_plan:
            if p['type']=='single' and len(p['questions'])==1:
                d,ov=tpl.build_single(p['questions'][0])
            elif p['type']=='double' and 1<=len(p['questions'])<=2:
                d,ov=tpl.build_double(p['questions'][0],p['questions'][1] if len(p['questions'])==2 else None)
            elif p['type']=='continued' and len(p['questions'])==1 and render_version in FIT_RENDER_VERSIONS:
                d,ov=tpl.build_continued(p['questions'][0])
            else:
                raise ContentError('未知或人工分页类型，需人工处理；未生成PDF')
            if ov:raise ContentError('题目超出模板，未发布半成品')
            start_page = len(final) + 1
            final.insert_pdf(d);d.close()
            if render_version in FIT_RENDER_VERSIONS:
                p['start_page'], p['end_page'] = start_page, len(final)
    except (ContentError,ValueError,TypeError) as error:
        final.close()
        return {"pdf_path":"","pages":0,"page_plan":pages_plan,
                "errors":[_layout_failure(error) if isinstance(error, LayoutError) else {"error":str(error)}]}
    if len(final) != expected_pages:
        final.close()
        raise ContentError('分页页数与实际输出不一致，未发布文件')

    if not output_path:
        output_path = f"{student_name}_错题集.pdf"
    final.save(output_path, **PDF_SAVE_OPTS)
    final.close()
    doc = pymupdf.open(output_path)

    # 渲染预览
    out_dir = Path(output_path).parent
    for i, pg in enumerate(doc):
        if pg.rect.width*pg.rect.height*(150/72)**2>limits().pixels:raise ContentError('打印预览像素超过处理上限')
        pg.get_pixmap(dpi=150).save(str(out_dir / f"page_{i+1}.png"))
        if sum(p.stat().st_size for p in out_dir.iterdir() if p.is_file())>limits().output_bytes:
            doc.close();raise ContentError('本次打印PDF与预览总量超过处理上限，未发布')

    count=doc.page_count;doc.close()
    result = {"pdf_path": output_path, "pages": count,
              "page_plan": pages_plan, "errors": []}
    if render_version in PERSONAL_RENDER_VERSIONS:
        result['render_version'] = render_version
        result['layout'] = [{'qid': q.qid, **vars(tpl.layout(q))} for q in questions]
    return result
