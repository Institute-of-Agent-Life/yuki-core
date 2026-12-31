-- Reader 141. What PER_USER_REQUESTS_PER_MINUTE and PER_GROUP_REQUESTS_PER_MINUTE let through in the last minute.
-- A deployment without them keeps no row; an older row leaves with the next request.
CREATE TABLE admitted_requests(
 event INTEGER PRIMARY KEY REFERENCES events(id),
 person TEXT NOT NULL,
 space TEXT,
 category TEXT NOT NULL CHECK(category IN('command','chat')),
 at INTEGER NOT NULL
);
CREATE INDEX admitted_by_person ON admitted_requests(person,category,at);
CREATE INDEX admitted_in_space ON admitted_requests(space,category,at) WHERE space IS NOT NULL;
CREATE INDEX admitted_at ON admitted_requests(at);
