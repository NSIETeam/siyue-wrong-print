"""One integrity publication path for upload, explicit recheck and human review.

PDF work is performed outside SQL locks; immutable metadata and permission are
rechecked under the existing publication lock. No asset or historical output is
rewritten. Audit rows contain identities and conclusions, never file contents.
"""
import hashlib
import json
from pathlib import Path
from fastapi import HTTPException
from src.content_files import ContentError
from src.db import assets
from src.db.content_control import lock_lesson,invalidate_completed
from src.review_detection import RULE_VERSION


def _hash(value):return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':'),default=str).encode()).hexdigest()


def snapshot(conn,document_id):
    d=conn.execute("SELECT id,lesson_id,file_type,COALESCE(converted_pdf_path,original_path),trim(CASE WHEN file_type='PDF' THEN original_sha256 ELSE converted_pdf_sha256 END),status,original_bytes FROM source_document WHERE id=%s",(document_id,)).fetchone()
    if not d:raise HTTPException(404,'资料不存在')
    rows=conn.execute('''SELECT q.id,q.qid,q.original_no,q.review_status,q.is_anomaly,q.reviewed_at::text,q.reviewed_by,q.status,
      (SELECT jsonb_agg(jsonb_build_array(c.seq,c.page_idx,c.y_start,c.y_end) ORDER BY c.seq) FROM crop_region c WHERE c.question_id=q.id),
      (SELECT jsonb_agg(jsonb_build_array(a.version,a.asset_path,trim(a.asset_sha256),a.asset_bytes,a.render_info) ORDER BY a.version) FROM question_asset a WHERE a.question_id=q.id),q.question_no
      FROM question q WHERE q.source_document_id=%s ORDER BY q.id''',(document_id,)).fetchall()
    qs=[]
    for r in rows:
        crop=[[int(a),int(b),float(c),float(e)] for a,b,c,e in (r[8] or [])]
        registered=r[9] or []
        identity={'question_id':r[0],'version':registered[0][0] if len(registered)==1 else None,
                  'sha256':registered[0][2] if len(registered)==1 else None,'size':registered[0][3] if len(registered)==1 else None,'crop':crop}
        # Review consent covers the entire source PDF as well as the existing
        # asset identity. Keep the older asset token and output-cache contract
        # unchanged; this separate token is only for current review requests.
        review_identity={'asset_identity':identity,'source_sha256':d[4],'document_id':d[0],
                         'qid':r[1],'original_no':r[2],'rule_version':RULE_VERSION}
        legacy_token=_hash(review_identity)
        review_identity.update(question_no=r[10],source_bytes=d[6])
        if len(registered)>1:review_identity['registered_assets']=[[a[0],a[2],a[3]] for a in registered]
        qs.append({'question_id':r[0],'qid':r[1],'original_no':r[2],'status':r[3],'anomaly':r[4],
                   'reviewed_at':r[5],'reviewed_by':r[6],'question_status':r[7],'crop':crop,'assets':registered,
                   'asset_token':_hash(identity if registered else {**identity,'version':0,'sha256':d[4]}),'content_token':_hash(review_identity),
                   'document_id':d[0],'source_sha256':d[4],'source_type':d[2],'asset_identity':identity,
                   'question_no':r[10],'source_bytes':d[6],'legacy_content_token':legacy_token})
    return {'document_id':d[0],'lesson_id':d[1],'file_type':d[2],'source':d[3],'source_sha256':d[4],
            'document_status':d[5],'questions':qs}


def _check_paths(value,roots):
    paths=[value['source']]+[a[1] for q in value['questions'] for a in q['assets']]
    if any(not path or not any(Path(path).resolve().is_relative_to(Path(root).resolve()) for root in roots) for path in paths):
        raise ContentError('资料文件路径不在允许目录')


def inspect(value,roots):
    from src.pdf_runtime import run
    try:_check_paths(value,roots)
    except ContentError:
        return [{'question_id':q['question_id'],'rule_version':RULE_VERSION,'outcome':'repair','codes':['file_path_not_allowed']} for q in value['questions']]
    return run('review',{'source':value['source'],'source_sha256':value['source_sha256'],'questions':value['questions']})['results']


def integrity_matches(question,result):
    """A human judgement requires a current, complete source/crop byte proof.

    A known warning name or a client-provided token is never such a proof. This
    checks only the bounded worker's server-owned evidence against the current
    immutable registration; it cannot downgrade a repair result.
    """
    proof=result.get('integrity_evidence') or {}
    registered=question['assets']
    if (result.get('outcome') not in ('normal','suspicious') or result.get('rule_version')!=RULE_VERSION
            or result.get('question_id')!=question['question_id']
            or result.get('integrity_verified') is not True or len(registered)!=1
            or type(proof.get('asset_version')) is not int or type(proof.get('asset_bytes')) is not int):return False
    asset=registered[0]
    return (proof.get('source_sha256')==question['source_sha256']
            and proof.get('asset_sha256')==asset[2] and proof.get('asset_bytes')==asset[3]
            and proof.get('asset_version')==asset[0] and proof.get('registered_crop')==question['crop']
            and proof.get('source_asset_exact') is True and proof.get('question_complete') is True
            and proof.get('document_coverage_verified') is True)


def checked_result(question,result):
    """Fail closed if a worker emits a usable verdict without its proof."""
    if result.get('outcome') not in ('normal','suspicious','repair'):
        raise ContentError('检测结论格式无效，未发布审核结果')
    if result.get('outcome') in ('normal','suspicious') and not integrity_matches(question,result):
        return {**result,'outcome':'repair','integrity_verified':False,
                'codes':list(dict.fromkeys([*result.get('codes',[]),'current_integrity_proof_unverified']))}
    return result


def _append(conn,q,result,source,teacher=None,reason=None,*,manual_confirm=False,reviewed_at=None):
    evidence={'question_id':q['question_id'],'content_token':q['content_token'],'codes':result.get('codes',[]),
              'original_anomaly':q['anomaly'],'source':source,'reason':reason,
              'asset_versions':[a[0] for a in q['assets']],'asset_sha256':[a[2] for a in q['assets']],
              'document_id':q['document_id'],'source_sha256':q['source_sha256'],'source_type':q['source_type'],'crop':q['crop'],
              'question_no':q['question_no'],'source_bytes':q['source_bytes'],
              'qid':q['qid'],'original_no':q['original_no'],'rule_version':RULE_VERSION,
              'integrity_verified':result.get('integrity_verified') is True,
              'integrity_evidence':result.get('integrity_evidence'),
              'judgement_codes':result.get('judgement_codes',[]),
              'asset_identity':q['asset_identity'],'registered_assets':[[a[0],a[2],a[3]] for a in q['assets']],
              'manual_override':manual_confirm,'reviewed_at':reviewed_at,
              'manual_confirmation':('教师已核对原PDF及当前裁片，确认题号正确、题干完整、可以用于教学' if manual_confirm else None)}
    if result.get('primary_crop_proof'):evidence['primary_crop_proof']=result['primary_crop_proof']
    last=conn.execute('''SELECT outcome,evidence,actor_teacher_id FROM question_review_event WHERE question_id=%s AND content_token=%s
                         AND rule_version=%s AND source=%s ORDER BY id DESC LIMIT 1''',(q['question_id'],q['content_token'],RULE_VERSION,source)).fetchone()
    if last and last[0]==result['outcome'] and last[1].get('codes',[])==result.get('codes',[]) and last[2]==teacher and last[1].get('manual_override',False)==manual_confirm and last[1].get('reviewed_at')==reviewed_at:return
    conn.execute('''INSERT INTO question_review_event(question_id,content_token,rule_version,source,outcome,actor_teacher_id,evidence)
                    VALUES(%s,%s,%s,%s,%s,%s,%s::jsonb)''',
                 (q['question_id'],q['content_token'],RULE_VERSION,source,result['outcome'],teacher,json.dumps(evidence,ensure_ascii=False)))


def _register_primary_proof(conn,q,result):
    proof=result.get('primary_crop_proof')
    if not proof:return
    if len(q['assets'])!=1 or q['assets'][0][0]!=1 or result['outcome']=='repair':raise ContentError('有效裁切证明身份不一致')
    identity={'registered_crop':q['crop'],'primary_crop':[q['crop'][0]],'source_sha256':q['source_sha256'],
              'asset_sha256':q['assets'][0][2],'asset_bytes':q['assets'][0][3],'asset_version':q['assets'][0][0]}
    if proof.get('rule_version') not in ('pdf-integrity-2','pdf-integrity-3') or any(proof.get(k)!=v for k,v in identity.items()):
        raise ContentError('有效裁切证明与当前来源、裁片或区域不一致')
    old=q['assets'][0][4] or {};existing=old.get('primary_crop_proof')
    if existing is not None and existing!=proof:
        # A new rule may independently reproduce the same old proof. Keep the
        # old immutable evidence; never rewrite it merely to change its label.
        if existing.get('rule_version') not in ('pdf-integrity-2','pdf-integrity-3') or any(existing.get(k)!=v for k,v in identity.items()):
            raise ContentError('已有有效裁切证明不同，未覆盖历史登记')
    if existing is None:
        conn.execute('UPDATE question_asset SET render_info=%s::jsonb WHERE question_id=%s AND version=1',
                     (json.dumps({**old,'primary_crop_proof':proof}),q['question_id']))


def publish_prechecked(conn,question_id,result):
    """Trusted material preparer only, within the all-class import transaction."""
    did=conn.execute('SELECT source_document_id FROM question WHERE id=%s',(question_id,)).fetchone()[0]
    q=next(q for q in snapshot(conn,did)['questions'] if q['question_id']==question_id)
    # Before insertion, the importer addresses this same prepared row by its
    # immutable qid; every later check uses the allocated database identity.
    if result.get('question_id') not in (q['question_id'],q['qid']):raise ContentError('预检查题目身份不一致')
    result={**result,'question_id':q['question_id']}
    result=checked_result(q,result)
    _append(conn,q,result,'system_auto')
    if result['outcome']=='normal':
        meta=assets.metadata(conn,question_id);stamp=assets.bind_verified_content(conn,meta,meta['size'])
        conn.execute("UPDATE question SET review_status='approved',is_anomaly=false,reviewed_at=%s::timestamptz,reviewed_by=NULL WHERE id=%s",(stamp,question_id))
        _append(conn,q,{'outcome':'approved','codes':[]},'system_auto')


def recheck_document(conn,document_id,*,teacher=None,source='system_recheck',roots):
    if teacher is not None:
        from src.api.ownership import document
        document(conn,teacher,document_id,manage=True)
    before=snapshot(conn,document_id);conn.commit()
    results=inspect(before,roots)
    if len(results)!=len(before['questions']) or {r.get('question_id') for r in results}!={q['question_id'] for q in before['questions']}:
        raise ContentError('检测结果不完整或题目身份不一致，未发布审核结论')
    lock_lesson(conn,before['lesson_id'])
    if teacher is not None:
        from src.api.ownership import document
        document(conn,teacher,document_id,manage=True)
    now=snapshot(conn,document_id)
    if _hash(before)!=_hash(now):raise HTTPException(409,'检测期间资料或审核状态已变化，请刷新；未覆盖原记录')
    changed=False
    for index,(q,result) in enumerate(zip(now['questions'],results)):
        if q['question_id']!=result['question_id']:raise ContentError('检测结果题目身份不一致')
        result=checked_result(q,result)
        results[index]=result
        _append(conn,q,result,source)
        _register_primary_proof(conn,q,result)
        if q['question_status']!='active' or now['document_status']!='active':continue
        if result['outcome']=='normal':
            # Existing human approval/rejection remains a human conclusion.
            # A proved false-positive flag can be cleared without changing it.
            if q['status']=='pending' and q['reviewed_at'] is None:
                meta=assets.metadata(conn,q['question_id']);stamp=assets.bind_verified_content(conn,meta,meta['size'])
                conn.execute("UPDATE question SET review_status='approved',is_anomaly=false,reviewed_at=%s::timestamptz,reviewed_by=NULL WHERE id=%s",(stamp,q['question_id']))
                _append(conn,q,{'outcome':'approved','codes':[]},'system_auto');changed=True
            elif q['anomaly']:
                conn.execute('UPDATE question SET is_anomaly=false WHERE id=%s',(q['question_id'],));changed=True
        else:
            # Machine diagnostics remain visible even after a teacher has
            # approved this exact content. The separate consent predicate
            # determines teaching eligibility; no machine proof is forged.
            if not q['anomaly']:
                conn.execute('UPDATE question SET is_anomaly=true WHERE id=%s',(q['question_id'],));changed=True
    if changed:invalidate_completed(conn,now['lesson_id'])
    conn.commit()
    return results


def info_many(conn,question_ids):
    if not question_ids:return {}
    rows=conn.execute('''SELECT DISTINCT ON(question_id) question_id,content_token,rule_version,source,outcome,evidence,created_at::text,actor_teacher_id
      FROM question_review_event WHERE question_id=ANY(%s) ORDER BY question_id,id DESC''',(question_ids,)).fetchall()
    return {r[0]:{'content_token':r[1],'rule_version':r[2],'source':r[3],'outcome':r[4],'evidence':r[5],
                  'at':r[6],'teacher_id':r[7]} for r in rows}


def question_info(conn,question_id,meta=None):
    row=conn.execute('SELECT source_document_id,review_status,is_anomaly,reviewed_by FROM question WHERE id=%s',(question_id,)).fetchone()
    if not row:raise HTTPException(404,'题目不存在')
    value=snapshot(conn,row[0]);q=next(q for q in value['questions'] if q['question_id']==question_id)
    check=conn.execute("SELECT outcome,evidence,rule_version,created_at::text FROM question_review_event WHERE question_id=%s AND content_token=ANY(%s) AND rule_version=%s AND source<>'teacher' AND outcome IN ('normal','suspicious','repair') ORDER BY id DESC LIMIT 1",(question_id,[q['content_token'],q['legacy_content_token']],RULE_VERSION)).fetchone()
    decision=conn.execute("SELECT source,outcome,created_at::text,actor_teacher_id FROM question_review_event WHERE question_id=%s AND content_token=%s AND rule_version=%s AND outcome IN ('approved','rejected') ORDER BY id DESC LIMIT 1",(question_id,q['content_token'],RULE_VERSION)).fetchone()
    outcome=check[0] if check else 'repair' if q['anomaly'] else 'suspicious'
    codes=check[1].get('codes',[]) if check else ['not_checked_with_current_rules']
    verified=bool(check and integrity_matches(q,{**check[1],'outcome':check[0],'rule_version':check[2]}))
    active=q['question_status']=='active' and value['document_status']=='active'
    can_confirm=active;blocked_reason=None if active else '当前题目或资料已停用，不能从普通审核入口确认'
    if meta is not None and meta.get('token')!=q['asset_token']:
        can_confirm=False;verified=False;outcome='repair';codes=['content_identity_mismatch']
        blocked_reason='当前来源或裁片身份已变化，请刷新，未沿用旧审核'
    approval=conn.execute(f"SELECT ({assets.CONTENT_REVIEW_APPROVED_SQL}),({assets.MANUAL_CONTENT_APPROVAL_SQL}) FROM question q WHERE q.id=%s",(question_id,)).fetchone()
    technical=False;technical_reason=None
    try:
        if meta is None:meta=assets.metadata(conn,question_id,candidate=True)
        from src.api.deps import ALLOWED_ROOTS
        assets.verify_technical(meta,roots=ALLOWED_ROOTS)
        technical=True
    except ContentError as error:
        technical_reason=str(error)
    except (OSError,ValueError,TypeError):
        technical_reason='文件读取或几何校验失败，技术上不可打印；请联系教务核查，未改变原文件'
    category='repair' if outcome=='repair' or not verified else 'automatic' if outcome=='normal' else 'manual'
    source=decision[0] if decision else 'teacher' if row[3] else None
    original_url=f"/api/documents/{row[0]}/original.pdf?content={q['source_sha256']}"
    page=q['crop'][0][1] if q['crop'] else None
    return {'content_token':q['content_token'],'review_category':category,'review_source':source,
            'detection':{'rule_version':check[2] if check else None,'outcome':outcome,'codes':codes,'at':check[3] if check else None,
                         'judgement_codes':check[1].get('judgement_codes',[]) if check else [],'integrity_verified':verified},
            'can_confirm':can_confirm,'confirmation_blocked_reason':blocked_reason,
            'content_approved':bool(approval[0]),'manual_override':bool(approval[1]),
            'requires_manual_confirmation':outcome!='normal' or not verified,
            'technical_printable':technical,'technical_blocked_reason':technical_reason,
            'integrity_verified':verified,'current_evidence':check[1].get('integrity_evidence') if check else None,
            'source_page_idx':page,'source_page_url':original_url+f'#page={page+1}' if page is not None else None,
            'crop_regions':[{'seq':r[0],'page_idx':r[1],'y_start':r[2],'y_end':r[3]} for r in q['crop']],
            'original_pdf_url':original_url}


def manual_review(conn,question_id,body,teacher,roots):
    before_doc=conn.execute('SELECT source_document_id FROM question WHERE id=%s',(question_id,)).fetchone()
    if not before_doc:raise HTTPException(404,'题目不存在')
    from src.api.ownership import document
    document(conn,teacher,before_doc[0],manage=True)
    before=snapshot(conn,before_doc[0]);q=next(q for q in before['questions'] if q['question_id']==question_id)
    if q['question_status']!='active' or before['document_status']!='active':raise HTTPException(409,'当前题目或资料已停用，不能从普通审核入口修改')
    if body.content_token is not None and body.content_token!=q['content_token']:raise HTTPException(409,'审核内容版本已变化，请刷新；未通过其他版本')
    conn.commit()
    checked=None
    if body.status=='approved':
        # The server still records its actual diagnostic. A content judgement
        # may contradict it; this does not certify bytes or printable geometry.
        try:
            results=inspect(before,roots)
            if len(results)!=len(before['questions']) or {r.get('question_id') for r in results}!={r['question_id'] for r in before['questions']}:
                raise ContentError('检测结果不完整或题目身份不一致')
            checked=checked_result(q,next(r for r in results if r['question_id']==question_id))
        except ContentError:
            checked={'question_id':question_id,'rule_version':RULE_VERSION,'outcome':'repair','codes':['technical_check_unavailable'],'integrity_verified':False}
        if checked['outcome']!='normal' and (not body.manual_confirm or body.content_token is None):
            raise HTTPException(409,'请核对原PDF及当前裁片，确认题号正确、题干完整、可以用于教学，并使用当前版本执行人工确认通过')
        if body.manual_confirm and body.content_token is None:raise HTTPException(409,'人工确认必须提交当前内容版本，请刷新')
    lock_lesson(conn,before['lesson_id']);document(conn,teacher,before_doc[0],manage=True)
    now=snapshot(conn,before_doc[0])
    if _hash(before)!=_hash(now):raise HTTPException(409,'审核输入或结论已变化，请刷新；未覆盖原记录')
    existing=conn.execute(f"SELECT ({assets.MANUAL_CONTENT_APPROVAL_SQL}) FROM question q WHERE q.id=%s",(question_id,)).fetchone()[0]
    if q['status']==body.status and existing and body.status=='approved':
        conn.commit();return
    if body.resolve_anomaly and not body.manual_confirm:raise HTTPException(409,'请使用核对当前版本的人工确认入口')
    stamp=None
    if body.status=='approved':
        if body.manual_confirm:
            # Stamp an explicit content decision. Do not manufacture a machine
            # primary-crop proof or verified-byte review_binding.
            stamp=conn.execute('SELECT clock_timestamp()::text').fetchone()[0]
        else:
            _register_primary_proof(conn,q,checked)
            meta=assets.metadata(conn,question_id);stamp=assets.bind_verified_content(conn,meta,meta['size'])
        previous=conn.execute("SELECT outcome,evidence FROM question_review_event WHERE question_id=%s AND content_token=ANY(%s) AND rule_version=%s AND source<>'teacher' AND outcome IN ('normal','suspicious','repair') ORDER BY id DESC LIMIT 1",(question_id,[q['content_token'],q['legacy_content_token']],RULE_VERSION)).fetchone()
        # Re-reading identical bytes for a teacher vote does not relabel or
        # retime an unchanged machine verdict. Changed diagnostics append.
        if not previous or previous[0]!=checked['outcome'] or previous[1].get('codes',[])!=checked.get('codes',[]):
            _append(conn,q,checked,'system_recheck')
    conn.execute('UPDATE question SET review_status=%s,review_note=%s,reviewed_at=COALESCE(%s::timestamptz,clock_timestamp()),reviewed_by=%s WHERE id=%s',
                 (body.status,body.note,stamp,teacher,question_id))
    _append(conn,q,{**(checked or {}),'outcome':body.status,'codes':checked['codes'] if checked else []},'teacher',teacher,
            body.note.strip() or ('已核对原PDF及当前裁片，确认题号正确、题干完整、可以用于教学' if body.status=='approved' else '教师标记需修复'),
            manual_confirm=bool(body.status=='approved' and body.manual_confirm),reviewed_at=stamp)
    invalidate_completed(conn,before['lesson_id'])
    conn.commit()
