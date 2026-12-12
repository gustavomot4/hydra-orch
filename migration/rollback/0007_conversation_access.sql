CREATE TEMP TABLE conversation_access_rollback_guard (empty INTEGER CHECK(empty=1));
INSERT INTO conversation_access_rollback_guard
 SELECT NOT EXISTS(SELECT 1 FROM conversations WHERE direct_write<>0 OR automatic_workflow<>0)
 AND NOT EXISTS(SELECT 1 FROM conversation_turns t JOIN conversations c ON c.id=t.conversation_id
                WHERE t.access_mode<>c.access_mode OR t.recover_attempt_id IS NOT NULL);
DROP TABLE conversation_access_rollback_guard;
ALTER TABLE conversation_turns DROP COLUMN recover_attempt_id;
ALTER TABLE conversation_turns DROP COLUMN access_mode;
ALTER TABLE conversations DROP COLUMN automatic_workflow;
ALTER TABLE conversations DROP COLUMN direct_write;
