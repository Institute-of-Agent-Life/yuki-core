-- Reader 140. A QQ account number has one spelling: its digits without leading zeros. An operator could write
-- '0200' for the account the gateway knows as '200', and the two then were two accounts.

-- Who a person is now is one step away, whatever chain of merges led there. A forgotten person stays as they are.
CREATE TABLE qq_person_roots(person TEXT PRIMARY KEY,root TEXT NOT NULL);
INSERT INTO qq_person_roots
WITH RECURSIVE up(person,at) AS(
 SELECT id,current_root FROM persons WHERE current_root IS NOT NULL
 UNION SELECT up.person,p.current_root FROM up JOIN persons p ON p.id=up.at WHERE p.current_root IS NOT NULL)
SELECT up.person,up.at FROM up JOIN persons r ON r.id=up.at WHERE r.current_root IS NULL
 AND up.person NOT IN(SELECT person FROM forgotten_people);
UPDATE persons SET current_root=(SELECT root FROM qq_person_roots WHERE person=persons.id),revision=revision+1
 WHERE id IN(SELECT person FROM qq_person_roots) AND current_root!=(SELECT root FROM qq_person_roots WHERE person=persons.id);
DROP TABLE qq_person_roots;

-- Every spelling of a number that has another than its own digits. `shared`: they belong, or belonged, to more than
-- one person, or to a person and a Bot. Those are never made one: what a person has stays theirs.
CREATE TABLE qq_account_places(account TEXT PRIMARY KEY,namespace TEXT NOT NULL,number TEXT NOT NULL,native TEXT NOT NULL,
 shared INTEGER NOT NULL,closed INTEGER NOT NULL,place INTEGER NOT NULL);
-- The place decides who has the plain number, the only one a gateway sends. A Bot comes first. Between different
-- people the plain spelling keeps it. Else an account that an operator closed, or whose person was forgotten, so
-- that no other spelling opens it again; then the one in use, the one with messages, the oldest.
INSERT INTO qq_account_places
WITH spelled AS(
 SELECT id AS account,namespace,native,coalesce(nullif(ltrim(native,'0'),''),'0') AS number FROM accounts
 WHERE platform='qq' AND native NOT GLOB '*[^0-9]*'),
alike AS(SELECT * FROM spelled WHERE (namespace,number) IN(SELECT namespace,number FROM spelled WHERE native!=number)),
owners AS(
 SELECT s.namespace,s.number,count(DISTINCT CASE a.kind WHEN 'self' THEN 'self' ELSE coalesce(p.current_root,p.id) END) AS many
 FROM alike s JOIN assignments a ON a.account_id=s.account LEFT JOIN persons p ON p.id=a.original_person
 GROUP BY s.namespace,s.number),
state AS(
 SELECT s.*,coalesce(o.many>1,0) AS shared,s.native=s.number AS plain,
  coalesce(a.kind='self',0) AS bot,coalesce(a.kind='self' AND a.status='active',0) AS serving,
  a.id IS NOT NULL AS used,a.first_observed AS observed,
  EXISTS(SELECT 1 FROM assignments past WHERE past.account_id=s.account) AS known,
  EXISTS(SELECT 1 FROM events e WHERE e.account_id=s.account)
   OR EXISTS(SELECT 1 FROM assignments past JOIN events e ON e.bot_stage=past.id WHERE past.account_id=s.account) AS spoke,
  coalesce(a.kind='person' AND (a.status='disabled' OR p.enabled=0 OR r.enabled=0),0)
   OR (a.id IS NULL AND EXISTS(SELECT 1 FROM assignments past JOIN forgotten_people f ON f.person=past.original_person
    WHERE past.account_id=s.account)) AS closed
 FROM alike s LEFT JOIN owners o ON o.namespace=s.namespace AND o.number=s.number
 LEFT JOIN assignments a ON a.account_id=s.account AND a.status!='ended'
 LEFT JOIN persons p ON p.id=a.original_person LEFT JOIN persons r ON r.id=coalesce(p.current_root,p.id))
SELECT account,namespace,number,native,shared,closed,row_number() OVER(PARTITION BY namespace,number
  ORDER BY bot DESC,serving DESC,(shared AND plain AND (used OR closed)) DESC,
   closed DESC,used DESC,spoke DESC,known DESC,plain DESC,observed,account) FROM state;

-- Each steps aside first: one row holds a spelling at a time. The first then has the plain number. The others keep
-- the spelling they have, which no gateway sends, or take the one the first left.
UPDATE accounts SET native=native||'#'||id WHERE id IN(SELECT account FROM qq_account_places);
UPDATE accounts SET native=(SELECT CASE WHEN p.place=1 THEN p.number WHEN p.native!=p.number THEN p.native
   ELSE (SELECT o.native FROM qq_account_places o WHERE o.namespace=p.namespace AND o.number=p.number AND o.place=1) END
  FROM qq_account_places p WHERE p.account=accounts.id)
 WHERE id IN(SELECT account FROM qq_account_places);

-- The account each other spelling stands for. A message stored under one of them is found when it arrives again:
-- `one` says the two are one person's, so that a private message is the same one as well.
CREATE TABLE qq_account_spellings(account TEXT PRIMARY KEY REFERENCES accounts(id),
 stands_for TEXT NOT NULL REFERENCES accounts(id),one INTEGER NOT NULL CHECK(one IN(0,1)));
CREATE INDEX qq_account_spelled ON qq_account_spellings(stands_for);
INSERT INTO qq_account_spellings
 SELECT p.account,o.account,NOT p.shared FROM qq_account_places p JOIN qq_account_places o
  ON o.namespace=p.namespace AND o.number=p.number AND o.place=1 WHERE p.place>1;

-- Closed for new messages: every other spelling of a number two people have, every other spelling of a Bot's, and
-- every spelling of a number a person's account of which is closed. A Bot's own account is never closed here.
CREATE TABLE qq_account_closures(stage TEXT PRIMARY KEY,at INTEGER NOT NULL);
INSERT INTO qq_account_closures
 SELECT a.id,max(CAST(unixepoch('subsec')*1000 AS INTEGER),
   coalesce((SELECT max(at) FROM assignment_states WHERE stage=a.id),0)+1)
 FROM qq_account_places p JOIN assignments a ON a.account_id=p.account AND a.status='active'
 WHERE (p.place>1 AND (p.shared OR a.kind='self'))
  OR (a.kind='person' AND EXISTS(SELECT 1 FROM qq_account_places o
   WHERE o.namespace=p.namespace AND o.number=p.number AND o.closed));
UPDATE assignments SET status='disabled' WHERE id IN(SELECT stage FROM qq_account_closures);
INSERT INTO assignment_states(stage,at,status) SELECT stage,at,'disabled' FROM qq_account_closures;

DROP TABLE qq_account_closures;
DROP TABLE qq_account_places;
