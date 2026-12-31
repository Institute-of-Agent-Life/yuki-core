-- Reader 185. Every place the settings name is listed at a start, also one that holds nothing yet. Only a place that
-- was used keeps a forget or a deletion open while it cannot be read. The places listed before this were all used.
ALTER TABLE command_secret_places ADD COLUMN used INTEGER NOT NULL DEFAULT 1 CHECK(used IN(0,1));
-- A name its owner deleted while this used place could not be read, so that the saves there have no known id.
-- A save in the place settles its rows first: what is under a name here was saved before the delete.
CREATE TABLE pending_secret_deletes(
 place TEXT NOT NULL,
 person TEXT NOT NULL,
 name TEXT NOT NULL,
 PRIMARY KEY(place,person,name)
);
