-- Reader 68. One logical request may be sent along its route's frozen fallback chain.
-- Each physical attempt records the hop and profile it was sent with and, when refused,
-- its refusal class and whether that refusal proves the provider never accepted it.
-- Main-chain requests record their kind and chain (oracle 0161). Rows written before this
-- reader stay NULL: their profile, kind and chain are unknown, not zero.
ALTER TABLE model_requests ADD COLUMN request_kind TEXT
    CHECK (request_kind IN ('main','execution_compact','public_compact'));
ALTER TABLE model_requests ADD COLUMN request_chain TEXT;
-- The purpose a request serves, so each purpose's fallback fact reads its own answers.
ALTER TABLE model_requests ADD COLUMN route_task TEXT;
-- The hop whose provider state the request carries; NULL walks the chain from its head.
ALTER TABLE model_requests ADD COLUMN continuation INTEGER CHECK (continuation >= 0);
-- The logical request each fallback hop builds its own body from; NULL when the request may
-- not walk its chain. It is the request's content, erased with request_json.
ALTER TABLE model_requests ADD COLUMN ask_json TEXT;
-- Why an auxiliary call's walk stopped between its hops: one stopped for the foreground resumes
-- when called again; one ended by budget, or stopped for no recorded reason, answers with its
-- receipt and is never sent again.
ALTER TABLE host_aux_requests ADD COLUMN stopped TEXT CHECK (stopped IN ('deferred','budget'));
ALTER TABLE model_attempts ADD COLUMN hop INTEGER NOT NULL DEFAULT 0 CHECK (hop >= 0);
ALTER TABLE model_attempts ADD COLUMN profile_id TEXT;
ALTER TABLE model_attempts ADD COLUMN provider TEXT;
ALTER TABLE model_attempts ADD COLUMN model TEXT;
ALTER TABLE model_attempts ADD COLUMN revision TEXT;
ALTER TABLE model_attempts ADD COLUMN refusal TEXT;
ALTER TABLE model_attempts ADD COLUMN not_accepted INTEGER NOT NULL DEFAULT 0 CHECK (not_accepted IN (0,1));
-- A fallback's own paid bytes; NULL when the attempt sent the logical request's. Named apart
-- from model_requests.request_json, which existing joins of the two tables read unqualified.
ALTER TABLE model_attempts ADD COLUMN hop_request TEXT;
