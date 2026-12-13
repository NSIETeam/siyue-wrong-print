"""Explicit, pending-only repair from verified native PDF anchors.

No caller-supplied numbers/coordinates, historical rewrites or automatic approval.
Every replacement is generated into an exclusive directory; former files remain.
"""
import hashlib
import json
import math
from pathlib import Path
import re
import uuid
from fastapi import HTTPException
from src.config import DATA_DIR
from src.content_files import ContentError, verified_pdf
from src.db import service
from src.db.content_control import lock_lesson

REPAIR_ROOT = DATA_DIR / 'review_repairs'
REPAIR_RULE = 'source-anchor-repair-1'
REASON = '教师明确请求依据原PDF题号字形校正题号与标题边界；保留原文件和历史证据，重新审核'


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                     ensure_ascii=False, default=str).encode()).hexdigest()


def _authorized(conn, teacher, document_id):
    from src.api.ownership import document
    document(conn, teacher, document_id, manage=True)
    row = conn.execute('''SELECT d.owner_teacher_id FROM source_document d JOIN teacher t ON t.id=d.owner_teacher_id
      WHERE d.id=%s AND d.owner_teacher_id=%s AND t.active AND d.status='active' AND d.file_type='PDF'
      AND siyue_document_visible_for(d.id,%s)''', (document_id, teacher, teacher)).fetchone()
    if not row: raise HTTPException(404, '资料不存在或无负责教师管理权限')


def _snapshot(conn, document_id):
    row = conn.execute('SELECT to_jsonb(d) FROM source_document d WHERE id=%s', (document_id,)).fetchone()
    if not row: raise HTTPException(404, '资料不存在')
    questions = [r[0] for r in conn.execute('SELECT to_jsonb(q) FROM question q WHERE source_document_id=%s ORDER BY id', (document_id,))]
    ids = [q['id'] for q in questions]
    return {'document': row[0], 'questions': questions,
            'crops': [r[0] for r in conn.execute('SELECT to_jsonb(c) FROM crop_region c WHERE question_id=ANY(%s) ORDER BY question_id,seq', (ids,))],
            'assets': [r[0] for r in conn.execute('SELECT to_jsonb(a) FROM question_asset a WHERE question_id=ANY(%s) ORDER BY question_id,version', (ids,))]}


def _document_token(value):
    """Content token excludes later review decisions, not source/asset geometry."""
    d = value['document']
    return _hash({'document': {k: d.get(k) for k in ('id', 'owner_teacher_id', 'lesson_id', 'file_type', 'original_path', 'original_sha256', 'original_bytes')},
                  'questions': [{k: q.get(k) for k in ('id', 'qid', 'original_no', 'question_no', 'page_idx', 'occurrence', 'content_height_pt', 'template_height_pt', 'override_template')} for q in value['questions']],
                  'crops': [{k: c.get(k) for k in ('question_id', 'seq', 'page_idx', 'y_start', 'y_end')} for c in value['crops']],
                  'assets': [{k: a.get(k) for k in ('id', 'question_id', 'version', 'asset_path', 'asset_sha256', 'asset_bytes')} for a in value['assets']]})


def _pending(value):
    if not value['questions'] or any(q['review_status'] != 'pending' or q['status'] != 'active' for q in value['questions']):
        raise HTTPException(409, '仅尚未审核、没有历史使用的题目可受控校正；未改变原题')
    for q in value['questions']:
        crops = [c for c in value['crops'] if c['question_id'] == q['id']]
        assets = [a for a in value['assets'] if a['question_id'] == q['id']]
        if len(crops) != 1 or crops[0]['seq'] != 0 or len(assets) != 1 or assets[0]['version'] != 1:
            raise HTTPException(409, '旧题裁切或资产登记不唯一，无法安全映射；请先核查')


def _unused(conn, value):
    ids = [q['id'] for q in value['questions']]; did = value['document']['id']
    if conn.execute('SELECT 1 FROM answer_record WHERE question_id=ANY(%s) LIMIT 1', (ids,)).fetchone():
        raise HTTPException(409, '资料已存在学生作答，不能原地校正；历史答案及题目保持原样')
    if conn.execute('SELECT 1 FROM print_task_item WHERE question_id=ANY(%s) LIMIT 1', (ids,)).fetchone():
        raise HTTPException(409, '资料已被历史打印引用，不能原地校正')
    sessions = [r[0] for r in conn.execute('''SELECT DISTINCT s.id FROM classroom_session s
      WHERE EXISTS(SELECT 1 FROM session_document sd WHERE sd.session_id=s.id AND sd.document_id=%s)
       OR (s.lesson_id=%s AND NOT %s)''', (did, value['document']['lesson_id'], value['document']['association_only']))]
    # Some older task rows have a PDF/session but no item-level provenance.
    # Absence of item rows is not proof that the document was never printed.
    if conn.execute('SELECT 1 FROM print_task WHERE session_id=ANY(%s) LIMIT 1', (sessions,)).fetchone():
        raise HTTPException(409, '关联课堂已有旧版打印历史，无法排除资料引用；不能原地校正')
    # Personal files contain only a snapshot hash, not an inspectable question
    # list. Any file in a current/former associated classroom is conservatively
    # protected. Never infer absence of a historical reference from its name.
    if conn.execute('SELECT 1 FROM print_file WHERE session_id=ANY(%s) LIMIT 1', (sessions,)).fetchone():
        raise HTTPException(409, '关联课堂已有个人PDF历史，无法排除引用；不能原地校正')
    # Recursive JSON paths cover older/newer snapshot shapes; content keys are
    # also question identities. Unknown snapshots in associated classes block.
    job = conn.execute('''SELECT 1 FROM print_job j WHERE
      COALESCE(j.snapshot->'content','{}'::jsonb) ?| %s
      OR EXISTS(SELECT 1 FROM jsonb_path_query(j.snapshot,'$.**.question_id') p(value)
                WHERE p.value #>> '{}' = ANY(%s))
      OR EXISTS(SELECT 1 FROM jsonb_path_query(j.snapshot,'$.**.document_id') p(value)
                WHERE p.value #>> '{}' = %s)
      OR (j.session_id=ANY(%s) AND (jsonb_typeof(j.snapshot->'content') IS DISTINCT FROM 'object'
           OR jsonb_typeof(j.snapshot->'documents') IS DISTINCT FROM 'array')) LIMIT 1''',
      ([str(i) for i in ids], [str(i) for i in ids], str(did), sessions)).fetchone()
    if job: raise HTTPException(409, '资料已有打印快照或关联任务来源无法排除，不能原地校正')


def _checked_files(value, roots, *, parse=True):
    d = value['document']; paths = [(d['original_path'], str(d['original_sha256']).strip(), d['original_bytes'], False)]
    paths.extend((a['asset_path'], str(a['asset_sha256']).strip(), a['asset_bytes'], True) for a in value['assets'])
    from src.pdf_runtime import limits
    if any(type(size) is not int or size <= 0 for _, _, size, _ in paths) or sum(row[2] for row in paths) > limits().output_bytes:
        raise ContentError('源文件与裁片总量超出校正处理预算')
    for path, sha, size, single in paths:
        if not path or not any(Path(path).resolve().is_relative_to(Path(r).resolve()) for r in roots):
            raise ContentError('资料路径不在允许范围；未校正')
        if not re.fullmatch('[0-9a-f]{64}', sha) or not size or size <= 0:
            raise ContentError('源文件或裁片完整性登记缺失；未校正')
        if parse:
            verified_pdf(path, sha, size, single=single)
        else:
            # The bounded worker already parsed these exact bytes. Under the
            # SQL publication lock only bounded byte identity is rechecked.
            p = Path(path)
            if not p.is_file() or p.stat().st_size != size:
                raise ContentError('源文件或旧裁片在校正期间改变')
            digest = hashlib.sha256()
            with p.open('rb') as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b''): digest.update(block)
            if digest.hexdigest() != sha: raise ContentError('源文件或旧裁片在校正期间改变')


def _crop(value, qid):
    return [[int(c['seq']), int(c['page_idx']), float(c['y_start']), float(c['y_end'])]
            for c in value['crops'] if c['question_id'] == qid]


def _extract(value):
    from src.pdf_runtime import run, ensure_output_space, limits
    ensure_output_space(REPAIR_ROOT)
    REPAIR_ROOT.mkdir(mode=0o750, parents=True, exist_ok=True)
    if REPAIR_ROOT.is_symlink(): raise ContentError('校正输出目录不合法')
    attempt = REPAIR_ROOT / uuid.uuid4().hex
    attempt.mkdir(mode=0o750)
    result = run('extract', {'source': value['document']['original_path'], 'output': str(attempt), 'source_type': 'PDF'})['result']
    fresh = result.get('questions')
    if result.get('error') or not isinstance(fresh, list) or len(fresh) != len(value['questions']) or not 0 < len(fresh) <= limits().questions:
        raise HTTPException(409, '新旧题目数量不同或提取未完整成功，不能安全校正；未删除或追加题目')
    old = sorted(value['questions'], key=lambda q: (_crop(value, q['id'])[0][1], _crop(value, q['id'])[0][2], q['id']))
    indexes = []; changes = []; prepared = []
    for question in old:
        _, pi, y0, y1 = _crop(value, question['id'])[0]
        hits = []
        for index, item in enumerate(fresh):
            anchor = item.get('source_anchor') or {}
            bbox = anchor.get('bbox')
            if (type(anchor.get('page_idx')) is not int or not isinstance(bbox, list) or len(bbox) != 4
                    or any(type(v) not in (int, float) or not math.isfinite(v) for v in bbox)
                    or not bbox[0] < bbox[2] or not bbox[1] < bbox[3]
                    or anchor.get('label') != item.get('original_no')):
                raise HTTPException(409, '提取结果缺少真实题号字形锚点，未按位置猜测题号')
            if anchor['page_idx'] == pi and y0 <= bbox[1] < y1: hits.append(index)
        if len(hits) != 1: raise HTTPException(409, '旧题区域无法唯一对应原PDF题号，未按位置重新编号')
        index = hits[0]; item = fresh[index]; anchor = item['source_anchor']; indexes.append(index)
        label = re.fullmatch(r'([1-9][0-9]*)[.．]?', anchor['label'].strip())
        occurrence = item.get('occurrence')
        if not label or type(occurrence) is not int or occurrence <= 0:
            raise HTTPException(409, '新题号字符或出现次数不受支持，未校正')
        expected_qid = 'Q-PDF-'+str(value['document']['original_sha256']).strip()[:8]+'-p'+str(anchor['page_idx'])+'-'+label[1]
        if occurrence > 1: expected_qid += '-r'+str(occurrence)
        if item.get('qid') != expected_qid or item.get('question_no') != int(label[1]) or item.get('validation_version') != 1:
            raise HTTPException(409, '新题号、稳定源身份或完整性版本不一致，未校正')
        crop = item.get('crop'); meta = item.get('crop_metadata') or {}
        if (not isinstance(crop, list) or len(crop) != 3 or type(crop[0]) is not int
                or any(type(v) not in (int, float) or not math.isfinite(v) for v in crop[1:])
                or crop[0] != anchor['page_idx'] or not crop[1] <= anchor['bbox'][1] < crop[2]
                or meta.get('cross_page') is not False or meta.get('extra_pages') != []
                or item.get('source_type') != 'PDF'
                or Path(item.get('source_pdf', '')).resolve() != Path(value['document']['original_path']).resolve()):
            raise HTTPException(409, '新裁切与真实原件锚点不一致或跨页，未校正')
        path = Path(item.get('asset_pdf', ''))
        if path.is_symlink() or not path.resolve().is_relative_to(attempt.resolve()):
            raise ContentError('新裁片未写入独立受控目录')
        verified_pdf(str(path), item.get('asset_sha256'), item.get('asset_bytes'), single=True)
        changes.append({'question_id': question['id'], 'qid': question['qid'],
                        'before': {'original_no': question['original_no'], 'question_no': question['question_no'], 'crop': _crop(value, question['id'])},
                        'after': {'original_no': item['original_no'], 'question_no': item['question_no'], 'crop': [[0, *crop]]},
                        'source_anchor': anchor})
        prepared.append((question, item))
    if indexes != list(range(len(fresh))):
        raise HTTPException(409, '新旧题目不是同序一一对应，不能安全校正')
    # Verify the NEW source/crop byte correspondence using the bounded integrity
    # worker. This is proof before publishing pending content, not an approval.
    from src.db.review import integrity_matches
    rows = [{'question_id': q['id'], 'qid': q['qid'], 'original_no': item['original_no'],
             'source_sha256': str(value['document']['original_sha256']).strip(), 'crop': [[0, *item['crop']]],
             'assets': [[1, item['asset_pdf'], item['asset_sha256'], item['asset_bytes'], {
                 'validation_version': item['validation_version'], 'anomaly_codes': item['anomaly_codes'], 'crop_metadata': item['crop_metadata']}]]}
            for q, item in prepared]
    checks = run('review', {'source': value['document']['original_path'], 'source_sha256': str(value['document']['original_sha256']).strip(), 'questions': rows})['results']
    if (len(checks) != len(rows) or any(check.get('question_id') != row['question_id'] or not integrity_matches(row, check)
                                      for row, check in zip(rows, checks))):
        raise HTTPException(409, '新裁片未通过完整同源验证；未改变原题或放宽审核')
    return prepared, changes, checks


def _prepared_files(prepared):
    """Bounded bytes only under publication lock; never parse a PDF here."""
    from src.pdf_runtime import limits
    if REPAIR_ROOT.is_symlink(): raise ContentError('校正输出目录已变化，未登记新裁片')
    if sum(item['asset_bytes'] for _, item in prepared) > limits().output_bytes:
        raise ContentError('新裁片总量超出校正预算，未登记')
    for _, item in prepared:
        path = Path(item['asset_pdf'])
        if (path.is_symlink() or not path.is_file()
                or not path.resolve().is_relative_to(REPAIR_ROOT.resolve())
                or path.stat().st_size != item['asset_bytes']):
            raise ContentError('新裁片路径或长度在校正期间改变，未登记')
        digest = hashlib.sha256()
        with path.open('rb') as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b''): digest.update(block)
        if digest.hexdigest() != item['asset_sha256']:
            raise ContentError('新裁片SHA在校正期间改变，未登记；独立校正文件保留供核查')


def proposal(conn, document_id, *, teacher, roots):
    _authorized(conn, teacher, document_id)
    before = _snapshot(conn, document_id); token = _document_token(before)
    result = {'document_id': document_id, 'document_token': token, 'can_repair': False, 'reason': None, 'changes': []}
    try:
        _pending(before); _unused(conn, before); _checked_files(before, roots)
        conn.commit()
        _, changes, _ = _extract(before)
        _authorized(conn, teacher, document_id)
        if _hash(_snapshot(conn, document_id)) != _hash(before): raise HTTPException(409, '核查期间内容已变化，请刷新再核对')
        _unused(conn, before)
        result.update(can_repair=True, changes=changes)
    except HTTPException as error:
        if error.status_code != 409: raise
        result['reason'] = error.detail
    except ContentError:
        result['reason'] = '源文件或裁片未通过完整性检查，不能校正；请先核查原件'
    finally:
        conn.rollback()
    return result


def _previous_receipt(conn, value, teacher, token):
    rows = conn.execute('''SELECT question_id,evidence FROM question_review_event WHERE source='teacher'
      AND outcome='pending' AND rule_version=%s AND actor_teacher_id=%s
      AND evidence->>'requested_document_token'=%s AND evidence->>'document_id'=%s ORDER BY id''',
      (REPAIR_RULE, teacher, token, str(value['document']['id']))).fetchall()
    if not rows: return None
    evidence = rows[-1][1]; repair_id = evidence.get('repair_id'); receipt = evidence.get('receipt')
    batch = [(qid, row) for qid, row in rows if row.get('repair_id') == repair_id]
    ids = {q['id'] for q in value['questions']}
    if (not isinstance(receipt, dict) or len(batch) != len(ids) or {qid for qid, _ in batch} != ids
            or evidence.get('after_document_token') != _document_token(value)
            or any(row.get('receipt') != receipt or row.get('after_document_token') != _document_token(value) for _, row in batch)):
        raise HTTPException(409, '原校正回执与当前内容不一致，未重复执行；请刷新')
    return receipt


def repair(conn, document_id, *, teacher, document_token, roots):
    requested_token = document_token
    if not isinstance(requested_token, str) or not re.fullmatch('[0-9a-f]{64}', requested_token):
        raise HTTPException(422, '当前资料内容标识无效')
    try:
        _authorized(conn, teacher, document_id)
        before = _snapshot(conn, document_id)
        _checked_files(before, roots)
        if requested_token != _document_token(before):
            old = _previous_receipt(conn, before, teacher, requested_token)
            if old: conn.commit(); return old
            raise HTTPException(409, '资料内容已变化，未使用旧确认校正；请刷新')
        _pending(before); _unused(conn, before)
        conn.commit()
        prepared, changes, checks = _extract(before)
        lock_lesson(conn, before['document']['lesson_id'])
        _authorized(conn, teacher, document_id)
        conn.execute('SELECT id FROM source_document WHERE id=%s FOR UPDATE', (document_id,)).fetchone()
        conn.execute('SELECT id FROM question WHERE source_document_id=%s ORDER BY id FOR UPDATE', (document_id,)).fetchall()
        current = _snapshot(conn, document_id)
        if _hash(current) != _hash(before):
            old = _previous_receipt(conn, current, teacher, requested_token)
            if old: conn.commit(); return old
            raise HTTPException(409, '校正期间内容或审核状态已变化，未覆盖；请刷新')
        _pending(current); _unused(conn, current); _checked_files(current, roots, parse=False)
        _prepared_files(prepared)
        repair_id = str(uuid.uuid4())
        for old, item in prepared:
            qid = old['id']
            conn.execute('''UPDATE question SET original_no=%s,question_no=%s,page_idx=%s,occurrence=%s,
              content_height_pt=%s,template_height_pt=%s,review_status='pending',reviewed_at=NULL,reviewed_by=NULL,
              review_note='',is_anomaly=%s,updated_at=now() WHERE id=%s''',
              (item['original_no'], item['question_no'], item['crop'][0], item['occurrence'], item['content_height_pt'], item['template_height'], bool(item['is_anomaly']), qid))
            conn.execute('UPDATE crop_region SET page_idx=%s,y_start=%s,y_end=%s,updated_at=now() WHERE question_id=%s AND seq=0', (*item['crop'], qid))
            info = {'validation_version': item['validation_version'], 'anomaly_codes': item['anomaly_codes'],
                    'crop_metadata': item['crop_metadata'], 'source_anchor': item['source_anchor'],
                    'extraction_repair': {'repair_id': repair_id, 'requested_document_token': requested_token}}
            conn.execute('''UPDATE question_asset SET asset_path=%s,asset_sha256=%s,asset_bytes=%s,
              render_info=%s::jsonb,updated_at=now() WHERE question_id=%s AND version=1''',
              (item['asset_pdf'], item['asset_sha256'], item['asset_bytes'], json.dumps(info), qid))
        after = _snapshot(conn, document_id); after_token = _document_token(after)
        receipt = {'document_id': document_id, 'request_token': requested_token, 'document_token': after_token,
                   'repair_id': repair_id, 'updated_question_ids': [q['id'] for q, _ in prepared],
                   'review_status': 'pending', 'requires_recheck': True, 'changed': True,
                   'message': '已依据原PDF校正题号与标题边界；仍待重新检测和人工审核，未自动通过'}
        for old, item in prepared:
            qid = old['id']
            evidence = {'document_id': document_id, 'source_sha256': str(before['document']['original_sha256']).strip(),
                        'requested_document_token': requested_token, 'after_document_token': after_token,
                        'repair_id': repair_id, 'reason': REASON, 'receipt': receipt,
                        'before': {'question': old, 'crop': [c for c in before['crops'] if c['question_id'] == qid],
                                   'assets': [a for a in before['assets'] if a['question_id'] == qid]},
                        'after': {'question': next(q for q in after['questions'] if q['id'] == qid),
                                  'crop': [c for c in after['crops'] if c['question_id'] == qid],
                                  'assets': [a for a in after['assets'] if a['question_id'] == qid]},
                        'source_anchor': item['source_anchor'], 'integrity_evidence': next(c['integrity_evidence'] for c in checks if c['question_id'] == qid)}
            conn.execute('''INSERT INTO question_review_event(question_id,content_token,rule_version,source,outcome,actor_teacher_id,evidence)
              VALUES(%s,%s,%s,'teacher','pending',%s,%s::jsonb)''', (qid, after_token, REPAIR_RULE, teacher, json.dumps(evidence, default=str)))
        conn.execute('''UPDATE classroom_session SET status='grading',updated_at=now() WHERE status='completed'
          AND id IN (SELECT session_id FROM effective_session_document WHERE document_id=%s)''', (document_id,))
        conn.commit()
        return receipt
    except BaseException:
        conn.rollback()
        raise
