// SPDX-License-Identifier: GPL-3.0-or-later
//! Properties of the Rust interface. `tests/test_recipe_model.py` compares the
//! rules themselves with Python.
use karyo_recipe_model::{validate_partial, Account, Error, KeySource, RuntimeSource, UNCHECKED};
use serde_json::{json, Value};

fn document() -> Value {
    json!({
        "schema": 1,
        "system": {
            "name": "Example",
            "version": "1.0",
            "base": {"repository": "/srv/example", "ref": "main", "recipe": "image.json"},
        },
        "users": [{
            "id": "owner",
            "account": {"installer": true},
            "workspaces": [{"id": "main", "title": "Main"}, {"id": "work", "title": "Work"}],
        }],
    })
}

/// Replaces one value and returns the error, if there is one.
fn error_after(pointer: &str, value: Value) -> Option<Error> {
    let mut input = document();
    *input.pointer_mut(pointer).unwrap() = value;
    validate_partial(&input).err()
}

#[test]
fn defaults_become_typed_values() {
    let Ok(checked) = validate_partial(&document()) else {
        panic!("the example is valid");
    };
    assert!(checked.confidential);
    let user = &checked.users[0];
    assert!(matches!(user.account, Account::Installer));
    let accounts = user.workspaces.iter().map(|workspace| {
        let account = workspace.account.as_ref();
        account.map(|name| name.as_str())
    });
    assert!(accounts.eq([None, Some("owner-work")]));
}

#[test]
fn errors_hold_no_input() {
    for pointer in [
        "",
        "/schema",
        "/system/name",
        "/system/version",
        "/system/base/repository",
        "/system/base/ref",
        "/system/base/recipe",
        "/users/0/id",
        "/users/0/account",
        "/users/0/workspaces/1/title",
    ] {
        for value in [json!("canary\0"), json!({"canary": "canary"})] {
            let error = error_after(pointer, value).expect("invalid input");
            assert!(
                !format!("{error} {error:?}").contains("canary"),
                "{pointer}"
            );
        }
    }
}

#[test]
fn account_errors_name_the_position() {
    let mut input = document();
    input["users"][0]["workspaces"][1]["account"] = json!("games");
    let error = validate_partial(&input).err().expect("a system account");
    assert_eq!(
        error.to_string(),
        "users[0].workspaces[1].account collides with a system account of the trixie target"
    );
}

#[test]
fn unchecked_sections_are_named_but_not_returned() {
    let mut input = document();
    for section in UNCHECKED {
        input[section] = json!("canary");
    }
    let Ok(checked) = validate_partial(&input) else {
        panic!("only unchecked input is invalid");
    };
    let output = serde_json::to_string(&checked).unwrap();
    assert!(!output.contains("canary"));
}

#[test]
fn absent_sections_have_defaults() {
    let Ok(checked) = validate_partial(&document()) else {
        panic!("the example is valid");
    };
    assert_eq!(checked.packages.directory, "packages");
    assert!(checked.packages.install.is_empty());
    assert!(checked.packages.require_local.is_empty());
    assert!(checked.packages.snapshots.is_empty());
    assert!(checked.repositories.is_empty());
    assert!(checked.files.is_empty());
}

#[test]
fn repositories_become_typed_values() {
    let mut input = document();
    input["repositories"] = json!([{
        "id": "example",
        "uri": "https://packages.example.invalid/debian//",
        "suite": "stable",
        "components": ["main"],
        "packages": ["example-tool"],
        "key": {"fingerprint": "A".repeat(40), "url": "https://packages.example.invalid/key/"},
    }]);
    let Ok(checked) = validate_partial(&input) else {
        panic!("the repository is valid");
    };
    let repository = &checked.repositories[0];
    assert_eq!(repository.uri, "https://packages.example.invalid/debian");
    assert!(repository.runtime_source == RuntimeSource::Managed);
    assert!(repository.source_file.is_none() && repository.keyring.is_none());
    assert!(matches!(
        &repository.key.source,
        KeySource::Url(url) if url == "https://packages.example.invalid/key/"
    ));
}

#[test]
fn url_errors_hold_no_input() {
    for (url, message) in [
        (
            "https://user:canary@example.invalid/",
            "Base Git source requires a supported authenticated transport",
        ),
        ("https://user:canary@[", "Distribution URL is malformed"),
        ("https://[canary]/", "Distribution URL is malformed"),
        (
            "https://canary\u{ff20}example.invalid/",
            "Distribution URL is malformed",
        ),
    ] {
        let error = error_after("/system/base/repository", json!(url)).expect("invalid input");
        assert_eq!(error.to_string(), message);
        assert!(!format!("{error:?}").contains("canary"));
    }
}

#[test]
fn malformed_extensions_do_not_select_versions() {
    let mut input = document();
    input["packages"] = json!({"install": ["example-tool=1"]});
    for extensions in [
        json!(null),
        json!([null, "canary", {}]),
        json!([{"package": "example-tool=2"}]),
    ] {
        input["extensions"] = extensions;
        assert!(validate_partial(&input).is_ok());
    }
    input["extensions"] = json!([{
        "user": "owner",
        "workspace": "main",
        "package": "example-tool=2",
        "handler": "org.example.Handler",
        "input": "settings.json",
    }]);
    let error = validate_partial(&input).err().expect("two versions");
    assert_eq!(
        error.to_string(),
        "Workspaces share one package database and cannot select conflicting versions"
    );
}
