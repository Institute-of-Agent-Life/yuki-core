-- Where each part a gateway plugin sends goes, by which Bot and for whom, written before it leaves. What becomes of it is
-- kept by this, and not by the conversation the turn came from: a turn may write to another one.
CREATE TABLE gateway_deliveries(
 namespace TEXT NOT NULL,
 child TEXT NOT NULL,
 entry TEXT NOT NULL REFERENCES entries(id),
 stage TEXT NOT NULL REFERENCES assignments(id),
 sender TEXT NOT NULL,
 -- The conversation's own generation, so that its history shows the message in the talk it was said in.
 window INTEGER NOT NULL,
 PRIMARY KEY(namespace,child),
 FOREIGN KEY(namespace,child) REFERENCES operations(namespace,operation_id)
);
-- Parts already on their way: where their Work had moved, in Yuki's own turn, or in the conversation of the message.
INSERT INTO gateway_deliveries(namespace,child,entry,stage,sender,window)
SELECT c.execution,c.operation,d.id,i.bot_stage,
 coalesce((SELECT n.principal FROM personal_send_moves p JOIN personal_work_moves m ON m.id=p.location JOIN work_nodes n ON n.id=m.work
            WHERE p.execution=o.namespace AND p.operation=o.parent),x.original_actor,x.origin),
 coalesce((SELECT generation FROM main_windows WHERE conversation=d.id),1)
FROM host_calls c JOIN operations o ON o.namespace=c.execution AND o.operation_id=c.operation JOIN executions x ON x.id=c.execution
JOIN host_installations i ON i.plugin=c.plugin AND i.bot_stage IS NOT NULL
JOIN entries d ON d.id=json_extract(c.args,'$.route.entry')
WHERE c.method='gateway.dispatch_part' AND c.state IN('queued','dispatched','not_dispatched')
 AND coalesce(x.original_actor,x.origin) IS NOT NULL;
