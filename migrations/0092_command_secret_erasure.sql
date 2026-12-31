-- Reader 92. A person's command credentials lie in a file beside the model profiles, outside this database's
-- transactions. A row stays from the moment the person is forgotten until that file holds nothing of theirs.
CREATE TABLE pending_secret_erasures(person TEXT PRIMARY KEY REFERENCES persons(id));
CREATE TRIGGER erase_command_secrets AFTER INSERT ON forgotten_people BEGIN
 INSERT OR IGNORE INTO pending_secret_erasures VALUES(NEW.person);
END;
-- Nothing removed the credentials of the people forgotten so far.
INSERT INTO pending_secret_erasures SELECT person FROM forgotten_people;
