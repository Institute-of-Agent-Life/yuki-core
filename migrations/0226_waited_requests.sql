-- What a refusal asked its caller to wait, in seconds, and what an attempt set aside of its root's units.
ALTER TABLE model_attempts ADD COLUMN retry_after REAL;
ALTER TABLE model_attempts ADD COLUMN reserved_units INTEGER;
-- The refused request this one asks again: a Work waits out an outage its provider took nothing from.
ALTER TABLE model_requests ADD COLUMN retry_of TEXT REFERENCES model_requests(id);
CREATE INDEX model_retries ON model_requests(retry_of) WHERE retry_of IS NOT NULL;
