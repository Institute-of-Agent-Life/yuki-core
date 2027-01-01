-- Reader 200. What a message asks for is read once, in the transaction that first accepts it. The limits, a Work
-- that waits, Main and the workers of commands go by this row. `start` is where its own words begin, in characters,
-- after the mentions of the Bot in front of a command: the words themselves are kept nowhere else.
CREATE TABLE message_readings(
 event INTEGER PRIMARY KEY REFERENCES events(id),
 ask TEXT NOT NULL CHECK(ask IN('chat','session','command','plugin','forget','confirm','other')),
 start INTEGER NOT NULL CHECK(start>=0)
);
