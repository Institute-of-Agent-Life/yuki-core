-- Reader 270. A private summary goes with the turn it was made of whichever way that turn was cleaned. Turns cleaned before
-- kept theirs, and a later run of the Work could begin from it.
UPDATE exec_compacts SET base=NULL,selected=NULL,retained=NULL,summary=NULL,state='invalid',diagnostic='source_erased'
 WHERE execution IN(SELECT execution FROM memory_read_redactions UNION SELECT execution FROM participation_mention_redactions);
