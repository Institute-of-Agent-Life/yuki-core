-- Upstream ended an account's time with somebody without writing down when: `ended_at` is then only the
-- last sight of them, and nothing said after its start is proven to be theirs.
ALTER TABLE assignments ADD COLUMN end_unproven INTEGER NOT NULL DEFAULT 0 CHECK(end_unproven IN(0,1));
