# Plugin messages candidate

A plugin says something in the turn it is answering a call of. Every request carries the `handle` of that `tool.call` or `command.invoke`, and a `key` of the plugin's own. The Host knows from the handle in which conversation, for whom and by which Bot. The plugin cannot name any of these.

| Method | Grant | Where to |
| --- | --- | --- |
| `message.send_group` | `message.group_send` | the turn's own group, or the group `space_id` for an administrator |
| `message.send_private` | `message.private_send` | whom the turn acts for, or `person_id` when the message mentions them or an administrator asks |
| `message.send_image` | `message.media_send` | either of these by `target_type`; the picture is an `artifact_id` of `media.publish`, until its `ttl_seconds` are over |
| `onebot.send_group`, `onebot.send_private` | `onebot.send` | the same, by QQ number, from a QQ conversation; the text goes as one message |
| `onebot.send_music` | `onebot.send` | the turn's own QQ conversation; a card of a provider, or one of the plugin's own with public addresses |
| `onebot.mutate` | `onebot.mutate` | an administrator's turn only: `send_msg`, `send_group_msg` and `send_private_msg` with their own segments |

`key` names one send of the call. The same request again is answered with what became of the first and sends nothing, also after the conversation was begun anew, the person was disabled or the picture expired. Another request under the same key is refused with `idempotency_conflict`.

`refused` is null when there is a send to tell about. Otherwise nothing is sent, and it is `permission_denied`, `invalid_target`, `validation_error`, `media_unavailable`, `not_supported`, `idempotency_conflict`, or `plugin_send_source_mismatch` when the turn may not write there any more.

`status` is `succeeded` when every part arrived, `failed` when every part was tried and one did not arrive, and `unknown` otherwise; `parts` has each of them. The Host never sends one of them again by itself, and a plugin must not either: `retryable` is always false.
