-- Reader 135. Every place a file of command credentials has been in. After an upgrade or a moved model file the
-- earlier one stays where it was, so a forget is complete only when each place holds nothing of the person's.
-- A path below the deployment starts at the data directory; any other is absolute.
CREATE TABLE command_secret_places(path TEXT PRIMARY KEY);
