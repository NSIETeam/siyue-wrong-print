"""PDF 题号识别与题目边界定位（从 e2_p1b + e2_p5 最新版迁移，含全部修复）"""
import re
import hashlib
from typing import Optional

import pymupdf
from src.config import (RE_NUM, RE_PRE, RE_BARE, RE_HEADER_STYLE, RE_PAGE_NUM,
                        RE_PAGE_FOOTER, RE_SEC, RE_TRAIN, RE_ANS, PAD)
from src.models import CropRegion


def _excluded(text: str, y0: float, page_height: float) -> bool:
    """页眉页脚排除：页边样式或底部 15% 的页码/页脚。
    E3-03C1：新增 RE_PAGE_FOOTER（「第N页（共M页）」组卷页脚）——与纯数字页脚
    同样限底部位置约束，防止误杀正文/答案区中落在页面底部的真实内容行。"""
    compact=re.sub(r'\s+','',text)
    if y0 < page_height*.12 and re.fullmatch(r'(?:【(?:解析|第[0-9一二三四五六七八九十]+讲|作业|讲义|课堂训练|课前测)】)+',compact):
        return True
    if (y0 < page_height*.10 or y0 > page_height*.85) and re.match(RE_HEADER_STYLE,text) and not (re.match(RE_NUM,text) or re.match(RE_PRE,text)):
        return True
    if y0 > page_height * 0.85:
        return bool(re.match(RE_PAGE_NUM, text)) or bool(re.match(RE_PAGE_FOOTER, text))
    return False


def is_section_heading(text):
    """Standalone teaching headings; their declared count never limits questions."""
    text=re.sub(r'\s+','',text)
    return bool(re.fullmatch(r'(?:[一二三四五六七八九十]+[、.．])?'
        r'(?:试题|选择题|填空题|解答题|计算题|判断题|专题训练|本讲知识点|例题精讲)'
        r'(?:[（(]共\d+小题[）)])?[:：]?',text)
        or re.fullmatch(r'共\d+小题',text))


def is_answer_heading(text: str) -> bool:
    # A question mentioning "参考答案" is still question content. Only known
    # standalone heading forms delimit an answer section.
    return bool(re.fullmatch(r'\s*(?:[一二三四五六七八九十\d]+[、.．]\s*)?'
                             r'(?:参考答案(?:及|与)解析|参考答案|试题解析|答案解析)\s*[:：]?\s*',text))


def _lines_of(page) -> list[tuple[tuple, str]]:
    out = []
    for blk in page.get_text("dict")["blocks"]:
        for line in blk.get("lines", []):
            t = "".join(s["text"] for s in line["spans"]).strip()
            if t:
                out.append((line["bbox"], t))
    return sorted(out,key=lambda row:(round(row[0][1],1),row[0][0]))


def _page_border(drawing,page):
    r=drawing['rect']
    return (len(drawing.get('items',[]))==1 and drawing['items'][0][0]=='re'
            and r.x0<=5 and r.y0<=5 and r.x1>=page.rect.width-5 and r.y1>=page.rect.height-5)


def find_question_markers(doc: pymupdf.Document) -> list[tuple[int, tuple, str]]:
    """全文档收集题号标记（含 RE_BARE 分式分母排除）。"""
    re_num = re.compile(RE_NUM)
    re_pre = re.compile(RE_PRE)
    re_bare = re.compile(RE_BARE)
    marks = []
    for pi, page in enumerate(doc):
        line_prefixes=[]
        for block in page.get_text('rawdict')['blocks']:
            for line_index,line in enumerate(block.get('lines',[])):
                chars=[c for span in line['spans'] for c in span['chars']]
                raw=''.join(c['c'] for c in chars);t=raw.strip()
                if not t or _excluded(t,line['bbox'][1],page.rect.height) or re_bare.match(t):continue
                match=re_num.match(t) or re_pre.match(t)
                if not match:continue
                offset=len(raw)-len(raw.lstrip());prefix=chars[offset:offset+match.end()]
                # Formula fonts can have a 6-em line bbox. The number's own
                # glyphs, not a distant fraction in that line, anchor identity.
                box=(min(c['bbox'][0] for c in prefix),min(c['bbox'][1] for c in prefix),
                     max(c['bbox'][2] for c in prefix),max(c['bbox'][3] for c in prefix))
                marks.append((pi,box,match.group().strip()))
                line_prefixes.append((block['number'],line_index,box[0]))
        # Text engines may join two columns into one line. Preserve the second
        # explicit numbered candidate, then block unsupported column geometry.
        words=page.get_text('words')
        for index,word in enumerate(words[:-1]):
            match=re_num.match(word[4]+' ') or re_pre.match(word[4])
            following=words[index+1]
            if not match or abs(following[1]-word[1])>3 or following[0]-word[2]>40:continue
            if any(word[5]==block and word[6]==line and abs(word[0]-x)<3 for block,line,x in line_prefixes):continue
            if any(m[0]==pi and abs(m[1][0]-word[0])<3 and abs(m[1][1]-word[1])<3 for m in marks):continue
            marks.append((pi,tuple(word[:4]),match.group().strip()))
    return sorted(marks,key=lambda m:(m[0],round(m[1][1],1),m[1][0]))


def _visible_objects(page):
    """Conservative geometry facts; never delete generic horizontal lines."""
    excluded=[pymupdf.Rect(box)+(-1,-1,1,1) for box,value in _lines_of(page)
              if _excluded(value,box[1],page.rect.height) or is_section_heading(value)]
    # MuPDF's display-list ink boxes describe actual painted glyphs. Font-wide
    # ascender/descender boxes do not prove visible ink crosses a boundary.
    for kind,box in page.get_bboxlog():
        if kind not in ('fill-text','stroke-text'):continue
        rect=pymupdf.Rect(box)
        if not any(r.contains(rect) for r in excluded):yield rect
    for drawing in page.get_drawings():
        if _page_border(drawing,page):continue
        # One PDF path may contain several disconnected fill-in lines. Its
        # aggregate box can span several complete questions although no stroke
        # crosses a boundary. Inspect the actual primitives, not that box.
        for item in drawing.get('items',[]):
            if item[0]=='re':yield pymupdf.Rect(item[1])
            elif item[0]=='qu':yield item[1].rect
            elif item[0] in ('l','c'):
                points=item[1:];xs=[p.x for p in points];ys=[p.y for p in points]
                yield pymupdf.Rect(min(xs),min(ys),max(xs),max(ys))
            else:yield drawing['rect']
    for image in page.get_images(full=True):
        yield from page.get_image_rects(image[0])


def _question_start(page,mb):
    """The existing crop start, including a numbered badge above its text."""
    header_bottom=0.0
    for bbox,t in _lines_of(page):
        if _excluded(t,bbox[1],page.rect.height) and bbox[3]<page.rect.height/2:
            header_bottom=max(header_bottom,bbox[3])
        if is_section_heading(t) and bbox[3]<mb[1]:header_bottom=max(header_bottom,bbox[3])
    start=mb[1]
    for drawing in page.get_drawings():
        r=drawing['rect']
        if not _page_border(drawing,page) and r.y1>=mb[1]-2 and r.y0<=mb[3]+2 and r.x1>mb[0]-5 and r.x0<mb[2]+5:
            start=min(start,r.y0)
    start=max(start-PAD,header_bottom+1)
    for bbox,t in _lines_of(page):
        if re.search(RE_TRAIN,t) and bbox[3]<start+20:start=max(start,bbox[3]+4)
    return start


def _repeated_header_objects(doc,marks,page_index):
    """Exact repeated top-band graphics, never arbitrary top-page content.

    The same image bytes/path geometry must occur at the same position on every
    page of a multi-page source, entirely above all numbered content. A real
    continuation/formula or a one-off top diagram therefore remains evidence.
    """
    cached=getattr(doc,'_siyue_repeated_header_objects',None)
    if cached is not None:return cached.get(page_index,set())
    per_page=[]
    for pi,page in enumerate(doc):
        first=min((_question_start(page,m[1]) for m in marks if m[0]==pi),default=page.rect.height)
        ceiling=min(page.rect.height*.1,first)
        objects={}
        for drawing in page.get_drawings():
            r=drawing['rect']
            if r.y0<0 or r.y1>=ceiling or _page_border(drawing,page):continue
            items=drawing.get('items',[])
            if not (len(items)==1 and items[0][0]=='l' and abs(items[0][1].y-items[0][2].y)<.1
                    and r.width>=page.rect.width*.2):continue
            signature=('drawing',str(drawing.get('items')),drawing.get('width'),str(drawing.get('color')),str(drawing.get('fill')))
            objects[signature]=tuple(r)
        for image in page.get_images(full=True):
            for r in page.get_image_rects(image[0]):
                if r.y0>=0 and r.y1<ceiling:
                    signature=('image',hashlib.sha256(doc.extract_image(image[0])['image']).hexdigest(),tuple(r))
                    objects[signature]=tuple(r)
        per_page.append(objects)
    shared=set.intersection(*(set(p) for p in per_page)) if len(per_page)>1 else set()
    result={i:{p[key] for key in shared} for i,p in enumerate(per_page)}
    doc._siyue_repeated_header_objects=result
    return result.get(page_index,set())


def question_risks(doc,marks,index,crop):
    pi,box,_=marks[index];codes=[];extra=[]
    same=[m for m in marks if m[0]==pi]
    if same and max(m[1][0] for m in same)-min(m[1][0] for m in same)>doc[pi].rect.width*.3:
        codes.append('multi_column')
    if sum(m[2]==marks[index][2] for m in same)>1:codes.append('repeated_number_requires_check')
    next_mark=marks[index+1] if index+1<len(marks) else None
    limit_page=next_mark[0] if next_mark else len(doc)-1
    answer=find_answer_zone(doc)
    for page_index in range(pi+1,limit_page+1):
        upper=_question_start(doc[page_index],next_mark[1]) if next_mark and page_index==next_mark[0] else doc[page_index].rect.height
        if answer and page_index>answer[0]:break
        if answer and page_index==answer[0]:upper=min(upper,answer[1])
        headers=_repeated_header_objects(doc,marks,page_index)
        objects=[r for r in _visible_objects(doc[page_index]) if r.y0 < upper and r.y1 > 0 and tuple(r) not in headers]
        if objects:
            codes.append('cross_page');extra.append((page_index,max(0,min(r.y0 for r in objects)-2),min(upper,max(r.y1 for r in objects)+2)))
    # A drawing/text spanning a hard end boundary cannot be safely assigned.
    end_bound=doc[pi].rect.height
    if next_mark and next_mark[0]==pi:end_bound=_question_start(doc[pi],next_mark[1])
    if answer and answer[0]==pi and answer[1]>box[1]:end_bound=min(end_bound,answer[1]-2)
    if any(r.y0>=crop.y_start and r.y0<end_bound and r.y1>end_bound+.5 for r in _visible_objects(doc[pi])):
        codes.append('boundary_overlap')
    crop.cross_page=bool(extra);crop.extra_pages=extra
    return list(dict.fromkeys(codes))


def content_bottom(page, y_start: float, y_limit: float) -> float:
    """[y_start, y_limit) 内的内容最大底（文本/图形/图像）。
    E3-03C1：节标题行（一．选择题等）不计入内容底——防止分节试卷中
    上一题资产混入紧邻的节标题（B 6/10、C 2/3 实测问题）。"""
    return max((r.y1 for r in _visible_objects(page) if r.y0>=y_start and r.y1<y_limit),default=0.0)


def find_answer_zone(doc: pymupdf.Document) -> Optional[tuple[int, float]]:
    """答案区起点：首个「参考答案/试题解析」标题行的 (page_idx, y0)。

    该位置之后（同行下方及后续所有页）视为答案区；返回 None 表示无答案区。
    仅匹配明确的独立标题行，题干中提及关键词不能成为答案区。
    E3-02 修复：用于区分「答案区重复题号」（跳过+记录 anomaly）与
    「分节重编号的真实题目」（保留为独立题目）。
    """
    for pi, page in enumerate(doc):
        for bbox, t in _lines_of(page):
            if is_answer_heading(t):
                return (pi, bbox[1])
    return None


def extract_question(doc: pymupdf.Document, tag: str, tag_kind: str, mark_idx: Optional[int] = None) -> CropRegion:
    """自动边界提取单题（含标签底图扩展 + 限时训练底界约束 + 分式分母排除）。

    mark_idx: find_question_markers 返回的标记索引，用于重复题号场景精确定位
    （按 tag 文本查找永远命中第一次出现，无法提取第二次出现）。
    默认 None 时按 tag 文本定位第一个匹配——既有调用行为完全不变。
    """
    marks = find_question_markers(doc)
    if mark_idx is None:
        stripped = tag.rstrip("．.")
        idx = next(i for i, (_, _, t) in enumerate(marks) if t.startswith(stripped) or t == tag)
    else:
        idx = mark_idx
    pi, mb, _ = marks[idx]
    page = doc[pi]
    H = page.rect.height

    # 页眉底线/页脚顶线
    header_bottom, footer_top = 0.0, H
    for bbox, t in _lines_of(page):
        if _excluded(t, bbox[1], H):
            if bbox[3] < H / 2:
                header_bottom = max(header_bottom, bbox[3])
            else:
                footer_top = min(footer_top, bbox[1])

    # 起点：标记行顶 与 标签底图顶 取小 − PAD
    y_start = _question_start(page,mb)

    # 终点：下一任意题号标记为硬上限
    if idx + 1 < len(marks):
        npi, nmb, _ = marks[idx + 1]
        y_limit = _question_start(page,nmb) if npi == pi else footer_top - 1
    else:
        y_limit = footer_top - 1
    if idx+1<len(marks) and marks[idx+1][0]==pi and abs(marks[idx+1][1][1]-mb[1])<3 and abs(marks[idx+1][1][0]-mb[0])>page.rect.width*.3:
        y_limit=footer_top-1  # Keep both candidates as blocked evidence, never drop a column.

    # Section/answer/training headings are hard boundaries, not question content.
    for bbox,value in _lines_of(page):
        if bbox[1] > mb[3] and (is_section_heading(value) or is_answer_heading(value) or re.search(RE_TRAIN,value)):
            y_limit=min(y_limit,bbox[1]-2)
    # Unsupported multi-column geometry must still retain both candidates for audit.
    if y_limit <= y_start:y_limit=footer_top-1

    cb = content_bottom(page, y_start, y_limit)
    y_end = min(cb + PAD, y_limit)
    crop=CropRegion(page_idx=pi,y_start=round(y_start,1),y_end=round(y_end,1))
    crop.validate(doc)
    question_risks(doc,marks,idx,crop)
    return crop
