-- The model request that first carried a message, so that a request its provider certainly refused is asked once
-- more for the words that rode on it.
ALTER TABLE main_inputs ADD COLUMN asked TEXT;
