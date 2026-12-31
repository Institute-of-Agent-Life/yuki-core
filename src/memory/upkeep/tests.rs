use super::*;
use chrono::TimeZone;

#[test]
fn a_slot_is_the_latest_reached_hour_of_its_zone() {
    let at = |hour, minute| Utc.with_ymd_and_hms(2026, 3, 2, hour, minute, 0).unwrap();
    let night = |now| slot(now, "Asia/Shanghai", &[5]).unwrap();
    // 05:00 in Shanghai is 21:00 UTC of the day before.
    assert_eq!(night(at(20, 59)), "2026-03-02:05");
    assert_eq!(night(at(21, 0)), "2026-03-03:05");
    let cycle = |now| slot(now, "UTC", &[20, 4, 12]).unwrap();
    assert_eq!(cycle(at(3, 0)), "2026-03-01:20");
    assert_eq!(cycle(at(4, 0)), "2026-03-02:04");
    assert_eq!(cycle(at(19, 59)), "2026-03-02:12");
}

fn row(number: i64, text: &str, vector: Option<&[f32]>) -> Compared {
    let bytes: Option<Vec<u8>> =
        vector.map(|values| values.iter().flat_map(|v| v.to_le_bytes()).collect());
    Compared {
        number,
        changed: true,
        tried: None,
        text: text.into(),
        vector: bytes.and_then(|bytes| normalized(&bytes)),
    }
}

#[test]
fn closeness_is_the_cosine_of_vectors_and_the_words_without_them() {
    let rows = [
        row(1, "a", Some(&[2.0, 0.0])),
        row(2, "b", Some(&[1.0, 1.0])),
        row(3, "c", Some(&[0.0, 5.0])),
    ];
    let near: Vec<(i64, i64)> = neighbors(&rows, 0.7).iter().map(|p| (p.0, p.1)).collect();
    assert_eq!(near, [(1, 2), (2, 3)]);
    let rows = [
        row(1, "likes green tea in the morning", None),
        row(2, "likes green tea in the evening", None),
        row(3, "owns a bicycle", None),
    ];
    let near = neighbors(&rows, 0.7);
    assert!(near.iter().any(|p| (p.0, p.1) == (1, 2)));
    assert!(near.iter().all(|p| p.0 < p.1));
    assert!(normalized(&[0; 8]).is_none());
}

#[test]
fn a_page_ends_at_a_partition_and_names_the_last_one_shown() {
    let part = |key: &str, from: i64, count: i64| Partition {
        key: key.into(),
        rows: (from..from + count)
            .map(|n| row(n, "", Some(&[1.0, n as f32])))
            .collect(),
    };
    let parts = [part("a", 1, 150), part("b", 500, 150), part("c", 1000, 2)];
    let first = page(&parts);
    let shown = first["partitions"].as_array().unwrap();
    assert_eq!(first["next"], shown[shown.len() - 1]["key"]);
    assert!(shown.len() < 3);
    assert!(page(&parts[2..])["next"].is_null());
}
