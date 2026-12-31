-- When a person or Yuki made the schedule. Its run is told this beside the planned time, so that "in an
-- hour" in the request is read from the day it was said. Schedules made before this have none.
ALTER TABLE schedules ADD COLUMN created INTEGER;
