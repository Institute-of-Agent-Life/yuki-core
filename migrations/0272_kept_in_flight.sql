-- Reader 272. A message on its way when a person is forgotten is kept once the platform confirms it, when what asked for it,
-- whom it goes to and what it answers all remain (upstream social/confirmed_content.py `content_sources_retained`).
CREATE TABLE kept_in_flight(namespace TEXT NOT NULL,child TEXT NOT NULL,PRIMARY KEY(namespace,child),
 FOREIGN KEY(namespace,child) REFERENCES operations(namespace,operation_id)) WITHOUT ROWID;
