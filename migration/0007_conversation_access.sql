ALTER TABLE conversations ADD COLUMN direct_write INTEGER NOT NULL DEFAULT 0 CHECK(direct_write IN (0,1));
ALTER TABLE conversations ADD COLUMN automatic_workflow INTEGER NOT NULL DEFAULT 0 CHECK(automatic_workflow IN (0,1));
ALTER TABLE conversation_turns ADD COLUMN access_mode TEXT NOT NULL DEFAULT 'read-only'
 CHECK(access_mode IN ('read-only','workspace-write','direct-write'));
UPDATE conversation_turns
 SET access_mode=(SELECT c.access_mode FROM conversations c WHERE c.id=conversation_turns.conversation_id);
ALTER TABLE conversation_turns ADD COLUMN recover_attempt_id TEXT REFERENCES attempts(id);
