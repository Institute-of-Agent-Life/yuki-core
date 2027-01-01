//! The current display name of a group, kept once on its directory row.
use super::group_recovery::{self, Group, received_only_by, spellings};
use crate::Result;
use sqlx::SqliteConnection;

/// Untrusted display metadata as one bounded line; empty when nothing is left to show.
pub fn clean(raw: &str) -> String {
    let spaced: String = raw
        .chars()
        .map(|c| if c.is_ascii_control() { ' ' } else { c })
        .collect();
    let line = spaced.split_whitespace().collect::<Vec<_>>().join(" ");
    line.chars().take(128).collect()
}

/// The name a message just admitted to `entry` through the Bot `stage` carried. An unchanged or empty name writes
/// nothing, and neither does one for a spelling that may be another account space's group, as for a rename notice.
pub(super) async fn observe(
    conn: &mut SqliteConnection,
    entry: &str,
    stage: &str,
    raw: &str,
) -> Result<()> {
    let name = clean(raw);
    if name.is_empty() {
        return Ok(());
    }
    let space: Option<String> =
        sqlx::query_scalar("SELECT space FROM entries WHERE id=? AND scope='group'")
            .bind(entry)
            .fetch_optional(&mut *conn)
            .await?;
    let Some(space) = space else {
        return Ok(());
    };
    if let Some(group) = group_recovery::group(conn, &space, stage).await?
        && !received_only_by(conn, &space, &group).await?
    {
        return Ok(());
    }
    sqlx::query(
        "UPDATE contact_spaces SET name=?1 WHERE name<>?1 AND id IN(SELECT s.id FROM entries d
         JOIN contact_spaces s ON (s.space_key=d.space OR s.id=lower(d.space)) WHERE d.id=?2 AND d.scope='group')",
    )
    .bind(name)
    .bind(entry)
    .execute(conn)
    .await?;
    Ok(())
}

/// The directory row a rename of `group` changes, or None when the group is unknown or already has
/// this name. A group stored under several spellings is the one that still has an open entry. A spelling that
/// names no account space may be another one's group of that number, so it counts only with proof.
pub async fn stale(
    conn: &mut SqliteConnection,
    group: &Group,
    name: &str,
) -> Result<Option<String>> {
    let mut known: Option<(String, String)> = None;
    for space in std::iter::once(group.space()).chain(spellings(conn, group).await?) {
        if !received_only_by(conn, &space, group).await? {
            continue;
        }
        let row: Option<(String, String, bool)> = sqlx::query_as(
            "SELECT id,name,EXISTS(SELECT 1 FROM entries WHERE scope='group' AND space=?1 AND closed_at IS NULL)
             FROM contact_spaces WHERE space_key=?1",
        )
        .bind(&space)
        .fetch_optional(&mut *conn)
        .await?;
        if let Some((id, current, open)) = row {
            if open {
                known = Some((id, current));
                break;
            }
            known.get_or_insert((id, current));
        }
    }
    Ok(known.and_then(|(id, current)| (current != name).then_some(id)))
}

/// Apply a rename notice, checked again inside the writer transaction.
pub async fn rename(conn: &mut SqliteConnection, group: &Group, name: &str) -> Result<()> {
    if let Some(id) = stale(conn, group, name).await? {
        sqlx::query("UPDATE contact_spaces SET name=? WHERE id=?")
            .bind(name)
            .bind(id)
            .execute(conn)
            .await?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::clean;

    #[test]
    fn a_name_is_one_bounded_line() {
        assert_eq!(clean(" new\n native\0name "), "new native name");
        assert_eq!(clean(" \n\0 "), "");
        assert_eq!(clean(&"群".repeat(129)), "群".repeat(128));
    }
}
