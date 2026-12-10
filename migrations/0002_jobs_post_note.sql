-- Optional runner-supplied note appended to the done reply (for example
-- destinations skipped by preflight). Null for ordinary completions.
ALTER TABLE jobs ADD COLUMN post_note TEXT;
