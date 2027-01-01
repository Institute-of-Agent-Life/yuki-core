-- Reader 252. The answer of /ai link holds a live code while it is on its way. Once it is sent, refused, of unknown
-- outcome or given up, what is kept of the send says the same without it, as the message in the history does.
CREATE TRIGGER hide_sent_link_code AFTER UPDATE OF reply_state ON memory_command_events
WHEN NEW.reply_state IS NOT NULL AND EXISTS(SELECT 1 FROM operations WHERE namespace=NEW.execution
 AND operation_id='memory-reply:'||NEW.event AND payload LIKE '%绑定码：%（10 分钟内有效，使用一次后失效）%') BEGIN
 UPDATE operations SET payload=substr(payload,1,instr(payload,'绑定码：')+3)||'[内容已隐藏]'||substr(payload,instr(payload,'（10 分钟内有效，'))
  WHERE namespace=NEW.execution AND payload LIKE '%绑定码：%（10 分钟内有效，%';
 UPDATE operations SET result=substr(result,1,instr(result,'绑定码：')+3)||'[内容已隐藏]'||substr(result,instr(result,'（10 分钟内有效，'))
  WHERE namespace=NEW.execution AND result LIKE '%绑定码：%（10 分钟内有效，%';
 UPDATE social_parts SET params=substr(params,1,instr(params,'绑定码：')+3)||'[内容已隐藏]'||substr(params,instr(params,'（10 分钟内有效，'))
  WHERE namespace=NEW.execution AND params LIKE '%绑定码：%（10 分钟内有效，%';
 UPDATE host_calls SET args=substr(args,1,instr(args,'绑定码：')+3)||'[内容已隐藏]'||substr(args,instr(args,'（10 分钟内有效，'))
  WHERE execution=NEW.execution AND args LIKE '%绑定码：%（10 分钟内有效，%';
 UPDATE host_calls SET result=substr(result,1,instr(result,'绑定码：')+3)||'[内容已隐藏]'||substr(result,instr(result,'（10 分钟内有效，'))
  WHERE execution=NEW.execution AND result LIKE '%绑定码：%（10 分钟内有效，%';
END;
-- The answers sent before this.
UPDATE memory_command_events SET reply_state=reply_state WHERE reply_state IS NOT NULL AND EXISTS(SELECT 1 FROM operations o
 WHERE o.namespace=execution AND o.operation_id='memory-reply:'||event AND o.payload LIKE '%绑定码：%');
