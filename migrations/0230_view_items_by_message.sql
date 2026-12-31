-- Every message of a group stands in the turns that follow it, so what showed one is looked up by the message.
CREATE INDEX compact_view_item_source ON compact_view_items(item,execution);
