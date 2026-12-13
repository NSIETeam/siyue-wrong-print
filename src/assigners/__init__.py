"""基于长度的模板分配 + 顺序保序分页（从 e2_p5_assign 迁移）"""
from src.config import C_DOUBLE, C_SINGLE
from src.models import Question
import math


def classify(h: float, threshold: float, override: str = "auto", *,
             double_capacity: float = C_DOUBLE, single_capacity: float = C_SINGLE) -> tuple[str, str]:
    if (not all(math.isfinite(v) for v in (h, threshold, double_capacity, single_capacity))
            or h<=0 or not 0<threshold<=double_capacity<=single_capacity):
        return 'reject','题目高度/阈值无效，未生成PDF'
    if override not in ('auto','single','double'):return 'reject','未知模板类型'
    if h>single_capacity:return 'manual',f'题目超出单题容量 {single_capacity:g}pt，需人工处理'
    if override == "single":
        return "single", "人工强制单题"
    if override == "double":
        if h <= double_capacity:
            return "double", f"人工强制双题（余量 {double_capacity - h:.1f}pt）"
        return "reject", f"强制双题被拒: H={h:.1f} > {double_capacity:g}"
    return ("double" if h <= threshold else "single"), "auto"


def plan(questions: list[Question], threshold: float,
         overrides: dict[str, str] | None = None, *,
         double_capacity: float = C_DOUBLE, single_capacity: float = C_SINGLE,
         continuation_capacity: float | None = None) -> tuple[list[dict], list[dict]]:
    """顺序保序分页。返回 (pages, errors)。

    05-C 配对规则（用户业务约定）：
    - 双题模板题按原始顺序优先两两配对；**只有最后一道**双题题找不到配对对象时
      才允许留下一个空题位（half 页）。
    - 被单题/超长题打断的孤立双题题**不得落成中间半页**（违规空位）——
      改用单题模板独占整页（type=single，正解与错因空间更大），并在 note 记录原因；
      是否改为「跨单题/分组边界继续配对」属备选策略，需用户确认后另行实现。
    - 单题模板独占一页；超长题（manual）明确阻断，待人工处理。
    """
    overrides = overrides or {}
    classes, errors = [], []
    for q in questions:
        override = overrides.get(q.qid, q.override_template)
        tpl, note = classify(q.template_height, threshold, override,
                             double_capacity=double_capacity, single_capacity=single_capacity)
        if (tpl == 'manual' and continuation_capacity is not None and override in ('auto', 'single')
                and math.isfinite(continuation_capacity) and single_capacity < q.template_height <= continuation_capacity):
            tpl, note = 'continued', '整题内容页及独立正解续页；未拆分题目内容'
        if tpl in ("reject","manual"):
            errors.append({"qid": q.qid, "error": note,"code":"needs_manual" if tpl=='manual' else 'invalid_layout'})
        else:
            classes.append((q, tpl, note))
    pages, buf = [], []
    for q, tpl, _ in classes:
        if tpl in ("single", "continued"):
            if buf:
                # 05-C：被单题隔断的孤立双题题 → 升单题模板独占页（消除中间空位）
                pages.append({"type": "single", "questions": buf[:], "half": False,
                              "note": "双题题被单题隔断，升单题模板独占页（避免中间空题位）"})
                buf = []
            pages.append({"type": tpl, "questions": [q], "half": False})
        elif tpl == "double":
            buf.append(q)
            if len(buf) == 2:
                pages.append({"type": "double", "questions": buf[:], "half": False})
                buf = []
        else:
            errors.append({'qid':q.qid,'error':'未知分页类型，未生成PDF'})
    if buf:
        # 流末落单的双题题：唯一允许的空题位（half）
        pages.append({"type": "double", "questions": buf[:], "half": True,
                      "note": "最后一道双题题，无配对对象（允许的空题位）"})
    return pages, errors
