"""Bounded, deterministic PDF extraction integrity checks (not math grading).

No DB, credentials, writes, OCR or regeneration of registered assets. A check
compares the immutable original with the registered crop/asset and the current
extractor. Unrecognized evidence fails closed.
"""
import hashlib
import math
import re
import pymupdf
from src.content_files import ContentError, verified_pdf
from src.extractors import (find_question_markers, extract_question, question_risks,
                            find_answer_zone, _visible_objects, _lines_of, is_section_heading)

RULE_VERSION='pdf-integrity-3'
SOFT_CODES={'repeated_number_requires_check','section_heading_in_crop'}


def _same_asset(source, crop, data):
    """Compare actual rendered source ink, including formulas and drawings.

    This is the existing importer's exact 60pt-offset vector canvas. Unknown
    historical canvas shapes are not silently treated as a proof of identity.
    """
    pi,y0,y1=crop
    with pymupdf.open(stream=data,filetype='pdf') as asset,pymupdf.open() as expected:
        actual=asset[0];width=source[pi].rect.width;height=max(842,60+y1-y0)
        if abs(actual.rect.width-width)>.1 or abs(actual.rect.height-height)>.1:return False
        page=expected.new_page(width=width,height=height)
        page.show_pdf_page(pymupdf.Rect(0,60,width,60+y1-y0),source,pi,clip=pymupdf.Rect(0,y0,width,y1))
        a=actual.get_pixmap(colorspace=pymupdf.csGRAY,alpha=False)
        b=page.get_pixmap(colorspace=pymupdf.csGRAY,alpha=False)
        return a.width==b.width and a.height==b.height and a.samples==b.samples


def _legacy_extras(doc,marks,index):
    """Reproduce the former marker-y boundary solely to identify old evidence.

    This is never used to decide completeness or to create/replace an asset.
    It permits only exact old false-positive rows, not arbitrary extra regions.
    """
    pi=marks[index][0];next_mark=marks[index+1] if index+1<len(marks) else None
    answer=find_answer_zone(doc);last=next_mark[0] if next_mark else len(doc)-1;extra=[]
    for page_index in range(pi+1,last+1):
        upper=next_mark[1][1]-2 if next_mark and page_index==next_mark[0] else doc[page_index].rect.height
        if answer and page_index>answer[0]:break
        if answer and page_index==answer[0]:upper=min(upper,answer[1])
        objects=[r for r in _visible_objects(doc[page_index]) if r.y0<upper and r.y1>0]
        if objects:extra.append([page_index,max(0,min(r.y0 for r in objects)-2),min(upper,max(r.y1 for r in objects)+2)])
    return [[i,*r] for i,r in enumerate(extra,1)]


def _same_regions(a,b):
    return len(a)==len(b) and all(len(x)==len(y) and all(abs(float(v)-float(w))<.2 for v,w in zip(x,y)) for x,y in zip(a,b))


def _contains_question_ink(page,expected,y0,y1):
    """Verify painted source rows, including formula descenders, not font padding.

    Display-list text boxes include a small renderer margin. A true missing row
    is checked at 144dpi rather than excusing a fixed number of cropped points.
    """
    scale=2
    pix=page.get_pixmap(matrix=pymupdf.Matrix(scale,scale),colorspace=pymupdf.csGRAY,
                        alpha=False,clip=pymupdf.Rect(0,expected.y_start,page.rect.width,expected.y_end))
    data=memoryview(pix.samples);occupied=[]
    for row in range(pix.height):
        if min(data[row*pix.stride:row*pix.stride+pix.width],default=255)<245:occupied.append(row)
    if not occupied:return False
    first=(pix.y+occupied[0])/scale;last=(pix.y+occupied[-1]+1)/scale
    # Outward pixel rounding is at most one sample, not an arbitrary crop cut.
    return y0<=first+.5/scale and y1>=last-.5/scale


def inspect_document(source_path,source_sha,rows):
    from src.pdf_runtime import limits
    if len(rows)>limits().questions:raise ContentError('题目数量超过检查预算')
    results=[]
    try:
        raw,digest=verified_pdf(source_path,source_sha)
        if not re.fullmatch('[0-9a-f]{64}',source_sha or ''):raise ContentError('源PDF身份登记缺失')
        doc=pymupdf.open(stream=raw,filetype='pdf');marks=find_question_markers(doc)
    except (ContentError,ValueError,OSError):
        return [{'question_id':r['question_id'],'rule_version':RULE_VERSION,'outcome':'repair','codes':['source_integrity_failed']} for r in rows]
    try:
        answer=find_answer_zone(doc)
        expected_marks=[m for m in marks if not answer or m[0]<answer[0] or m[0]==answer[0] and m[1][1]<answer[1]]
        document_codes=[]
        # A count alone is not coverage: every actual anchor must belong to one
        # registered primary region, and every row must have its own anchor.
        assignments=[]
        for row in rows:
            primary=(row.get('crop') or [None])[0]
            found=[]
            if primary and len(primary)==4:
                _,pi,y0,y1=primary
                found=[i for i,m in enumerate(expected_marks) if m[0]==pi and y0<=m[1][1]<y1]
            assignments.append(found)
        coverage=(len(expected_marks)==len(rows) and all(len(a)==1 for a in assignments)
                  and len({a[0] for a in assignments if len(a)==1})==len(expected_marks))
        if not coverage:document_codes.append('document_question_coverage_unverified')
        if marks and any(any(_visible_objects(doc[i])) for i in range(marks[0][0])):
            document_codes.append('document_extraction_incomplete')
        for row in rows:
            codes=list(document_codes);proof=None;exact=False;complete=False;asset_identity=None
            try:
                crop=row['crop'];assets=row['assets']
                if not crop or crop[0][0]!=0:raise ContentError('crop')
                _,pi,y0,y1=crop[0]
                if (not isinstance(pi,int) or not 0<=pi<len(doc) or not all(math.isfinite(v) for v in (y0,y1))
                        or not 0<=y0<y1<=doc[pi].rect.height):raise ContentError('crop')
                if len(assets)!=1 or assets[0][0]!=1:raise ContentError('asset')
                version,path,sha,size,info=assets[0]
                if not re.fullmatch('[0-9a-f]{64}',sha or '') or not size or size<=0:raise ContentError('asset')
                data,_=verified_pdf(path,sha,size,single=True)
                asset_identity={'source_sha256':digest,'asset_sha256':sha,'asset_bytes':size,
                                'asset_version':version,'registered_crop':crop}
                if row.get('qid','').startswith('Q-PDF-') and not row['qid'].startswith('Q-PDF-'+digest[:8]+'-p'+str(pi)+'-'):
                    codes.append('question_source_identity_mismatch')
                candidates=[i for i,m in enumerate(marks) if m[0]==pi and y0<=m[1][1]<y1 and m[2]==row['original_no']]
                if len(candidates)!=1:codes.append('question_boundary_identity_unverified')
                else:
                    index=candidates[0];expected=extract_question(doc,marks[index][2],'auto',mark_idx=index)
                    codes.extend(question_risks(doc,marks,index,expected))
                    complete=_contains_question_ink(doc[pi],expected,y0,y1)
                    if not complete:codes.append('crop_content_missing')
                    # A crop including an extra numbered question is not a
                    # teacher-confirmable warning: it changes answer identity.
                    if any(m[0]==pi and y0<=m[1][1]<y1 and i!=index for i,m in enumerate(marks)):
                        codes.append('crop_contains_other_question')
                    if len(crop)>1:
                        old_extra=_legacy_extras(doc,marks,index)
                        if not expected.cross_page and _same_regions(crop[1:],old_extra):
                            proof={'rule_version':RULE_VERSION,'registered_crop':crop,'primary_crop':[crop[0]],
                                   'source_sha256':digest,'asset_sha256':sha,'asset_bytes':size,'asset_version':version}
                        else:codes.append('unverified_extra_crop_regions')
                exact=_same_asset(doc,(pi,y0,y1),data)
                if not exact:codes.append('source_asset_mismatch')
                if any(is_section_heading(text) and y0<=box[1] and box[3]<=y1 for box,text in _lines_of(doc[pi])):
                    codes.append('section_heading_in_crop')
                pix=None
                with pymupdf.open(stream=data,filetype='pdf') as one:
                    pix=one[0].get_pixmap(colorspace=pymupdf.csGRAY,alpha=False)
                    if not any(v<245 for v in pix.samples):codes.append('empty_asset')
                old_codes=(info or {}).get('anomaly_codes',[])
                # Document-level extraction failures cannot be cleared merely
                # because one of the surviving crops looks complete.
                for code in old_codes:
                    if code in ('document_extraction_incomplete','legacy_crop_truncated','legacy_reported_anomaly','unspecified_anomaly'):
                        # A former extraction-error flag is not independent
                        # missing-content evidence once current full anchor
                        # coverage and exact complete source ink are proved.
                        if code!='document_extraction_incomplete' or not (coverage and complete and exact and not document_codes):
                            codes.append(code)
            except (ContentError,ValueError,TypeError,IndexError,KeyError,OSError):
                codes.append('asset_or_geometry_integrity_failed')
            codes=list(dict.fromkeys(codes))
            outcome='repair' if any(code not in SOFT_CODES for code in codes) else 'suspicious' if codes else 'normal'
            verified=outcome!='repair' and exact and complete and coverage and asset_identity is not None
            if outcome!='repair' and not verified:
                codes.append('current_integrity_proof_unverified');outcome='repair'
            result={'question_id':row['question_id'],'rule_version':RULE_VERSION,'outcome':outcome,'codes':codes,
                    'judgement_codes':[c for c in codes if c in SOFT_CODES],
                    'integrity_verified':verified}
            if verified:
                result['integrity_evidence']={**asset_identity,'source_asset_exact':True,
                                             'question_complete':True,'document_coverage_verified':True}
            if proof is not None and outcome!='repair':result['primary_crop_proof']=proof
            results.append(result)
    finally:doc.close()
    return results
