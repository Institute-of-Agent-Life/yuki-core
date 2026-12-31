//! The sticker collections: how many each platform has, and their index made again.
use super::{run::Call, unavailable};
use crate::Result;

pub(super) async fn run(call: &Call<'_>, name: &str, rest: &str) -> Result<String> {
    let words: Vec<&str> = (!name.is_empty())
        .then_some(name)
        .into_iter()
        .chain(rest.split_whitespace())
        .collect();
    let host = call.store.host.as_ref().ok_or_else(unavailable)?;
    // A bare `sticker` followed by anything else, or two platforms, is no line of this family.
    host.sticker_command(call.store, &words)
        .await?
        .ok_or_else(unavailable)
}
