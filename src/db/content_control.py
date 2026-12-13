"""Existing-model content publication lock/order. Never render under this lock."""


def lock_lesson(conn,lesson_id):
    # Same order for publication and grading: lesson advisory -> session -> rows.
    # Transaction-scoped, no persistent schema, lease or new database object.
    with conn.cursor() as cur:
        # Shared canonical assets can occur in different courses. One short SQL
        # publication/grading lock makes every mutation use the same order.
        cur.execute("SELECT pg_advisory_xact_lock(1397312838,9)")
        cur.execute("SELECT pg_advisory_xact_lock(hashtextextended('siyue:content:' || %s::text,0))",(lesson_id,))


def invalidate_completed(conn,lesson_id):
    with conn.cursor() as cur:
        cur.execute("UPDATE classroom_session SET status='grading',updated_at=now() WHERE status='completed' AND (lesson_id=%s OR id IN (SELECT e.session_id FROM effective_session_document e JOIN source_document d ON d.id=e.document_id WHERE d.lesson_id=%s))",(lesson_id,lesson_id))
