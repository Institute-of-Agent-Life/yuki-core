//! Who may be shown what: the one rule every fact, message and quote passes before a call reads it, and again before
//! its reply is written.
use crate::memory::layers::Origin;

/// Where a call reads and writes: one group, or the private chats of one person as written, whoever that person was
/// merged with since.
#[derive(Clone, Copy)]
pub(super) enum Audience<'a> {
    Group(&'a str),
    Private(&'a str),
}
impl<'a> Audience<'a> {
    pub(super) fn of(space: Option<&'a str>, person: Option<&'a str>) -> Option<Self> {
        space.map(Self::Group).or_else(|| person.map(Self::Private))
    }
    fn holds(self, row: &Origin) -> bool {
        match self {
            Self::Group(space) => !row.private && row.space.as_deref() == Some(space),
            Self::Private(own) => row.private && row.person.as_deref() == Some(own),
        }
    }
    /// Whether everything an episode rests on, what a tool found included, is from here.
    pub(super) fn whole(self, evidence: Option<&Vec<Origin>>) -> bool {
        evidence.is_some_and(|rows| !rows.is_empty() && rows.iter().all(|row| self.holds(row)))
    }
    /// Whether every recorded word behind a fact was said here, and said by the person it is about. A fact whose
    /// words are not recorded is shown to nobody. Yuki's own principles for everybody only need a public place.
    pub(super) fn admits(
        self,
        person: Option<&str>,
        everybody: bool,
        evidence: Option<&Vec<Origin>>,
    ) -> bool {
        let here = |row: &Origin| row.direct && self.holds(row);
        evidence.is_some_and(|rows| {
            !rows.is_empty()
                && rows.iter().all(|row| {
                    (here(row) && person.is_none_or(|own| row.author.as_deref() == Some(own)))
                        || (everybody && row.direct && !row.private)
                })
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn said(private: bool, place: &str, author: &str) -> Origin {
        Origin {
            direct: true,
            private,
            joined: false,
            root: Some("root".into()),
            person: private.then(|| place.to_owned()),
            author: Some(author.into()),
            space: (!private).then(|| place.to_owned()),
        }
    }

    #[test]
    fn every_word_has_to_come_from_the_place_and_the_person() {
        let (red, ann) = (Audience::Group("red"), Audience::Private("ann"));
        let shown = |at: Audience, rows: Vec<Origin>| at.admits(Some("ann"), false, Some(&rows));
        assert!(shown(red, vec![said(false, "red", "ann")]));
        assert!(!shown(
            red,
            vec![said(false, "red", "ann"), said(false, "blue", "ann")]
        ));
        assert!(!shown(red, vec![said(false, "red", "bea")]));
        assert!(!shown(red, vec![said(true, "ann", "ann")]));
        assert!(shown(ann, vec![said(true, "ann", "ann")]));
        assert!(!shown(ann, vec![said(false, "red", "ann")]));
        // Bea was merged into Ann's person since: what Bea said in private stays Bea's.
        assert!(!shown(ann, vec![said(true, "bea", "bea")]));
        assert!(!shown(red, vec![]) && !red.admits(None, true, None));
        // One row from elsewhere leaves a whole episode out; what a tool found here does not.
        let tool = |place: &str| Origin {
            direct: false,
            author: None,
            ..said(false, place, "ann")
        };
        assert!(red.whole(Some(&vec![said(false, "red", "bea"), tool("red")])));
        assert!(!red.whole(Some(&vec![said(false, "red", "bea"), tool("blue")])));
        assert!(!red.whole(Some(&vec![
            said(false, "red", "bea"),
            said(true, "ann", "ann")
        ])));
        assert!(!ann.whole(Some(&vec![
            said(true, "ann", "ann"),
            said(true, "bea", "bea")
        ])));
        assert!(!ann.whole(Some(&vec![])) && !ann.whole(None));
        let blue = vec![said(false, "blue", "ann")];
        assert!(red.admits(None, true, Some(&blue)) && !red.admits(None, false, Some(&blue)));
    }
}
