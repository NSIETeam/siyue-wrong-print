"""One explicit JSON contract for native import, DB import and legacy CLI."""
import json
from pathlib import Path
import pymupdf
from src.models import Question


def read_questions(path):
    from src.pdf_runtime import enabled,run,question_from_worker
    if enabled():return [question_from_worker(row) for row in run('manifest',{'path':str(path)})['questions']]
    data=json.loads(Path(path).read_text())
    version=data.get('schema_version',0) if isinstance(data,dict) else 0
    if version not in (0,2):raise ValueError('不支持的题目JSON版本')
    raw=data['questions'] if isinstance(data,dict) and 'questions' in data else data
    if isinstance(raw,dict):
        rows=[]
        for key,value in raw.items():
            if not isinstance(value,dict) or value.get('qid')!=key:raise ValueError('旧格式qid键与题目身份不一致')
            rows.append(value)
    elif isinstance(raw,list):rows=raw
    else:raise ValueError('questions必须是列表或以qid为键的对象')
    out=[];identities=set()
    for row in rows:
        if version==2 and any(key not in row for key in ('validation_version','crop_metadata','anomaly_codes','is_anomaly')):
            raise ValueError('新版题目缺少结构化完整性字段')
        question=Question.from_dict(row)
        if not question.qid or (question.source_pdf,question.qid) in identities:raise ValueError('题目身份为空或重复')
        identities.add((question.source_pdf,question.qid))
        if question.validation_version not in (0,1):raise ValueError('不支持的完整性检查版本')
        if question.validation_version==0:
            # Old fields are not proof of completeness: re-evaluate the real source.
            from src.extractors import find_question_markers,extract_question,question_risks
            with pymupdf.open(question.source_pdf) as doc:
                marks=find_question_markers(doc)
                candidates=[i for i,m in enumerate(marks) if m[0]==question.crop.page_idx and question.crop.y_start<=m[1][1]<question.crop.y_end]
                if len(candidates)!=1:question.anomaly_codes.append('legacy_geometry_unverified')
                else:
                    index=candidates[0];expected=extract_question(doc,marks[index][2],'auto',mark_idx=index)
                    question.anomaly_codes.extend(question_risks(doc,marks,index,expected))
                    if question.crop.y_end+.2<expected.y_end:question.anomaly_codes.append('legacy_crop_truncated')
            if '内容不完整' in question.review_note or '跨页' in question.review_note:
                question.anomaly_codes.append('legacy_reported_anomaly')
            question.validation_version=1
        question.anomaly_codes=list(dict.fromkeys(question.anomaly_codes))
        out.append(question)
    return out
