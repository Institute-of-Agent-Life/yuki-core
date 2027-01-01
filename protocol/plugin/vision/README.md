# Plugin vision candidate

`vision.analyze` asks a vision model about the pictures of one message. It needs the `vision.analyze` grant and `forget.owner`.

`origin` names the message: the `handle` of a Host call the plugin is answering, or an `event` it was shown through `observe.metadata`. The plugin cannot name a picture, a file or an address. The message's own pictures are looked at, or those of the message it answers when it has none, five at most. An edited message has the pictures of its last edit.

`question` is passed on as it is. Without one the picture is described. The model file decides who looks: the main model when it reads pictures, otherwise the `[vision]` connection.

An observation is kept for seven days under the pictures' content, the question, the model and the wording of the task. The same look is bought once, whichever plugin asks and whichever message the picture comes in. Forgetting a message it was bought for removes it. A purchase counts in the same limits for each person and group as the descriptions of stickers, and stands in the usage records under `vision`. A request whose answer was lost is never sent again by the Host.

The result has `ok`, `observation` and `error`. The errors are `vision.no_current_media`, `vision.unavailable` when no model reads pictures, `vision.resource_unavailable`, `vision.too_large`, `vision.rate_limited`, `vision.queue_full`, `vision.queue_timeout`, `vision.outcome_unknown` when the request may have been paid for, and the fixed code of a picture that cannot be read or of a model's refusal.
