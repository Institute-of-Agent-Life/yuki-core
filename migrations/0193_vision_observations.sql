-- What a vision model saw for a plugin, kept by the pictures' content, the question, the model and the task's wording
-- (upstream media_analyses). `execution` is the purchase; it depends on the messages the look was bought for, and what
-- was seen goes with them.
CREATE TABLE vision_observations(
 content TEXT NOT NULL,question TEXT NOT NULL,model TEXT NOT NULL,prompt TEXT NOT NULL,
 execution TEXT NOT NULL REFERENCES executions(id),result TEXT NOT NULL,expires INTEGER NOT NULL,
 PRIMARY KEY(content,question,model,prompt)
);
CREATE INDEX vision_observations_execution ON vision_observations(execution);
CREATE TRIGGER forget_vision_observation AFTER INSERT ON invalidated_sources BEGIN
 DELETE FROM vision_observations WHERE execution IN(SELECT execution FROM main_dependencies WHERE event=NEW.source);
END;
