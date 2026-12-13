"""Restricted retirement of one reviewed, never-claimed synthetic v2 job.

This is an operator function, not a teacher cancellation API. It uses the
existing resolved/closed_without_reprint terminal meaning and needs no schema
or Agent change. No file, legacy queue, answer or snapshot is written here.
"""
import hashlib
import json
import re
import uuid

from fastapi import HTTPException

SOURCE = 'synthetic_maintenance'
KIND = 'release_synthetic_smoke'
SCOPE_KEYS = {'kind', 'record_sha256', 'tag', 'job_id', 'queue_id',
              'owner_teacher_id', 'session_id', 'campus_id', 'request_key',
              'request_hash', 'pdf_sha256', 'pdf_bytes', 'pages', 'snapshot_sha256'}
ROW_FIELDS = ('job_id', 'queue_id', 'owner_teacher_id', 'session_id', 'campus_id',
              'request_key', 'request_hash', 'pdf_sha256', 'pdf_bytes', 'pages',
              'snapshot_sha256')


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                    separators=(',', ':')).encode()).hexdigest()


def normalize_scope(value):
    """A single explicit scope, with external provenance AND database identity."""
    if not isinstance(value, dict) or set(value) != SCOPE_KEYS or value['kind'] != KIND:
        raise HTTPException(422, '需要单个合成任务的完整受控核对范围')
    out = dict(value)
    for name in ('job_id', 'queue_id', 'request_key'):
        try:
            out[name] = str(uuid.UUID(value[name]))
        except (ValueError, TypeError, AttributeError):
            raise HTTPException(422, '任务、队列或请求身份格式无效') from None
    for name in ('owner_teacher_id', 'session_id', 'campus_id', 'pdf_bytes', 'pages'):
        if type(value[name]) is not int or not 0 < value[name] <= 9223372036854775807:
            raise HTTPException(422, '合成任务核对元数据无效')
    for name in ('record_sha256', 'request_hash', 'pdf_sha256', 'snapshot_sha256'):
        if not isinstance(value[name], str) or not re.fullmatch('[0-9a-f]{64}', value[name]):
            raise HTTPException(422, '合成来源或文件校验身份无效')
    if not isinstance(value['tag'], str) or not re.fullmatch('[A-Za-z0-9][A-Za-z0-9_.:-]{2,127}', value['tag']):
        raise HTTPException(422, '合成来源记录标识无效')
    return out


def _read(conn, job_id, queue_id, *, lock=False):
    try:
        job_id, queue_id = str(uuid.UUID(str(job_id))), str(uuid.UUID(str(queue_id)))
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(422, '任务或队列身份格式无效') from None
    row = conn.execute('''SELECT to_jsonb(j),c.queue_id::text FROM print_job j
        JOIN campus c ON c.id=j.campus_id WHERE j.id=%s AND c.queue_id=%s'''
        + (' FOR UPDATE OF j' if lock else ''), (job_id, queue_id)).fetchone()
    if not row:
        raise HTTPException(404, '指定任务与队列不匹配，未处理任何任务')
    data, queue = row
    # Preserve a stable pre/post checkpoint while including every immutable or
    # execution-related column. Only the three documented write fields differ.
    original = {key: val for key, val in data.items()
                if key not in ('state', 'resolution', 'updated_at')}
    checkpoint = digest({'job': original, 'queue_id': queue})
    event_count = conn.execute('SELECT count(*) FROM print_job_event WHERE job_id=%s',
                               (job_id,)).fetchone()[0]
    return data, queue, checkpoint, event_count


def inspect(conn, job_id, queue_id):
    """Only bounded metadata is returned; no path, pupil or answer contents."""
    row, queue, checkpoint, events = _read(conn, job_id, queue_id)
    return {'job_id': row['id'], 'protocol_version': row['protocol_version'],
            'campus_id': row['campus_id'], 'queue_id': queue,
            'owner_teacher_id': row['owner_teacher_id'], 'session_id': row['session_id'],
            'request_key': row['request_key'], 'request_hash': row['request_hash'],
            'state': row['state'], 'pdf_sha256': row['pdf_sha256'],
            'pdf_bytes': row['pdf_bytes'], 'pages': row['pages'],
            'snapshot_sha256': digest(row['snapshot']), 'fingerprint': checkpoint,
            'agent_id': row['agent_id'], 'execution_key': row['execution_key'],
            'has_execution': row['execution'] is not None, 'event_count': events,
            'resolution': row['resolution']}


def verify_scope(scope, current):
    scope = normalize_scope(scope)
    if current['protocol_version'] != 2 or any(scope[key] != current[key] for key in ROW_FIELDS):
        raise HTTPException(409, '合成来源核对与当前任务身份不一致，未终止任务')
    return scope


def require_admin(conn, actor_id):
    if type(actor_id) is not int or actor_id <= 0 or not conn.execute(
            'SELECT 1 FROM teacher WHERE id=%s AND active AND is_admin FOR SHARE',
            (actor_id,)).fetchone():
        raise HTTPException(403, '仅当前有效管理员可执行合成任务维护')


def retire(conn, scope, expected_fingerprint, actor_id, reason):
    """Serialize with claim: campus row -> job row, never queued after this.

    The existing event table requires a real Agent; inventing one would erase
    the never-claimed fact. The original job's resolution is the durable audit.
    """
    scope = normalize_scope(scope)
    if not isinstance(expected_fingerprint, str) or not re.fullmatch('[0-9a-f]{64}', expected_fingerprint):
        raise HTTPException(422, '需要已复核的原任务指纹')
    if not isinstance(reason, str) or not 3 <= len(reason.strip()) <= 512:
        raise HTTPException(422, '需要有界的明确终止原因')
    reason = reason.strip()
    try:
        campus = conn.execute('SELECT id FROM campus WHERE id=%s AND queue_id=%s FOR NO KEY UPDATE',
                              (scope['campus_id'], scope['queue_id'])).fetchone()
        if not campus:
            raise HTTPException(409, '校区队列身份已变化，未处理任务')
        row, _, checkpoint, events = _read(conn, scope['job_id'], scope['queue_id'], lock=True)
        require_admin(conn, actor_id)
        current = inspect(conn, scope['job_id'], scope['queue_id'])
        verify_scope(scope, current)
        if checkpoint != expected_fingerprint:
            raise HTTPException(409, '原任务登记已变化，未终止；请重新核对')
        if (row['agent_id'] is not None or row['execution_key'] is not None
                or row['execution'] is not None or events):
            raise HTTPException(409, '存在领取或执行证据，保留现场，未自动处理')
        audit = {'source': SOURCE, 'conclusion': 'closed_without_reprint',
                 'previous_state': 'queued', 'admin_teacher_id': actor_id,
                 'reason': reason, 'approved_scope_digest': digest(scope),
                 'observed_fingerprint': checkpoint,
                 'provenance': {key: scope[key] for key in ('kind', 'record_sha256', 'tag')},
                 'approved_scope': scope}
        if row['state'] == 'resolved':
            old = row['resolution']
            if not isinstance(old, dict) or {key: val for key, val in old.items() if key != 'at'} != audit:
                raise HTTPException(409, '已有不同收尾结论，未覆盖原记录')
            conn.commit()
            return {'job_id': scope['job_id'], 'state': 'resolved',
                    'transition_applied': False, 'resolution': old}
        if row['state'] != 'queued' or row['resolution'] is not None:
            raise HTTPException(409, '仅允许从未领取或执行的queued合成任务维护收尾')
        audit['at'] = conn.execute('SELECT now()').fetchone()[0].isoformat()
        conn.execute("UPDATE print_job SET state='resolved',resolution=%s::jsonb,updated_at=now() WHERE id=%s",
                     (json.dumps(audit, ensure_ascii=False), scope['job_id']))
        conn.commit()
        return {'job_id': scope['job_id'], 'state': 'resolved',
                'transition_applied': True, 'resolution': audit}
    except BaseException:
        conn.rollback()
        raise
