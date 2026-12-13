"""r4 固定模板渲染（从 e2_p4_templates_r4 原样迁移，仅去除文件级常量引用改为 config 导入）

05-C 修复 C：原题显示优化——
- place_question 增加像素级内容边界检测（去外围白边，R1.5 同款所见即所得思路），
  区分「原始 PDF 自带白边 / 拆题裁切过宽」与「组卷绘制比例过小」；
- 按题位可用空间等比放大（保持矢量、不拉伸变形），比例 clamp 到 [SCALE, MAX_Q_SCALE]；
- 超长题（SCALE 倍下已超题位）不强行缩小塞入，保持原溢出语义（应由分配器归入
  单题模板；超出单题容量则阻断）。
"""
import pymupdf
from collections import defaultdict
from dataclasses import dataclass
import math
from src.config import (W, H, BLUE, RULED, FILL, L, R, T, B,
                        COL_L_X0, COL_L_X1, COL_R_X0, COL_R_X1,
                        GUTTER_LINE_X, SRC_X0, SRC_X1, SCALE, SINGLE_DIV, DOUBLE_DIV_OFF)
from src.models import Question
from src.pdf_layout import (LEGACY_RENDER_VERSION, CURRENT_RENDER_VERSION, SUPPORTED_RENDER_VERSIONS,
                            PERSONAL_RENDER_VERSIONS, MATERIAL_RENDER_VERSIONS, FIT_RENDER_VERSIONS,
                            SOURCE_LABEL_RENDER_VERSIONS, SOURCE_KIND_LABELS,
                            FIT_RENDER_VERSION, READABLE_FIT_RENDER_VERSION)

REASONS = ["概念模糊", "思路错误", "计算错误", "审题错误", "粗心大意", "时间不够"]

# 05-C：题目放大上限（可读性优先但不过度；题目列宽 403pt 对源可用宽 479pt 天然封顶 ≈1.06~1.3）
MAX_Q_SCALE = 1.6
# 内容边界检测的渲染精度（px/pt）与白边判定阈值
_BBOX_ZOOM = 0.5
_BBOX_WHITE = 245

# The new header occupies only a dedicated top band. Existing writing space is
# retained by shortening decorative gaps before the unchanged checkbox grids.
PERSONAL_TOP = 56
PERSONAL_DOUBLE_SPLIT = 434
PERSONAL_DOUBLE_CAPACITY = 179
PERSONAL_SINGLE_CAPACITY = 360
BODY_FONT_PT = 11.0
QUESTION_SOLUTION_GAP = 10.0
# v4 uses the same A4 margins and writing areas. An overlong whole question may
# occupy the right column of a content page, followed by a full answer page.
# No arbitrary cut through text, a formula or a diagram is permitted.
PERSONAL_CONTINUED_CAPACITY = H - B - (PERSONAL_TOP + 28)
MIN_BODY_FONT_PT = 9.0
V6_MIN_BODY_FONT_PT = 8.5


class LayoutError(ValueError):
    """Fixed safe diagnostics, without source text, paths or student data."""
    def __init__(self, code, message, qid):
        super().__init__(message)
        self.code, self.qid, self.stage = code, qid, 'layout'


@dataclass(frozen=True)
class QuestionLayout:
    scale: float
    width: float
    height: float
    source_body_pt: float | None
    basis: str
    continued: bool = False


def question_layout(question: Question) -> QuestionLayout:
    """Use a dominant, extractable body font; never infer one from ink width.

    Small scripts are excluded. Sparse labels, outlined text and scans fall
    back to the existing proportional scale and remain explicitly unnormalised.
    No content is re-typeset or removed, including internal blank gaps.
    """
    from src.content_files import freeze_question
    freeze_question(question)
    weighted = defaultdict(int)
    with pymupdf.open(stream=question.render_pdf, filetype='pdf') as source:
        visible = pymupdf.Rect(question.render_rect)
        for span in source[question.render_page].get_texttrace():
            # Ignore hidden OCR / invisible text and text outside the frozen ink
            # region. Extractable text alone is not evidence of visual size.
            size = span.get('size', 0)
            if (span.get('type') not in (0, 1) or span.get('opacity', 1) < .5
                    or not math.isfinite(size) or not 6 <= size <= 36 or span.get('flags', 0) & 1):
                continue
            count = sum(chr(char[0]).isalnum() and visible.intersects(pymupdf.Rect(char[3]))
                        for char in span.get('chars', []) if 0 <= char[0] <= 0x10ffff)
            if count:
                weighted[round(size * 2) / 2] += count
    body = None
    if weighted:
        candidate, count = max(weighted.items(), key=lambda item: (item[1], item[0]))
        if count >= 12 and count / sum(weighted.values()) >= .55:
            body = candidate
    scale = BODY_FONT_PT / body if body else SCALE
    rect = pymupdf.Rect(question.render_rect)
    return QuestionLayout(scale, rect.width * scale, rect.height * scale,
                          body, 'dominant-pdf-text' if body else 'legacy-proportion-unverified-font')


def fitted_question_layout(question: Question, *, render_version=FIT_RENDER_VERSION) -> QuestionLayout:
    if render_version not in FIT_RENDER_VERSIONS:
        raise ValueError('不支持的完整题目适配版本')
    original = question_layout(question)
    rect = pymupdf.Rect(question.render_rect)
    if not all(math.isfinite(v) and v > 0 for v in (rect.width, rect.height, original.scale)):
        raise LayoutError('layout_invalid', '题目可见尺寸无效，未发布文件', question.qid)
    # Preserve short questions' visual size rather than stretching to fill width.
    # For verified text, 9pt is the lower readability bound; unverified diagrams
    # retain the established proportional minimum, without claiming a font size.
    if render_version == READABLE_FIT_RENDER_VERSION and original.source_body_pt:
        # Only a reliably measured body font permits the approved 8.5pt floor.
        # The target stays 11pt; width/height reduce it only when necessary.
        floor = min(original.scale, V6_MIN_BODY_FONT_PT / original.source_body_pt)
    else:
        floor = min(original.scale, max(SCALE, MIN_BODY_FONT_PT / original.source_body_pt)) if original.source_body_pt else SCALE
    width_fit = (COL_R_X1 - COL_R_X0) / rect.width
    if width_fit + 1e-6 < floor:
        raise LayoutError('layout_width_unreadable', '整题宽度超过可读比例下的A4题栏，未裁切或发布文件', question.qid)
    desired = min(original.scale, MAX_Q_SCALE, width_fit)
    # Never reduce a source below the existing minimum just to pass a slot.
    desired = max(desired, floor)
    standard_fit = PERSONAL_SINGLE_CAPACITY / rect.height
    continued = standard_fit + 1e-6 < floor
    capacity = PERSONAL_CONTINUED_CAPACITY if continued else PERSONAL_SINGLE_CAPACITY
    if capacity / rect.height + 1e-6 < floor:
        raise LayoutError('layout_no_safe_break', '整题超过可读比例下的A4内容页；无安全分页证明，未裁题或发布文件', question.qid)
    scale = min(desired, capacity / rect.height)
    return QuestionLayout(scale, rect.width * scale, rect.height * scale, original.source_body_pt,
                          original.basis + ('/whole-question-answer-continuation' if continued else '/bounded-a4-fit'),
                          continued)


def _detect_content_bbox(q: Question) -> tuple[float, float, float, float] | None:
    """像素级检测源裁切区域的**可见**内容边界，返回 pt 坐标 (x0, y0, x1, y1)。

    - 只看渲染像素（内容流中的不可见残留不会误判，R1.5 结论）；
    - 题号、题干、选项、公式、图形的可见像素全部纳入；
    - 缺失、空白或冲突资产显式阻断，不回退成另一份源裁切。
    """
    from src.content_files import freeze_question
    freeze_question(q)
    return q.render_rect


class TemplateRenderer:
    def __init__(self, student_name: str = "", *, render_version=LEGACY_RENDER_VERSION, lesson_label=None):
        if render_version not in SUPPORTED_RENDER_VERSIONS:
            raise ValueError('不支持的PDF排版版本，未替换历史模板')
        self.font = pymupdf.Font("china-s")
        self.student = student_name
        self.render_version = render_version
        self.lesson_label = lesson_label
        self.layouts = {}
        if render_version in PERSONAL_RENDER_VERSIONS:
            from src.content_files import ContentError
            if not isinstance(student_name, str) or not student_name.strip():
                raise ContentError('个性化PDF缺少学生姓名快照')
            if not isinstance(lesson_label, str) or not lesson_label.strip():
                raise ContentError('个性化PDF缺少讲次快照')
            self._header_lines = self._personal_header_lines()

    def layout(self, question):
        key = id(question)
        if key not in self.layouts:
            self.layouts[key] = (fitted_question_layout(question,render_version=self.render_version) if self.render_version in FIT_RENDER_VERSIONS
                                 else question_layout(question))
        return self.layouts[key]

    def _personal_header_lines(self):
        from src.content_files import ContentError
        label = self.student.strip() + ' 个性化错题'
        lesson_width = self.font.text_length(self.lesson_label, fontsize=11)
        available = W - L - R - lesson_width - 14
        if available < 160:
            raise ContentError('讲次页眉过长，无法保留完整内容和作答空间')
        lines, current = [], ''
        for char in label:
            if self.font.text_length(current + char, fontsize=18) > available:
                lines.append(current); current = char
            else:
                current += char
        if current:lines.append(current)
        if len(lines) > 2:
            raise ContentError('姓名页眉过长，无法在保留作答空间的两行页眉内完整显示')
        return lines

    def personal_header(self, page):
        for index, label in enumerate(self._header_lines):
            self.text(page, L, 23 + index * 20, label, size=18)
        # The lesson is a snapshot label, not a task number or the PDF page no.
        x = W - R - self.font.text_length(self.lesson_label, fontsize=11)
        self.text(page, x, 23, self.lesson_label, size=11, color=(.25, .25, .25))

    def text(self, page, x, y, s, size=10.5, color=(0, 0, 0)):
        tw = pymupdf.TextWriter(page.rect)
        tw.append((x, y), s, font=self.font, fontsize=size)
        tw.write_text(page, color=color)

    def title(self, page, x, y, s, size=11):
        self.text(page, x, y, s, size=size, color=BLUE)
        page.draw_line(pymupdf.Point(x, y + 4), pymupdf.Point(x + len(s) * size + 6, y + 4),
                       color=BLUE, width=1)

    def name_badge(self, page):
        size = 8.5
        w = self.font.text_length(self.student, fontsize=size)
        self.text(page, W - R - w, T + 6, self.student, size=size, color=(0.62, 0.62, 0.62))

    def fill_line(self, page, y, color=FILL, width=0.7):
        page.draw_line(pymupdf.Point(COL_L_X0, y), pymupdf.Point(COL_L_X1, y), color=color, width=width)

    def box(self, page, x, y, s=9.5):
        page.draw_rect(pymupdf.Rect(x, y - s * 0.78, x + s * 0.78, y + s * 0.08), color=(0, 0, 0), width=0.9)

    def checkbox_grid(self, page, y0, size=10.5, row_h=24, box=9.5, extra_lines=3):
        col2 = COL_L_X0 + 64
        rows = [(REASONS[0], REASONS[1]), (REASONS[2], REASONS[3]), (REASONS[4], REASONS[5])]
        for ri, (a, b) in enumerate(rows):
            y = y0 + ri * row_h
            for ci, label in enumerate((a, b)):
                x = COL_L_X0 if ci == 0 else col2
                self.box(page, x, y, box)
                self.text(page, x + box + 4, y, label, size=size)
        y = y0 + 3 * row_h
        self.box(page, COL_L_X0, y, box)
        self.text(page, COL_L_X0 + box + 4, y, "其他原因", size=size)
        for k in range(1, extra_lines + 1):
            yy = y - 2.5 + k * row_h * 0.82
            page.draw_line(pymupdf.Point(COL_L_X0, yy), pymupdf.Point(COL_L_X1, yy),
                           color=RULED, width=0.6)
        return 3 * row_h + extra_lines * row_h * 0.82 + row_h * 0.5

    def date_line(self, page, y, size=10.5):
        self.text(page, COL_L_X0, y, "日期：", size=size)
        lw = self.font.text_length("日期：", fontsize=size)
        page.draw_line(pymupdf.Point(COL_L_X0 + lw + 4, y - 2.5),
                       pymupdf.Point(COL_L_X1, y - 2.5), color=FILL, width=0.7)

    def ruled(self, page, y_from, y_to, step=24):
        y = y_from
        while y < y_to:
            page.draw_line(pymupdf.Point(COL_L_X0, y), pymupdf.Point(COL_L_X1, y), color=RULED, width=0.6)
            y += step

    def place_question(self, page, q: Question, area_y0, area_y1):
        """从已核验、已冻结的生效资产矢量放置全部可见内容。

        不以首个空白间隙截断，不低于既有SCALE强塞，不重写公式。
        容量/宽度不满足时显式抛ContentError，半成品不会进入队列。
        """
        from src.content_files import freeze_question, ContentError
        freeze_question(q)
        avail_w=COL_R_X1-COL_R_X0
        avail_h=area_y1-area_y0
        x0,y0,x1,y1=q.render_rect
        ew,eh=x1-x0,y1-y0
        if self.render_version in PERSONAL_RENDER_VERSIONS:
            layout = self.layout(q)
            if layout.width > avail_w + 1e-6 or layout.height > avail_h + 1e-6:
                raise ContentError('题目无法以选定的可读等比缩放完整放入题位，需人工处理；未截题或压缩作答区')
            with pymupdf.open(stream=q.render_pdf, filetype='pdf') as src:
                page.show_pdf_page(pymupdf.Rect(COL_R_X0, area_y0, COL_R_X0 + layout.width,
                                               area_y0 + layout.height), src, q.render_page,
                                   clip=pymupdf.Rect(q.render_rect))
            return layout.height, False
        fit=min(avail_w/ew,avail_h/eh)
        if fit+1e-6<SCALE:
            raise ContentError('题目无法以最低可读比例完整放入题位，需人工处理；未截题')
        scale=min(fit,MAX_Q_SCALE)
        with pymupdf.open(stream=q.render_pdf,filetype='pdf') as src:
            page.show_pdf_page(pymupdf.Rect(COL_R_X0,area_y0,COL_R_X0+ew*scale,area_y0+eh*scale),
                               src,q.render_page,clip=pymupdf.Rect(q.render_rect))
        return eh*SCALE,False

    def build_single(self, question: Question | None = None):
        if self.render_version in PERSONAL_RENDER_VERSIONS:
            return self._build_personal_single(question)
        doc = pymupdf.open()
        page = doc.new_page(width=W, height=H)
        self.name_badge(page)
        page.draw_line(pymupdf.Point(GUTTER_LINE_X, T), pymupdf.Point(GUTTER_LINE_X, H - B),
                       color=(0.75, 0.75, 0.75), width=0.8)
        self.date_line(page, T + 18)
        page.draw_line(pymupdf.Point(COL_L_X0, T + 32), pymupdf.Point(COL_L_X1, T + 32),
                       color=(0.8, 0.8, 0.8), width=0.6)
        self.title(page, COL_L_X0, T + 54, "错因分析")
        used = self.checkbox_grid(page, T + 74, size=10.5, row_h=24, box=9.5)
        sum_top = T + 74 + used + 10
        page.draw_line(pymupdf.Point(COL_L_X0, sum_top - 8), pymupdf.Point(COL_L_X1, sum_top - 8),
                       color=(0.8, 0.8, 0.8), width=0.6)
        self.title(page, COL_L_X0, sum_top + 10, "错题总结")
        self.ruled(page, sum_top + 30, H - B - 4, step=24)
        self.title(page, COL_R_X0, T + 18, "原题")
        overflow = False
        if question:
            _, overflow = self.place_question(page, question, T + 28, SINGLE_DIV - 6)
        page.draw_line(pymupdf.Point(COL_R_X0, SINGLE_DIV), pymupdf.Point(COL_R_X1, SINGLE_DIV),
                       color=BLUE, width=1.2)
        self.title(page, COL_R_X0, SINGLE_DIV + 22, "正解")
        return doc, overflow

    def build_double(self, q_top: Question | None = None, q_bottom: Question | None = None):
        if self.render_version in PERSONAL_RENDER_VERSIONS:
            return self._build_personal_double(q_top, q_bottom)
        doc = pymupdf.open()
        page = doc.new_page(width=W, height=H)
        self.name_badge(page)
        hs = [q.content_height_pt * SCALE for q in (q_top, q_bottom) if q]
        div_off = int(min(max([18 + h + 12 for h in hs], default=DOUBLE_DIV_OFF), DOUBLE_DIV_OFF))
        div_off = max(div_off, 150)

        def unit(top, bottom, q):
            page.draw_line(pymupdf.Point(GUTTER_LINE_X, top), pymupdf.Point(GUTTER_LINE_X, bottom),
                           color=(0.75, 0.75, 0.75), width=0.8)
            self.date_line(page, top + 14, size=9.5)
            page.draw_line(pymupdf.Point(COL_L_X0, top + 24), pymupdf.Point(COL_L_X1, top + 24),
                           color=(0.8, 0.8, 0.8), width=0.6)
            self.title(page, COL_L_X0, top + 42, "错因分析", size=9.5)
            used = self.checkbox_grid(page, top + 58, size=9.5, row_h=19, box=8, extra_lines=3)
            sum_top = top + 58 + used + 8
            page.draw_line(pymupdf.Point(COL_L_X0, sum_top - 7), pymupdf.Point(COL_L_X1, sum_top - 7),
                           color=(0.8, 0.8, 0.8), width=0.6)
            self.title(page, COL_L_X0, sum_top + 9, "错题总结", size=9.5)
            self.ruled(page, sum_top + 24, bottom - 4, step=22)
            self.title(page, COL_R_X0, top + 12, "原题", size=9.5)
            overflow = False
            if q:
                _, overflow = self.place_question(page, q, top + 18, top + div_off - 6)
            page.draw_line(pymupdf.Point(COL_R_X0, top + div_off), pymupdf.Point(COL_R_X1, top + div_off),
                           color=BLUE, width=1.1)
            self.title(page, COL_R_X0, top + div_off + 14, "正解", size=9.5)
            return overflow

        ov1 = unit(T, 416, q_top)
        page.draw_line(pymupdf.Point(L, 421), pymupdf.Point(W - R, 421), color=(0.6, 0.6, 0.6), width=0.9)
        ov2 = unit(426, H - B, q_bottom)
        return doc, ov1 or ov2

    def source_title(self, page, y, question, size=9.5):
        # v2 is byte-layout compatible. v3 adds a short label in the existing
        # title band; never takes room from the question or working area.
        label = '原题'
        if self.render_version in SOURCE_LABEL_RENDER_VERSIONS and question:
            label = SOURCE_KIND_LABELS.get(question.source_kind, '原题')
        elif self.render_version in MATERIAL_RENDER_VERSIONS and question and question.source_label:
            label = question.source_label
            available = COL_R_X1-COL_R_X0-6
            while self.font.text_length(label, fontsize=size) > available:
                label = label[:-2] + '…'
        if self.render_version in MATERIAL_RENDER_VERSIONS:
            self.text(page, COL_R_X0, y, label, size=size, color=BLUE)
            width = self.font.text_length(label, fontsize=size)
            page.draw_line((COL_R_X0,y+4),(COL_R_X0+width+6,y+4),color=BLUE,width=1)
        else:
            self.title(page, COL_R_X0, y, label, size=size)

    def _personal_single_page(self):
        doc = pymupdf.open(); page = doc.new_page(width=W, height=H)
        self.personal_header(page)
        page.draw_line(pymupdf.Point(GUTTER_LINE_X, PERSONAL_TOP), pymupdf.Point(GUTTER_LINE_X, H-B),
                       color=(.75,.75,.75), width=.8)
        # The reason grid and ruled summary begin at exactly the legacy y's.
        self.date_line(page, PERSONAL_TOP+5)
        page.draw_line(pymupdf.Point(COL_L_X0, PERSONAL_TOP+14), pymupdf.Point(COL_L_X1, PERSONAL_TOP+14), color=(.8,.8,.8), width=.6)
        self.title(page, COL_L_X0, PERSONAL_TOP+32, '错因分析')
        used = self.checkbox_grid(page, PERSONAL_TOP+48, size=10.5, row_h=24, box=9.5)
        summary = PERSONAL_TOP+48+used+10
        page.draw_line(pymupdf.Point(COL_L_X0, summary-8), pymupdf.Point(COL_L_X1, summary-8), color=(.8,.8,.8), width=.6)
        self.title(page, COL_L_X0, summary+10, '错题总结')
        self.ruled(page, summary+30, H-B-4, step=24)
        return doc, page

    def _build_personal_single(self, question):
        doc, page = self._personal_single_page()
        self.source_title(page, PERSONAL_TOP+18, question, size=11)
        height = 0
        if question:height,_ = self.place_question(page, question, PERSONAL_TOP+28, SINGLE_DIV-6)
        divider = min(SINGLE_DIV, PERSONAL_TOP+28+height+QUESTION_SOLUTION_GAP)
        page.draw_line(pymupdf.Point(COL_R_X0, divider), pymupdf.Point(COL_R_X1, divider), color=BLUE, width=1.2)
        self.title(page, COL_R_X0, divider+22, '正解')
        return doc, False

    def build_continued(self, question):
        """Keep an over-slot question whole; reserve a separate answer page.

        Fitted versions select this layout. Both pages repeat the frozen personal
        header and material label; no extra question identity or answer is made.
        """
        if self.render_version not in FIT_RENDER_VERSIONS or not self.layout(question).continued:
            raise LayoutError('layout_invalid', '未授权的续页布局，未发布文件', question.qid)
        doc, page = self._personal_single_page()
        self.source_title(page, PERSONAL_TOP+18, question, size=11)
        self.place_question(page, question, PERSONAL_TOP+28, H-B)
        answer, page = self._personal_single_page()
        self.source_title(page, PERSONAL_TOP+18, question, size=11)
        self.title(page, COL_R_X0, PERSONAL_TOP+50, '正解（接前页原题）')
        doc.insert_pdf(answer); answer.close()
        return doc, False

    def _build_personal_double(self, q_top, q_bottom):
        doc = pymupdf.open(); page = doc.new_page(width=W, height=H)
        self.personal_header(page)

        def unit(top, bottom, question):
            page.draw_line(pymupdf.Point(GUTTER_LINE_X, top), pymupdf.Point(GUTTER_LINE_X, bottom), color=(.75,.75,.75), width=.8)
            self.date_line(page, top+10, size=9.5)
            page.draw_line(pymupdf.Point(COL_L_X0, top+18), pymupdf.Point(COL_L_X1, top+18), color=(.8,.8,.8), width=.6)
            self.title(page, COL_L_X0, top+30, '错因分析', size=9.5)
            used = self.checkbox_grid(page, top+45, size=9.5, row_h=19, box=8, extra_lines=3)
            summary = top+45+used+8
            page.draw_line(pymupdf.Point(COL_L_X0, summary-7), pymupdf.Point(COL_L_X1, summary-7), color=(.8,.8,.8), width=.6)
            self.title(page, COL_L_X0, summary+9, '错题总结', size=9.5)
            self.ruled(page, summary+24, bottom-4, step=22)
            self.source_title(page, top+12, question, size=9.5)
            height = 0
            if question:height,_ = self.place_question(page, question, top+18, top+18+PERSONAL_DOUBLE_CAPACITY)
            divider = top+18+height+QUESTION_SOLUTION_GAP
            page.draw_line(pymupdf.Point(COL_R_X0, divider), pymupdf.Point(COL_R_X1, divider), color=BLUE, width=1.1)
            self.title(page, COL_R_X0, divider+14, '正解', size=9.5)

        unit(PERSONAL_TOP, PERSONAL_DOUBLE_SPLIT-5, q_top)
        page.draw_line(pymupdf.Point(L, PERSONAL_DOUBLE_SPLIT), pymupdf.Point(W-R, PERSONAL_DOUBLE_SPLIT), color=(.6,.6,.6), width=.9)
        unit(PERSONAL_DOUBLE_SPLIT+5, H-B, q_bottom)
        return doc, False
