"""Resolve one reviewed content identity using existing asset render_info only."""
import hashlib
import json
from pathlib import Path
import pymupdf
from src.content_files import ContentError,verified_pdf,visible_box

# Alias q is fixed at the query call sites. Legacy: exactly version1, not an
# arbitrary MAX(version). A binding, if present, must match the current row.
APPROVED_CONTENT_SQL = """(
 (NOT EXISTS (SELECT 1 FROM question_asset av WHERE av.question_id=q.id)
  AND EXISTS(SELECT 1 FROM source_document ad WHERE ad.id=q.source_document_id
    AND trim(CASE WHEN ad.file_type='PDF' THEN ad.original_sha256 ELSE ad.converted_pdf_sha256 END) ~ '^[0-9a-f]{64}$'))
 OR EXISTS (SELECT 1 FROM question_asset av WHERE av.question_id=q.id
   AND av.version=1 AND (SELECT COUNT(*) FROM question_asset ax WHERE ax.question_id=q.id)=1
   AND trim(av.asset_sha256) ~ '^[0-9a-f]{64}$' AND av.asset_bytes>0
   AND ((av.version=1 AND (SELECT COUNT(*) FROM question_asset ax WHERE ax.question_id=q.id)=1
         AND av.render_info->'review_binding' IS NULL)
     OR (av.render_info->'review_binding'->>'sha256'=trim(av.asset_sha256)
         AND av.render_info->'review_binding'->>'version'=av.version::text
         AND av.render_info->'review_binding'->>'size'=av.asset_bytes::text
         AND av.render_info->'review_binding'->>'reviewed_at'=q.reviewed_at::text
         AND av.render_info->'review_binding'->'crop'=(SELECT jsonb_agg(jsonb_build_array(c.seq,c.page_idx,c.y_start,c.y_end) ORDER BY c.seq) FROM crop_region c WHERE c.question_id=q.id))))
)"""
PRIMARY_CROP_PROOF_SQL = """EXISTS(SELECT 1 FROM question_asset ap JOIN source_document dp ON dp.id=q.source_document_id
 WHERE ap.question_id=q.id AND ap.version=1
 AND ap.render_info->'primary_crop_proof'->>'rule_version' IN ('pdf-integrity-2','pdf-integrity-3')
 AND ap.render_info->'primary_crop_proof'->>'source_sha256'=trim(CASE WHEN dp.file_type='PDF' THEN dp.original_sha256 ELSE dp.converted_pdf_sha256 END)
 AND ap.render_info->'primary_crop_proof'->>'asset_sha256'=trim(ap.asset_sha256)
 AND ap.render_info->'primary_crop_proof'->>'asset_bytes'=ap.asset_bytes::text
 AND ap.render_info->'primary_crop_proof'->>'asset_version'=ap.version::text
 AND ap.render_info->'primary_crop_proof'->'registered_crop'=(SELECT jsonb_agg(jsonb_build_array(c.seq,c.page_idx,c.y_start,c.y_end) ORDER BY c.seq) FROM crop_region c WHERE c.question_id=q.id)
 AND ap.render_info->'primary_crop_proof'->'primary_crop'=(SELECT jsonb_agg(jsonb_build_array(c.seq,c.page_idx,c.y_start,c.y_end)) FROM crop_region c WHERE c.question_id=q.id AND c.seq=0))"""
APPROVED_CONTENT_SQL = "(EXISTS(SELECT 1 FROM crop_region ac WHERE ac.question_id=q.id AND ac.seq=0) AND ((SELECT COUNT(*) FROM crop_region ac WHERE ac.question_id=q.id)=1 OR " + PRIMARY_CROP_PROOF_SQL + ") AND " + APPROVED_CONTENT_SQL + ")"


# A teacher attests to current registered content, not to machine source/crop
# completeness. Every immutable identity field is compared in SQL so approval
# ceases to apply after a metadata change, even before another detection run.
MANUAL_CONTENT_APPROVAL_SQL = """EXISTS(SELECT 1 FROM question_review_event he
 WHERE he.question_id=q.id AND he.source='teacher' AND he.outcome='approved'
 AND he.rule_version='pdf-integrity-3' AND he.actor_teacher_id=q.reviewed_by
 AND he.evidence->>'manual_override'='true'
 AND he.evidence->>'reviewed_at'=q.reviewed_at::text
 AND he.evidence->>'document_id'=q.source_document_id::text
 AND he.evidence->>'source_sha256'=(SELECT trim(CASE WHEN hd.file_type='PDF' THEN hd.original_sha256 ELSE hd.converted_pdf_sha256 END) FROM source_document hd WHERE hd.id=q.source_document_id)
 AND he.evidence->>'qid'=q.qid AND he.evidence->>'original_no'=q.original_no
 AND he.evidence->'question_no'=COALESCE(to_jsonb(q.question_no),'null'::jsonb)
 AND he.evidence->'source_bytes'=COALESCE((SELECT to_jsonb(hd.original_bytes) FROM source_document hd WHERE hd.id=q.source_document_id),'null'::jsonb)
 AND he.evidence->'asset_identity'=jsonb_build_object('question_id',q.id,
   'version',(SELECT CASE WHEN count(*)=1 THEN min(hv.version) ELSE NULL END FROM question_asset hv WHERE hv.question_id=q.id),
   'sha256',(SELECT CASE WHEN count(*)=1 THEN min(trim(hv.asset_sha256)) ELSE NULL END FROM question_asset hv WHERE hv.question_id=q.id),
   'size',(SELECT CASE WHEN count(*)=1 THEN min(hv.asset_bytes) ELSE NULL END FROM question_asset hv WHERE hv.question_id=q.id),
   'crop',COALESCE((SELECT jsonb_agg(jsonb_build_array(hc.seq,hc.page_idx,hc.y_start,hc.y_end) ORDER BY hc.seq) FROM crop_region hc WHERE hc.question_id=q.id),'[]'::jsonb))
 AND he.evidence->'registered_assets'=COALESCE((SELECT jsonb_agg(jsonb_build_array(hv.version,trim(hv.asset_sha256),hv.asset_bytes) ORDER BY hv.version) FROM question_asset hv WHERE hv.question_id=q.id),'[]'::jsonb))"""
APPROVED_CONTENT_SQL = '(' + APPROVED_CONTENT_SQL + ' OR ' + MANUAL_CONTENT_APPROVAL_SQL + ')'
EXPLICIT_MANUAL_REVIEW_SQL = """EXISTS(SELECT 1 FROM question_review_event hm
 WHERE hm.question_id=q.id AND hm.source='teacher' AND hm.outcome='approved'
 AND hm.actor_teacher_id=q.reviewed_by AND hm.evidence->>'manual_override'='true'
 AND hm.evidence->>'reviewed_at'=q.reviewed_at::text)"""
CONTENT_REVIEW_APPROVED_SQL = "(q.review_status='approved' AND (" + MANUAL_CONTENT_APPROVAL_SQL + ' OR (NOT q.is_anomaly AND NOT (' + EXPLICIT_MANUAL_REVIEW_SQL + ') AND ' + APPROVED_CONTENT_SQL + ')))'


def metadata_many(conn,question_ids,*,candidate=False):
    with conn.cursor() as cur:
        cur.execute(f"""SELECT q.id,q.review_status,q.is_anomaly,q.reviewed_at::text,
                       d.file_type,COALESCE(d.converted_pdf_path,d.original_path),
                       CASE WHEN d.file_type='PDF' THEN d.original_sha256 ELSE d.converted_pdf_sha256 END,
                       (SELECT jsonb_agg(jsonb_build_array(c.seq,c.page_idx,c.y_start,c.y_end) ORDER BY c.seq) FROM crop_region c WHERE c.question_id=q.id),
                       (SELECT jsonb_agg(jsonb_build_array(a.version,a.asset_path,trim(a.asset_sha256),a.asset_bytes,a.render_info) ORDER BY a.version) FROM question_asset a WHERE a.question_id=q.id),
                       q.qid,q.original_no,q.override_template,d.original_name,({MANUAL_CONTENT_APPROVAL_SQL}),d.original_bytes
                       FROM question q JOIN source_document d ON d.id=q.source_document_id WHERE q.id=ANY(%s)""",(question_ids,))
        rows=cur.fetchall()
    return {row[0]:_decode(row,candidate=candidate) for row in rows}


def metadata(conn,question_id,*,candidate=False):
    result=metadata_many(conn,[question_id],candidate=candidate)
    if question_id not in result:raise ContentError('题目不存在')
    return result[question_id]


def _decode(row,*,candidate=False):
    crop=[[int(a),int(b),float(c),float(d)] for a,b,c,d in (row[7] or [])]
    assets=row[8] or []
    if not crop or crop[0][0]!=0:raise ContentError('多段/缺失裁切需人工处理，未作为完整单题放行')
    result={'question_id':row[0],'status':row[1],'anomaly':row[2],'reviewed_at':row[3],
            'source_type':row[4],'source':row[5],'source_sha256':row[6],'crop':crop,'assets':assets,
            'qid':row[9],'original_no':row[10],'override_template':row[11],'source_file':row[12],
            'manual_override':bool(row[13]) if len(row)>13 else False,'source_bytes':row[14] if len(row)>14 else None}
    if assets:
        if len(assets)!=1 or assets[0][0]!=1:
            raise ContentError('资产登记来源无法唯一确认，未自动选择版本或覆盖；需技术核查历史记录')
        version,path,sha,size,info=assets[-1]
        result.update(version=version,path=path,sha256=sha,size=size,info=info or {})
        if not sha or len(sha)!=64 or not size or size<=0:raise ContentError('资产完整性登记缺失，未回退旧版本')
    else:
        if not row[6]:raise ContentError('旧来源缺少可核对SHA，不能证明裁切来源')
        result.update(version=0,path=row[5],sha256=row[6].strip(),size=None,info={})
    if len(crop)!=1:
        proof=result['info'].get('primary_crop_proof',{})
        if not (candidate or result['manual_override'] or (proof.get('rule_version') in ('pdf-integrity-2','pdf-integrity-3') and proof.get('registered_crop')==crop
                and proof.get('primary_crop')==[crop[0]] and proof.get('source_sha256')==str(row[6] or '').strip()
                and proof.get('asset_sha256')==result['sha256'] and proof.get('asset_bytes')==result['size']
                and proof.get('asset_version')==result['version'])):
            raise ContentError('多段裁切尚无同源完整性证明，未忽略额外内容')
        result['registered_crop']=crop
        result['crop']=[crop[0]]
    # Canonical content key; only non-secret identity/geometry, never a credential.
    identity={k:result[k] for k in ('question_id','version','sha256','size')};identity['crop']=crop
    result['token']=hashlib.sha256(json.dumps(identity,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    return result


def binding_matches(meta):
    binding=meta['info'].get('review_binding')
    if not binding:
        return len(meta['assets'])==1 and meta['version']==1
    return (binding.get('version')==meta['version'] and binding.get('sha256')==meta['sha256'] and binding.get('size')==meta['size']
            and binding.get('crop')==meta.get('registered_crop',meta['crop']) and binding.get('reviewed_at')==meta['reviewed_at'])


def read_content(meta,*,candidate=False,roots=None):
    if roots is not None:
        path=Path(meta['path']).resolve()
        if not any(path.is_relative_to(Path(root).resolve()) for root in roots):raise ContentError('题目资产路径不在允许目录')
    if meta.get('manual_override') and not candidate:
        verify_source(meta,roots=roots)
    if meta['assets']:
        if meta['status']=='approved' and not binding_matches(meta) and not meta.get('manual_override') and not candidate:
            raise ContentError('当前资产版本没有可证明的审核绑定，须人工核验；未回退旧题')
        data,_=verified_pdf(meta['path'],meta['sha256'],meta['size'],single=True)
        return data
    # Never silently render only the first region of an unmaterialized legacy
    # multi-crop. A teacher's judgement does not create missing PDF bytes.
    if len(meta.get('registered_crop',meta['crop']))!=1:
        raise ContentError('旧题没有包含全部裁切区域的独立PDF资产，技术上不可打印；未忽略额外区域')
    # Explicit, checked legacy zero-asset path. Same vector crop for every consumer.
    data,_=verified_pdf(meta['source'],meta['source_sha256'].strip())
    seq,pi,y0,y1=meta['crop'][0]
    from src.pdf_runtime import enabled,run
    if enabled():return run('crop',{'crop':[pi,y0,y1]},{'input.bin':data})['data']
    from src.models import CropRegion
    with pymupdf.open(stream=data,filetype='pdf') as source:
        CropRegion(pi,y0,y1).validate(source)
        with pymupdf.open() as output:
            page=output.new_page(width=source[pi].rect.width,height=y1-y0)
            page.show_pdf_page(page.rect,source,pi,clip=pymupdf.Rect(0,y0,source[pi].rect.width,y1))
            return output.tobytes()


def approve_binding(conn,meta,verified_data=None):
    # Internal integrity registration for immutable uploads. This is not a
    # version picker or an extra teacher confirmation step.
    data=read_content(meta,candidate=True) if verified_data is None else verified_data
    return bind_verified_content(conn,meta,len(data))


def bind_verified_content(conn,meta,verified_size):
    """Internal publication after the bounded integrity worker verified bytes.

    Callers must recheck immutable metadata under the publication lock first.
    Size is the registered size checked in that worker, never client input.
    """
    if meta['assets'] and verified_size!=meta['size']:raise ContentError('已检查资产长度不一致')
    with conn.cursor() as cur:
        cur.execute('SELECT EXISTS(SELECT 1 FROM answer_record WHERE question_id=%s)',(meta['question_id'],))
        has_answers=cur.fetchone()[0]
        if meta['assets'] and not binding_matches(meta) and (has_answers or meta['info'].get('review_binding')):
            raise ContentError('已有作答与资产登记校验冲突，保留原记录；需技术核查')
        cur.execute('SELECT clock_timestamp()::text');reviewed_at=cur.fetchone()[0]
        if meta['assets']:
            binding={'version':meta['version'],'sha256':meta['sha256'],'size':verified_size,'crop':meta.get('registered_crop',meta['crop']),'reviewed_at':reviewed_at}
            info={**meta['info'],'review_binding':binding}
            cur.execute('UPDATE question_asset SET render_info=%s::jsonb WHERE question_id=%s AND version=%s',(json.dumps(info),meta['question_id'],meta['version']))
    return reviewed_at


def verify_source(meta,*,roots=None):
    """Technical source checks never accept a teacher attestation as file proof."""
    path=Path(meta['source']).resolve()
    if roots is not None and not any(path.is_relative_to(Path(root).resolve()) for root in roots):
        raise ContentError('源PDF路径不在允许目录')
    digest=str(meta.get('source_sha256') or '').strip()
    if len(digest)!=64:raise ContentError('源PDF身份登记缺失，技术上不可打印')
    raw,_=verified_pdf(path,digest,meta.get('source_bytes') if meta['source_type']=='PDF' else None)
    from src.pdf_runtime import run
    run('validate',{'crop_regions':meta.get('registered_crop',meta['crop'])},{'input.bin':raw})


def verify_technical(meta,*,roots=None):
    """Read current bytes, SHA and geometry; content completeness stays human."""
    verify_source(meta,roots=roots)
    data=read_content(meta,candidate=True,roots=roots)
    visible_box(data)
    return data
