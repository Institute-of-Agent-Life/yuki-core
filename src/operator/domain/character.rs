use super::*;

async fn create(db: &mut SqliteConnection, name: &str) -> Result<()> {
    let id = crate::identity::new_id(db).await?;
    put(
        db,
        "character-profile",
        &json!({"id":id,"slug":id,"display_name":name,
        "bio":"","accent":{"light":"#3A6BD6","dark":"#7FA4FF"},"revision":1,
        "avatar_revision":0,"avatar":null,"default_avatar":null}),
    )
    .await
}
/// Before the first start: a character named here no longer follows the configuration file's name.
pub(crate) async fn name_character(db: &mut SqliteConnection, name: &str) -> Result<Value> {
    let name = name.trim();
    if name.is_empty() || name.contains(char::is_control) {
        return Err("invalid character name".into());
    }
    if get(db, "character-profile").await?.is_none() {
        create(db, name).await?;
        put(db, "character-name-managed", &json!(true)).await?;
    }
    let profile = read(db).await?;
    Ok(
        json!({"id":profile["id"],"display_name":profile["display_name"],
        "revision":profile["revision"],"avatar_revision":profile["avatar_revision"]}),
    )
}
pub(super) async fn start(db: &mut SqliteConnection, service: &Service) -> Result<()> {
    if get(db, "character-profile").await?.is_none() {
        match &service.first_name {
            Some(name) => {
                name_character(db, name).await?;
            }
            None => create(db, &service.name).await?,
        }
    } else if get(db, "character-name-managed").await?.is_none() {
        let mut value = read(db).await?;
        value["display_name"] = json!(service.name);
        put(db, "character-profile", &value).await?;
    }
    put(db, "character-aliases", &json!(service.aliases)).await
}
/// What people call the character: its current name, and BOT_ALIASES as of this start.
pub(crate) async fn names(db: &mut SqliteConnection) -> Result<Vec<String>> {
    let mut names: Vec<String> = match get(db, "character-aliases").await? {
        Some(aliases) => serde_json::from_value(aliases)?,
        None => Vec::new(),
    };
    if let Some(profile) = get(db, "character-profile").await? {
        names.extend(profile["display_name"].as_str().map(str::to_owned));
    }
    Ok(names)
}
/// The character's current name, or None before the first start gave it one.
pub(crate) async fn character_name(db: &mut SqliteConnection) -> Result<Option<String>> {
    Ok(get(db, "character-profile")
        .await?
        .and_then(|profile| profile["display_name"].as_str().map(str::to_owned)))
}
pub(super) async fn read(db: &mut SqliteConnection) -> Result<Value> {
    get(db, "character-profile")
        .await?
        .ok_or_else(|| "character_unavailable".into())
}
pub(super) async fn identity(db: &mut SqliteConnection, service: &Service) -> Result<Value> {
    let profile = read(db).await?;
    let name = profile["display_name"]
        .as_str()
        .ok_or("invalid_character")?;
    let mut aliases = Vec::new();
    for alias in std::iter::once(name).chain(service.aliases.iter().map(String::as_str)) {
        if !alias.trim().is_empty() && !aliases.contains(&alias) {
            aliases.push(alias);
        }
    }
    Ok(
        json!({"id":profile["id"],"display_name":name,"aliases":aliases,"revision":profile["revision"]}),
    )
}
pub(super) async fn update(
    db: &mut SqliteConnection,
    actor: &Actor,
    body: &Value,
) -> Result<Value> {
    validate("CharacterUpdateBody", body)?;
    let method = "character.update";
    if let Some(old) = previous(db, actor, method, body).await? {
        return Ok(old["result"].clone());
    }
    let object = body.as_object().ok_or("validation_error")?;
    if object.keys().any(|k| {
        !matches!(
            k.as_str(),
            "request_id" | "expected_revision" | "display_name" | "bio" | "slug" | "accent"
        )
    }) {
        return Err("validation_error".into());
    }
    let mut profile = read(db).await?;
    if body["expected_revision"] != profile["revision"] {
        return Err("version_conflict".into());
    }
    for name in ["display_name", "bio", "slug", "accent"] {
        if let Some(value) = body.get(name) {
            profile[name] = value.clone()
        }
    }
    profile["revision"] = json!(
        profile["revision"]
            .as_u64()
            .ok_or("invalid_character_revision")?
            .checked_add(1)
            .ok_or("revision_exhausted")?
    );
    validate("CharacterProfile", &profile)?;
    put(db, "character-profile", &profile).await?;
    if body.get("display_name").is_some() {
        put(db, "character-name-managed", &json!(true)).await?;
    }
    record(db, actor, method, body, &profile).await?;
    Ok(profile)
}
