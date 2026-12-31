-- Reader 140. A QQ account number has one spelling: its digits without leading zeros. An operator could write
-- '0200' for the account the gateway knows as '200', and the two then were two accounts, of two people.
CREATE TABLE qq_account_places(account TEXT PRIMARY KEY,namespace TEXT NOT NULL,number TEXT NOT NULL,
 person TEXT,admin INTEGER NOT NULL,closed INTEGER NOT NULL,place INTEGER NOT NULL);
-- The account that answers for a number is one an operator closed or whose person was forgotten, so that no other
-- spelling opens it again; else the one in use, else the one with messages, else the oldest.
INSERT INTO qq_account_places
WITH spelled AS(
 SELECT id AS account,namespace,native,coalesce(nullif(ltrim(native,'0'),''),'0') AS number FROM accounts
 WHERE platform='qq' AND native NOT GLOB '*[^0-9]*'),
state AS(
 SELECT s.account,s.namespace,s.number,r.id AS person,coalesce(r.admin,0) AS admin,
  a.id IS NOT NULL AS used,a.first_observed AS observed,
  EXISTS(SELECT 1 FROM assignments past WHERE past.account_id=s.account) AS known,
  EXISTS(SELECT 1 FROM events e WHERE e.account_id=s.account) AS spoke,
  coalesce(a.status='disabled' OR p.enabled=0 OR r.enabled=0,0)
   OR (a.id IS NULL AND EXISTS(SELECT 1 FROM assignments past JOIN forgotten_people f ON f.person=past.original_person
    WHERE past.account_id=s.account)) AS closed
 FROM spelled s LEFT JOIN assignments a ON a.account_id=s.account AND a.status!='ended'
 LEFT JOIN persons p ON p.id=a.original_person LEFT JOIN persons r ON r.id=coalesce(p.current_root,p.id)
 WHERE (s.namespace,s.number) IN(SELECT namespace,number FROM spelled WHERE native!=number))
SELECT account,namespace,number,person,admin,closed,row_number() OVER(PARTITION BY namespace,number
  ORDER BY closed DESC,used DESC,spoke DESC,known DESC,observed,account) FROM state;
-- Each steps aside first: one row holds a number at a time. The others keep their history under the number and
-- their own ID, which no gateway sends.
UPDATE accounts SET native=(SELECT p.number||'#'||p.account FROM qq_account_places p WHERE p.account=accounts.id)
 WHERE id IN(SELECT account FROM qq_account_places);
UPDATE accounts SET native=(SELECT p.number FROM qq_account_places p WHERE p.account=accounts.id)
 WHERE id IN(SELECT account FROM qq_account_places WHERE place=1);

-- A closed number is closed under every spelling.
CREATE TABLE qq_account_closures(stage TEXT PRIMARY KEY,at INTEGER NOT NULL);
INSERT INTO qq_account_closures
 SELECT a.id,max(CAST(unixepoch('subsec')*1000 AS INTEGER),(SELECT max(at) FROM assignment_states WHERE stage=a.id)+1)
 FROM qq_account_places p JOIN assignments a ON a.account_id=p.account AND a.status='active'
 WHERE p.place>1 AND EXISTS(SELECT 1 FROM qq_account_places o
  WHERE o.namespace=p.namespace AND o.number=p.number AND o.place=1 AND o.closed);
UPDATE assignments SET status='disabled' WHERE id IN(SELECT stage FROM qq_account_closures);
INSERT INTO assignment_states(stage,at,status) SELECT stage,at,'disabled' FROM qq_account_closures;

-- The people of an open number are one person, as `person merge` makes them. An administrator stays the root.
CREATE TABLE qq_person_joins(person TEXT PRIMARY KEY,root TEXT NOT NULL);
INSERT OR IGNORE INTO qq_person_joins
 SELECT person,root FROM(SELECT p.person,(SELECT o.person FROM qq_account_places o
   WHERE o.namespace=p.namespace AND o.number=p.number AND o.person IS NOT NULL
   ORDER BY o.admin DESC,o.person LIMIT 1) AS root
  FROM qq_account_places p WHERE p.person IS NOT NULL AND NOT EXISTS(SELECT 1 FROM qq_account_places o
   WHERE o.namespace=p.namespace AND o.number=p.number AND o.closed)) WHERE root!=person;
UPDATE persons SET name=coalesce((SELECT p.name FROM qq_person_joins j JOIN persons p ON p.id=j.person
 WHERE j.root=persons.id AND p.name!='' ORDER BY p.id LIMIT 1),''),revision=revision+1
 WHERE id IN(SELECT root FROM qq_person_joins) AND name='';
UPDATE persons SET current_root=(SELECT root FROM qq_person_joins WHERE person=coalesce(persons.current_root,persons.id)),
 admin=0,revision=revision+1 WHERE coalesce(current_root,id) IN(SELECT person FROM qq_person_joins);
UPDATE persons SET current_root=(SELECT r.current_root FROM persons r WHERE r.id=persons.current_root)
 WHERE EXISTS(SELECT 1 FROM persons r WHERE r.id=persons.current_root AND r.current_root IS NOT NULL);

DROP TABLE qq_person_joins;
DROP TABLE qq_account_closures;
DROP TABLE qq_account_places;
