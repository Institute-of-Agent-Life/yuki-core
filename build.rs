use std::{collections::BTreeMap, env, fs, path::PathBuf};

#[path = "build/opencc.rs"]
mod opencc;
#[path = "build/plugin_surface.rs"]
mod plugin_surface;
#[path = "build/schema.rs"]
mod schema;
fn main() {
    plugin_surface::compile(&PathBuf::from(env::var_os("OUT_DIR").unwrap()));
    println!("cargo:rerun-if-changed=native/vec1");
    cc::Build::new()
        .file("native/vec1/vec1.c")
        .include("native/vec1")
        .define("VEC1_STATIC", None)
        .define("sqlite3_extension_init", "sqlite3_yuki_vec1_init")
        .warnings(false)
        .compile("yuki_vec1");
    opencc::compile(&PathBuf::from(env::var_os("OUT_DIR").unwrap()));
    let directory = PathBuf::from(env::var_os("CARGO_MANIFEST_DIR").unwrap()).join("migrations");
    println!("cargo:rerun-if-changed=migrations");
    let mut migrations = BTreeMap::new();
    for entry in fs::read_dir(directory).unwrap() {
        let entry = entry.unwrap();
        let name = entry.file_name();
        let name = name.to_str().expect("UTF-8 migration filename");
        // AppleDouble contains filesystem metadata, not another SQL migration.
        if name.starts_with("._")
            || !name.ends_with(".sql")
            || !entry.file_type().unwrap().is_file()
        {
            continue;
        }
        let (version, description) = name
            .trim_end_matches(".sql")
            .split_once('_')
            .expect("VERSION_description.sql");
        let version: i64 = version.parse().expect("integer migration version");
        assert!(version > 0, "migration version must be positive");
        assert!(
            migrations
                .insert(version, (description.replace('_', " "), entry.path()))
                .is_none(),
            "duplicate migration version"
        );
    }
    assert!(!migrations.is_empty(), "no migrations found");
    schema::compile(
        &PathBuf::from(env::var_os("OUT_DIR").unwrap()),
        migrations.values().map(|(_, path)| path.as_path()),
    );
    let mut generated = String::from("vec![\n");
    for (version, (description, path)) in migrations {
        generated.push_str(&format!(
            "sqlx::migrate::Migration::new({version}, {description:?}.into(), sqlx::migrate::MigrationType::Simple, include_str!({path:?}).into(), false),\n"
        ));
    }
    generated.push_str("]\n");
    fs::write(
        PathBuf::from(env::var_os("OUT_DIR").unwrap()).join("migrations.rs"),
        generated,
    )
    .unwrap();
}
