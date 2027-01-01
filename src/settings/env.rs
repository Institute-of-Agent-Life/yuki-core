//! One reading of the environment, and upstream's rules for turning its text into values.
use crate::Result;
use std::{
    collections::{BTreeMap, BTreeSet},
    ffi::OsString,
    ops::RangeInclusive,
    sync::Mutex,
};

/// Values by upper-case name. A name spelled in upper case wins over its other spellings.
/// `None` is a value that is not text.
#[derive(Default)]
pub(super) struct Env {
    values: BTreeMap<String, Option<String>>,
    /// Every name a family has read, set or not.
    read: Mutex<BTreeSet<String>>,
}

impl Env {
    pub(super) fn from_process() -> Self {
        Self::new(std::env::vars_os())
    }
    pub(super) fn new(variables: impl Iterator<Item = (OsString, OsString)>) -> Self {
        let mut values = BTreeMap::new();
        for (name, value) in variables {
            let Some(name) = name.to_str() else { continue };
            let upper = name.to_ascii_uppercase();
            if upper == name || !values.contains_key(&upper) {
                values.insert(upper, value.into_string().ok());
            }
        }
        Self {
            values,
            ..Self::default()
        }
    }
    /// The same variables with these laid over them.
    pub(super) fn with<'a>(&self, over: impl Iterator<Item = (&'a str, &'a str)>) -> Self {
        let mut values = self.values.clone();
        for (name, value) in over {
            values.insert(name.into(), Some(value.into()));
        }
        Self {
            values,
            ..Self::default()
        }
    }
    /// Whether some family has read this name. One that is only compared with a default is not.
    pub(super) fn reads(&self, name: &str) -> bool {
        self.read.lock().unwrap().contains(name)
    }
    fn value(&self, name: &str) -> Result<Option<&str>> {
        self.read.lock().unwrap().insert(name.into());
        match self.values.get(name) {
            None => Ok(None),
            Some(Some(value)) => Ok(Some(value.trim())),
            Some(None) => Err(crate::refused(format!("{name} must be text"))),
        }
    }
    /// Text without the space around it. A blank value is a variable that is not set.
    pub(super) fn text(&self, name: &str) -> Result<Option<String>> {
        Ok(self
            .value(name)?
            .filter(|value| !value.is_empty())
            .map(str::to_owned))
    }
    /// A comma-separated list without its blank items.
    pub(super) fn list(&self, name: &str) -> Result<Option<Vec<String>>> {
        Ok(self.text(name)?.map(|text| {
            text.split(',')
                .map(str::trim)
                .filter(|item| !item.is_empty())
                .map(str::to_owned)
                .collect()
        }))
    }
    pub(super) fn boolean(&self, name: &str) -> Result<Option<bool>> {
        self.value(name)?
            .map(|value| match value.to_ascii_lowercase().as_str() {
                "1" | "true" | "t" | "yes" | "y" | "on" => Ok(true),
                "0" | "false" | "f" | "no" | "n" | "off" => Ok(false),
                _ => Err(crate::refused(format!("{name} must be true or false"))),
            })
            .transpose()
    }
    pub(super) fn integer(&self, name: &str, range: RangeInclusive<i64>) -> Result<Option<i64>> {
        self.value(name)?
            .map(|value| {
                whole(value)
                    .filter(|number| range.contains(number))
                    .ok_or_else(|| {
                        let (low, high) = (range.start(), range.end());
                        let refusal = if *high == i64::MAX {
                            format!("{name} must be a whole number of at least {low}")
                        } else {
                            format!("{name} must be a whole number from {low} to {high}")
                        };
                        crate::refused(refusal)
                    })
            })
            .transpose()
    }
    /// A finite number `accepts` takes; `bounds` says which in the refusal.
    pub(super) fn number(
        &self,
        name: &str,
        bounds: &str,
        accepts: impl Fn(f64) -> bool,
    ) -> Result<Option<f64>> {
        self.value(name)?
            .map(|value| {
                value
                    .parse::<f64>()
                    .ok()
                    .filter(|number| number.is_finite() && accepts(*number))
                    .ok_or_else(|| crate::refused(format!("{name} must be a number {bounds}")))
            })
            .transpose()
    }
    /// Whether a variable is set to something other than these values.
    pub(super) fn differs(&self, name: &str, known: &[&str]) -> bool {
        let Some(value) = self.values.get(name) else {
            return false;
        };
        let Some(value) = value.as_deref().map(str::trim) else {
            return true;
        };
        let same = |other: &&str| {
            value.eq_ignore_ascii_case(other)
                || matches!((value.parse::<f64>(), other.parse::<f64>()), (Ok(a), Ok(b)) if a == b)
        };
        !value.is_empty() && !known.iter().any(same)
    }
}

/// Upstream also takes `1_000` and `5.0` for a whole number.
fn whole(value: &str) -> Option<i64> {
    let value = match value.split_once('.') {
        Some((whole, zeros)) if !zeros.is_empty() && zeros.bytes().all(|b| b == b'0') => whole,
        Some(_) => return None,
        None => value,
    };
    if value.starts_with('_') || value.ends_with('_') || value.contains("__") {
        return None;
    }
    value.replace('_', "").parse().ok()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn env(variables: &[(&str, &str)]) -> Env {
        Env::new(
            variables
                .iter()
                .map(|(name, value)| ((*name).into(), (*value).into())),
        )
    }

    #[test]
    fn names_are_not_case_sensitive_and_the_exact_one_wins() {
        assert_eq!(
            env(&[("app_Host", "a")]).text("APP_HOST").unwrap().unwrap(),
            "a"
        );
        for order in [["APP_HOST", "app_host"], ["app_host", "APP_HOST"]] {
            let both = env(&order.map(|name| (name, name)));
            assert_eq!(both.text("APP_HOST").unwrap().unwrap(), "APP_HOST");
        }
    }

    #[test]
    fn numbers_and_switches_read_as_upstream_reads_them() {
        for (text, value) in [
            ("7", Some(7)),
            (" 1_000 ", Some(1000)),
            ("5.0", Some(5)),
            ("5.5", None),
            ("_5", None),
            ("", None),
            ("0", None),
        ] {
            let read = env(&[("N", text)]).integer("N", 1..=i64::MAX);
            assert_eq!(read.ok().flatten(), value, "{text}");
        }
        for (text, value) in [
            ("ON", Some(true)),
            ("no", Some(false)),
            ("2", None),
            ("", None),
        ] {
            assert_eq!(env(&[("B", text)]).boolean("B").ok().flatten(), value);
        }
        assert!(env(&[("N", "nan")]).number("N", "", |_| true).is_err());
        assert!(env(&[]).integer("N", 1..=2).unwrap().is_none());
        assert!(env(&[("L", " , ")]).list("L").unwrap().unwrap().is_empty());
    }
}
