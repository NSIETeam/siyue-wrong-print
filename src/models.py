"""统一题目数据结构（Word/PDF 双管线汇合点；为 PostgreSQL 预留接口）"""
from __future__ import annotations
from dataclasses import dataclass, field, asdict
from typing import Optional
import math


@dataclass
class CropRegion:
    """题目在源 PDF 中的裁切区域。跨页题预留 pages 列表（当前仅支持单页）。"""
    page_idx: int = 0
    y_start: float = 0.0
    y_end: float = 0.0
    # 跨页扩展（V1 不实现，预留接口）
    cross_page: bool = False
    extra_pages: list = field(default_factory=list)  # [(page_idx, y_start, y_end), ...]

    def validate(self, document=None):
        for page,y0,y1 in [(self.page_idx,self.y_start,self.y_end),*self.extra_pages]:
            if type(page) is not int or page < 0 or any(type(v) not in (int,float) or not math.isfinite(v) for v in (y0,y1)) or not 0 <= y0 < y1:
                raise ValueError('裁切页码/坐标必须有限、非空且有序')
            if document is not None and (page >= len(document) or y1 > document[page].rect.height):
                raise ValueError('裁切超出源页面范围')

    @property
    def height(self) -> float:
        return self.y_end - self.y_start

    def to_list(self) -> list:
        """JSON 序列化格式（与既有 questions.json 兼容）"""
        return [self.page_idx, round(self.y_start, 1), round(self.y_end, 1)]


@dataclass
class Question:
    """统一题目实体——两种来源（DOCX/PDF）在 此汇合。"""
    qid: str                          # 唯一 ID（如 Q-PDF-S43-C1）
    source_type: str                  # "DOCX" | "PDF"
    source_file: str                  # 原始文件名
    original_no: str                  # 原题号（"第1题" / "测5"）
    source_pdf: str                   # 源 PDF 路径（DOCX→WPS 转换后 / 原生 PDF）
    crop: CropRegion                  # 裁切区域
    content_height_pt: float          # 源坐标系内容高度
    asset_pdf: str = ""               # 单题独立 PDF 路径
    # 组卷时计算
    template_height: float = 0.0      # content_height_pt × SCALE
    # 审核状态
    review_status: str = "pending"    # pending / approved / rejected
    review_note: str = ""             # 人工审核备注（跨页/异常等）
    # 人工覆盖
    override_template: str = "auto"   # auto / single / double
    occurrence: int = 1
    question_no: Optional[int] = None
    source_kind: str = "other"
    source_label: str = ""  # Frozen session-material label; never used as identity.
    anomaly_codes: list[str] = field(default_factory=list)
    validation_version: int = 0  # 0=legacy; never silently interpreted as checked.
    asset_sha256: str = ""
    asset_bytes: int = 0
    # A generation freezes verified input bytes before any page rendering.
    render_pdf: Optional[bytes] = field(default=None,repr=False)
    render_page: int = 0
    render_rect: Optional[tuple] = None

    def __post_init__(self):
        if not self.template_height:
            from src.config import SCALE
            self.template_height = round(self.content_height_pt * SCALE, 1)

    def to_dict(self) -> dict:
        d = asdict(self)
        for key in ('render_pdf','render_page','render_rect'):d.pop(key,None)
        d["crop"] = self.crop.to_list()
        d['crop_metadata']={'cross_page':self.crop.cross_page,'extra_pages':self.crop.extra_pages}
        d['is_anomaly']=bool(self.anomaly_codes or self.crop.cross_page or self.crop.extra_pages)
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Question":
        if isinstance(d,dict) and d.get('validation_version')==1 and any(key not in d for key in ('crop_metadata','anomaly_codes','is_anomaly')):
            raise ValueError('已声明新版完整性格式但缺少必需字段')
        if not isinstance(d,dict) or not isinstance(d.get('crop'),(list,tuple)) or len(d['crop'])!=3:
            raise ValueError('题目必须包含三项crop数组')
        meta=d.get('crop_metadata',{})
        if not isinstance(meta,dict) or type(meta.get('cross_page',False)) is not bool:
            raise ValueError('crop_metadata格式错误')
        crop = CropRegion(page_idx=d["crop"][0], y_start=d["crop"][1], y_end=d["crop"][2],
                          cross_page=meta.get('cross_page',False),extra_pages=meta.get('extra_pages',[]))
        import pymupdf
        with pymupdf.open(d['source_pdf']) as source:crop.validate(source)
        codes=d.get('anomaly_codes',[])
        if not isinstance(codes,list) or any(not isinstance(c,str) or not c for c in codes):raise ValueError('异常代码必须为字符串列表')
        codes=list(dict.fromkeys(codes))
        if crop.cross_page or crop.extra_pages:codes=list(dict.fromkeys([*codes,'cross_page']))
        if d.get('is_anomaly') is True and not codes:codes.append('unspecified_anomaly')
        if 'is_anomaly' in d and type(d['is_anomaly']) is not bool:raise ValueError('is_anomaly必须为布尔值')
        for name in ('content_height_pt','template_height'):
            if name in d and (type(d[name]) not in (int,float) or not math.isfinite(d[name]) or d[name] < 0):raise ValueError('题目高度必须有限且非负')
        if type(d.get('occurrence',1)) is not int or d.get('occurrence',1)<1:raise ValueError('occurrence必须为正整数')
        if d.get('question_no') is not None and (type(d['question_no']) is not int or d['question_no']<1):raise ValueError('question_no必须为正整数')
        if d.get('review_status','pending') not in ('pending','approved','rejected') or d.get('override_template','auto') not in ('auto','single','double'):raise ValueError('审核/模板枚举无效')
        if d.get('source_type') not in ('PDF','DOCX'):raise ValueError('source_type无效')
        if d.get('source_kind','other') not in ('pretest','classroom_test','handout','other'):raise ValueError('source_kind无效')
        return cls(
            qid=d["qid"], source_type=d["source_type"], source_file=d["source_file"],
            original_no=d["original_no"], source_pdf=d["source_pdf"], crop=crop,
            content_height_pt=d["content_height_pt"], asset_pdf=d.get("asset_pdf", ""),
            review_status=d.get("review_status", "pending"),
            review_note=d.get('review_note',''),template_height=d.get('template_height',0),
            override_template=d.get("override_template", "auto"),
            occurrence=d.get('occurrence',1),question_no=d.get('question_no'),source_kind=d.get('source_kind','other'),
            anomaly_codes=codes,validation_version=d.get('validation_version',0),
            asset_sha256=d.get('asset_sha256',''),asset_bytes=d.get('asset_bytes',0),
        )


@dataclass
class StudentErrorSet:
    """一名学生的一组错题。"""
    student_name: str
    date: str
    question_ids: list[str]           # 按顺序的题目 ID 列表
    threshold_ratio: float = 0.85    # 模板分配阈值（可配置）
    overrides: dict = field(default_factory=dict)  # {qid: "single"/"double"}
