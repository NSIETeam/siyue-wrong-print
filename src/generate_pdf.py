#!/usr/bin/env python3
"""入口 B：根据题目 ID 生成个人错题 PDF
用法：python -m src.generate_pdf --student 罗鸿博 --questions questions.json --threshold 0.85
"""
import argparse
import json
import sys
from pathlib import Path

from src.models import Question
from src.composers import compose_student_pdf
from src.config import C_DOUBLE


def load_questions(json_path: str) -> list[Question]:
    """从 JSON 加载题目列表（兼容 e2_p5/questions_p5.json 格式）。"""
    from src.question_manifest import read_questions
    return read_questions(json_path)


def select_questions(questions: list[Question], qids: str) -> list[Question]:
    """An explicit selection must be complete, unique and in requested order."""
    if not qids:
        return questions
    selected = [qid.strip() for qid in qids.split(',')]
    by_id = {q.qid: q for q in questions}
    if (any(not qid for qid in selected) or len(selected) != len(set(selected))
            or any(qid not in by_id for qid in selected)):
        raise ValueError('题目选择含缺失、重复或不存在的 ID，未生成 PDF')
    return [by_id[qid] for qid in selected]


def main():
    parser = argparse.ArgumentParser(description="生成个人错题 PDF")
    parser.add_argument("--student", required=True, help="学生姓名")
    parser.add_argument("--questions", required=True, help="题目 JSON 文件路径")
    parser.add_argument("--qids", default="", help="题目 ID 列表（逗号分隔，空=全部按注册顺序）")
    parser.add_argument("--threshold", type=float, default=0.85, help="模板分配阈值（默认 0.85）")
    parser.add_argument("--override", default="", help="人工覆盖 JSON：{\"qid\":\"single\"}")
    parser.add_argument("--output", default="", help="输出 PDF 路径")
    args = parser.parse_args()

    all_questions = load_questions(args.questions)
    questions = select_questions(all_questions, args.qids)

    overrides = json.loads(args.override) if args.override else {}
    threshold = round(C_DOUBLE * args.threshold, 1)

    result = compose_student_pdf(questions, args.student, args.threshold, overrides, args.output)
    if result["errors"]:
        print("❌ 分配错误:")
        for e in result["errors"]:
            print(f"  {e.get('qid','所选题目')}: {e['error']}")
        sys.exit(1)

    print(f"✅ 已生成: {result['pdf_path']}（{result['pages']} 页）")
    print("分页计划:")
    for i, p in enumerate(result["page_plan"]):
        qs = " + ".join(q.original_no for q in p["questions"])
        print(f"  p{i+1}: {p['type']:<7} {qs}{'（下半空白）' if p.get('half') else ''}")


if __name__ == "__main__":
    main()
