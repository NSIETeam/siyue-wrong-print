"""Pydantic Schema（阶段 03A）——接口字段类型明确，与数据库服务层输出对齐"""
from __future__ import annotations

from datetime import date
import uuid
from typing import Annotated, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

ReviewStatus = Literal["pending", "approved", "rejected"]
AnswerResult = Literal["correct", "wrong", "incomplete"]


# ---------- 基础目录 ----------
class CourseCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(..., min_length=1, max_length=128, pattern=r".*\S.*", description="课程唯一编码（如 2026-初一秋-S）")
    grade: str = Field(min_length=1,max_length=64,pattern=r".*\S.*")
    term: str = Field(min_length=1,max_length=64,pattern=r".*\S.*")
    track: str = Field(min_length=1,max_length=64,pattern=r".*\S.*")


class LessonCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lesson_no: int = Field(..., strict=True, gt=0, le=1000000)
    title: str = Field(default="",max_length=256)


class KlassCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    default_campus_id: int = Field(strict=True,gt=0,le=9223372036854775807)
    course_id: int | None = Field(default=None,strict=True,gt=0,le=9223372036854775807)
    request_key: uuid.UUID | None = None
    name: str = Field(..., min_length=1,max_length=128,pattern=r".*\S.*")


class StudentCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_key: uuid.UUID | None = None
    name: str = Field(..., min_length=1,max_length=128,pattern=r".*\S.*")
    student_no: Optional[str] = Field(default=None,max_length=64)


class StudentUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    """原地更新（不删除重建）；active=false 表示移出班级（软停用，保留历史）"""
    name: Optional[str] = Field(default=None,min_length=1,max_length=128,pattern=r".*\S.*")
    student_no: Optional[str] = Field(default=None,max_length=64)
    active: Optional[bool] = None


class CourseOut(BaseModel):
    id: int
    code: str
    grade: str
    term: str
    track: str


class LessonOut(BaseModel):
    id: int
    course_id: int
    lesson_no: int
    title: Optional[str] = None


class KlassOut(BaseModel):
    default_campus_id: int | None = None
    id: int
    course_id: int
    name: str
    active: bool


class StudentOut(BaseModel):
    id: int
    klass_id: int
    name: str
    student_no: Optional[str] = None
    active: bool


class SessionOut(BaseModel):
    lesson_no: int | None = None
    title: str | None = None
    campus_id: int | None = None
    id: int
    klass_id: int
    lesson_id: int
    session_date: date
    status: Literal["prepared", "grading", "completed"]


class KlassLessonCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    lesson_no: int = Field(strict=True,gt=0,le=1000000)
    title: str = Field(min_length=1,max_length=256,pattern=r".*\S.*")
    request_key: uuid.UUID | None = None


class SessionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    campus_id: int | None = Field(default=None,strict=True,gt=0)
    lesson_id: int = Field(..., strict=True,gt=0,le=9223372036854775807,description="讲次 ID（必须与班级同课程体系）")
    session_date: date


# ---------- 目录维护（04-R1.5 P1：教务自主编辑，全部原地更新不删除重建） ----------
class CourseUpdate(BaseModel):
    """课程业务属性修改（code 为幂等/身份锚点，不接受修改——传入未知字段 422 拒绝）"""
    model_config = ConfigDict(extra="forbid")

    grade: Optional[str] = Field(default=None,min_length=1,max_length=64,pattern=r".*\S.*")
    term: Optional[str] = Field(default=None,min_length=1,max_length=64,pattern=r".*\S.*")
    track: Optional[str] = Field(default=None,min_length=1,max_length=64,pattern=r".*\S.*")


class LessonUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Optional[str] = Field(default=None,max_length=256)


class KlassUpdate(BaseModel):
    default_campus_id: int | None = Field(default=None,strict=True,gt=0)
    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = Field(default=None,min_length=1,max_length=128,pattern=r".*\S.*")


class DocumentMove(BaseModel):
    """文档讲次归属更正（受控：存在历史关联时拒绝）"""
    model_config = ConfigDict(extra="forbid")

    lesson_id: int = Field(strict=True,gt=0,le=9223372036854775807)


# ---------- 题库 ----------
class DocumentOut(BaseModel):
    id: int
    lesson_id: int
    source_kind: str
    file_type: str
    original_name: str
    convert_status: str
    status: str
    question_count: int


class QuestionOut(BaseModel):
    id: int
    qid: str
    source_document_id: int
    original_no: str
    question_no: Optional[int] = None
    page_idx: int
    review_status: ReviewStatus
    review_note: Optional[str] = None
    is_anomaly: bool
    status: str
    content_token: Optional[str] = None
    review_category: Optional[Literal['automatic','manual','repair']] = None
    review_source: Optional[str] = None
    detection: Optional[dict] = None
    content_approved: bool = False
    manual_override: bool = False
    requires_manual_confirmation: bool = False
    technical_printable: Optional[bool] = None
    technical_blocked_reason: Optional[str] = None
    can_confirm: bool = False
    confirmation_blocked_reason: Optional[str] = None
    integrity_verified: bool = False
    current_evidence: Optional[dict] = None
    source_page_idx: Optional[int] = None
    source_page_url: Optional[str] = None
    crop_regions: list[dict] = Field(default_factory=list)
    original_pdf_url: Optional[str] = None


class CropOut(BaseModel):
    seq: int
    page_idx: int
    y_start: float
    y_end: float


class QuestionDetail(QuestionOut):
    crop: Optional[CropOut] = None
    content_height_pt: Optional[float] = None
    template_height_pt: Optional[float] = None
    override_template: str
    asset_url: Optional[str] = None       # 受控预览资源地址（存在资产时）
    asset_version: Optional[int] = None
    preview_url: Optional[str] = None
    content_error: Optional[str] = None


class ReviewUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: ReviewStatus
    note: str = Field("",max_length=1000)
    content_token: Optional[str] = Field(None,pattern='^[0-9a-f]{64}$')
    manual_confirm: bool = False
    resolve_anomaly: bool = Field(
        False, description="旧兼容字段，不能单独解除异常。疑似题须以当前内容token人工确认，"
                           "可确认机器内容判断；实际文件缺失、损坏、身份或生成问题仍阻止打印。")


class DocumentExtractionRepair(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document_token: str = Field(pattern='^[0-9a-f]{64}$')


# ---------- 课堂作答 ----------
class RosterEntry(BaseModel):
    student_id: int
    name: str
    student_no: Optional[str] = None
    active: bool = True  # 兼容字段：历史名单保留，当前批改资格使用student.active。
    attendance: Literal["present", "absent", "temporary_in"]
    note: Optional[str] = None


class AttendanceUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    """当堂考勤修改（阶段 08）：仅 present/absent 切换；temporary_in 由加旁听端点产生。"""
    attendance: Literal["present", "absent"]
    note: Optional[str] = None


PositiveGradingId = Annotated[int, Field(strict=True, gt=0, le=9223372036854775807)]


class ParticipantAdd(BaseModel):
    model_config = ConfigDict(extra="forbid")
    """当堂临时加入（旁听）：学生须有效存在；重复加入不覆盖现有记录。"""
    student_id: PositiveGradingId
    note: Optional[str] = None


class AnswerIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    student_id: PositiveGradingId
    question_id: PositiveGradingId
    result: AnswerResult


class AnswerOut(BaseModel):
    question_id: int
    qid: str
    original_no: str
    result: AnswerResult


class FinalizeIn(BaseModel):
    """排空保存并二次确认后的题目快照；不是客户端时间戳或新版本模型。"""
    model_config = ConfigDict(extra="forbid")
    confirmed_question_ids: list[PositiveGradingId]
    confirmed_unmarked_ids: list[PositiveGradingId]

    @model_validator(mode="after")
    def unique_confirmed_ids(self):
        for ids in (self.confirmed_question_ids,self.confirmed_unmarked_ids):
            if len(ids) != len(set(ids)):
                raise ValueError("确认题目ID不得重复")
        if not set(self.confirmed_unmarked_ids).issubset(self.confirmed_question_ids):
            raise ValueError("确认补正确集合必须属于完整题目集合")
        return self


class FinalizeOut(BaseModel):
    supplemented: int = Field(..., description="完成批改补记 correct 的题数")
    session_status: str


class WrongQuestionOut(BaseModel):
    question_id: int
    qid: str
    error_label: Literal["wrong", "incomplete"]
    original_no: Optional[str] = None
    source_kind: Optional[str] = None   # 04-R3：分组展示（课前测/课堂训练）
    document_name: Optional[str] = None


# ---------- 历史与打印 ----------
class HistoryEntryOut(BaseModel):
    question_id: int
    qid: str
    original_no: str
    error_label: Literal["wrong", "incomplete"]
    session_id: int
    session_date: date
    lesson_no: int
    document_name: str
    review_status: str
    question_status: str
    document_status: str


class PrintTaskOut(BaseModel):
    task_id: int
    student_id: int
    student_name: str
    session_id: Optional[int] = None
    pdf_path: Optional[str] = None
    page_count: Optional[int] = None
    status: str
    created_at: Optional[str] = None
    printed_at: Optional[str] = None
    item_count: int = 0


class PrintTaskDetail(PrintTaskOut):
    pdf_bytes: Optional[int] = None  # 既有数据库登记；新 Agent 执行前强制验证
    pdf_sha256: Optional[str] = None
    failure_note: Optional[str] = Field(default=None,max_length=2000)
    items: list = []


class PrintGenerateOut(BaseModel):
    ok: bool
    task_id: int
    pdf_url: str
    pages: int
    questions: int
    qids: list[str]


class PrintTaskStatusUpdate(BaseModel):
    """打印助手状态回写（05-A）。

    状态语义（严格区分）：
    - printing：已开始提交打印命令、结果未确认——超时/结果不明时停留此态**待人工核实**，
      不得自动转 failed（防止可重打导致盲目重打）
    - completed：打印程序返回0；未独立核实 Windows 队列作业或实体出纸——**不等于实体出纸确认**
    """
    model_config = ConfigDict(extra="forbid")

    status: Literal["downloading", "printing", "completed", "failed"]
    failure_note: Optional[str] = Field(default=None,max_length=2000)


# The unused 03A Word/202 draft was retired in E.
# Actual PDF-only contract: routers.printing.upload_document and docs/STAGE03_API.md.


class SessionCampusUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    campus_id: int | None = Field(strict=True,gt=0)


class SessionStudentCreate(BaseModel):
    model_config=ConfigDict(extra='forbid')
    name:str=Field(min_length=1,max_length=128,pattern=r'.*\S.*')
    student_no:str=Field(default='',max_length=64)
    request_key:uuid.UUID
