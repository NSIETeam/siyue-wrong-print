"""Verified immutable content input shared by preview and vector composition."""
import hashlib
from pathlib import Path
import pymupdf


class ContentError(RuntimeError):
    pass


def validate_pdf_bytes(data, *, single=False):
    """Parse real PDF bytes without repairing, decrypting or creating files."""
    from src.pdf_runtime import enabled,run,limits
    if enabled():
        run('validate',{'single':single},{'input.bin':data});return
    policy=limits()
    if len(data)>policy.output_bytes:raise ContentError('PDF字节超出处理上限')
    try:
        with pymupdf.open(stream=data, filetype='pdf') as doc:
            if not doc.is_pdf or doc.needs_pass or doc.is_repaired or len(doc)<1 or single and len(doc)!=1:
                raise ContentError('PDF不完整、加密或需要修复；请导出完整PDF后上传')
            if len(doc)>policy.pages:raise ContentError('PDF页数超过处理上限，请拆分源文件后人工核对')
            import math
            for page in doc:
                width,height=page.rect.width,page.rect.height
                if not all(math.isfinite(v) and 0<v<=policy.edge_pt for v in (width,height)):
                    raise ContentError('PDF页面几何超出处理范围，需人工核验')
    except ContentError:
        raise
    except Exception as exc:
        raise ContentError('PDF格式无效或文件已损坏') from exc


def verified_pdf(path, sha='', size=None, *, single=False):
    p=Path(path)
    if not p.is_file():raise ContentError('题目资产缺失，未回退其他版本')
    from src.pdf_runtime import limits
    if p.stat().st_size>limits().output_bytes:raise ContentError('PDF文件超过读取上限')
    data=p.read_bytes()
    actual=hashlib.sha256(data).hexdigest()
    if sha and actual!=sha.strip():raise ContentError('题目资产SHA不一致，未使用错误文件')
    if size is not None and size>0 and len(data)!=size:raise ContentError('题目资产长度不一致')
    validate_pdf_bytes(data, single=single)
    return data,actual


def visible_box(data,page_index=0,clip=None):
    """All visible ink, including content below large blank gaps. No line removal."""
    from src.pdf_runtime import enabled,run,limits
    if enabled():return tuple(run('visible',{'page':page_index,'clip':list(clip) if clip else None},{'input.bin':data})['rect'])
    validate_pdf_bytes(data)
    with pymupdf.open(stream=data,filetype='pdf') as doc:
        page=doc[page_index];rect=page.rect if clip is None else pymupdf.Rect(clip)
        if rect.width*rect.height>limits().pixels:raise ContentError('题目像素规模超过处理上限，需人工核验')
        pix=page.get_pixmap(matrix=pymupdf.Matrix(1,1),clip=rect,colorspace=pymupdf.csGRAY,alpha=False)
        samples=pix.samples
        x0,y0,x1,y1=pix.width,pix.height,-1,-1
        for y in range(pix.height):
            row=samples[y*pix.stride:y*pix.stride+pix.width]
            ink=[i for i,v in enumerate(row) if v<254]
            if ink:x0=min(x0,ink[0]);x1=max(x1,ink[-1]);y0=min(y0,y);y1=y
        if x1<0:raise ContentError('题目资产为空白，需人工核验')
        return tuple(pymupdf.Rect(max(rect.x0,pix.x+x0-2),max(rect.y0,pix.y+y0-2),
                                  min(rect.x1,pix.x+x1+3),min(rect.y1,pix.y+y1+3)))


def freeze_question(question):
    if question.render_pdf is not None:return
    from src.pdf_runtime import enabled,run
    if enabled():
        result=run('freeze',{'question':question.to_dict()});question.render_pdf=result.pop('data')
        for key in ('render_page','render_rect','asset_sha256','asset_bytes','content_height_pt','template_height'):setattr(question,key,result[key])
        return
    if question.anomaly_codes or question.crop.cross_page or question.crop.extra_pages:
        raise ContentError('题目存在结构化异常，需要人工处理')
    if question.asset_pdf:
        data,sha=verified_pdf(question.asset_pdf,question.asset_sha256,question.asset_bytes or None,single=True)
        question.render_page=0;question.render_rect=visible_box(data)
        question.asset_sha256=sha;question.asset_bytes=len(data)
        question.content_height_pt=question.render_rect[3]-question.render_rect[1]
        from src.config import SCALE
        question.template_height=question.content_height_pt*SCALE
    else:
        # Explicit legacy path: no asset registration, source + one valid crop.
        data,_=verified_pdf(question.source_pdf)
        with pymupdf.open(stream=data,filetype='pdf') as doc:
            question.crop.validate(doc)
            width=doc[question.crop.page_idx].rect.width
        question.render_page=question.crop.page_idx
        question.render_rect=visible_box(data,question.render_page,(0,question.crop.y_start,width,question.crop.y_end))
    question.render_pdf=data
