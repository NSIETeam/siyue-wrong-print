-- No seeded users, passwords, campus ownership or device credentials.
BEGIN;
ALTER TABLE teacher ADD COLUMN is_admin BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE teacher ADD CONSTRAINT teacher_admin_must_be_active CHECK (NOT is_admin OR active);
-- Initial provisioning is restricted to a local operator. HTTP can never promote.
CREATE UNIQUE INDEX uq_single_administrator ON teacher(is_admin) WHERE is_admin;
COMMIT;
