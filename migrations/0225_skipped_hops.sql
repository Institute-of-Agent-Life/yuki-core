-- The hops a request passed over unsent and why, as JSON; the sent ones are its attempts.
ALTER TABLE model_requests ADD COLUMN skipped_hops TEXT;
