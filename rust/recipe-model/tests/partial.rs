// SPDX-License-Identifier: GPL-3.0-or-later
//! Properties of the Rust interface. `tests/test_recipe_model.py` compares the
//! rules themselves with Python.
use karyo_recipe_model::{
    validate_document, validate_partial, Account, Error, KeySource, RuntimeSource, UNCHECKED,
};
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
fn every_section_is_checked() {
    assert_eq!(UNCHECKED.len(), 0);
    for section in [
        "confidential",
        "system",
        "packages",
        "repositories",
        "users",
        "files",
        "extensions",
        "output",
    ] {
        let mut input = document();
        input[section] = json!("canary");
        assert!(validate_partial(&input).is_err(), "{section}");
    }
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
    assert!(checked.extensions.is_empty());
    assert!(checked.output.signing_key.is_none());
    let output = serde_json::to_value(&checked.output).unwrap();
    assert_eq!(output, json!({}));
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

/// The example with an extension, the file that it reads and a signing key.
fn extended() -> Value {
    let mut input = document();
    input["files"] = json!([{
        "user": "owner",
        "workspace": "work",
        "target": "settings.json",
        "value": {"text": "Example"},
    }]);
    input["extensions"] = json!([{
        "user": "owner",
        "workspace": "work",
        "package": "example-tool=2",
        "handler": "org.example.Handler",
        "input": "settings.json",
    }]);
    input["output"] = json!({"signing_key": "A".repeat(40)});
    input
}

#[test]
fn extensions_and_output_become_typed_values() {
    let Ok(checked) = validate_partial(&extended()) else {
        panic!("the extension is valid");
    };
    let extension = &checked.extensions[0];
    assert_eq!(extension.user.as_str(), "owner");
    assert_eq!(extension.workspace.as_str(), "work");
    assert_eq!(extension.package, "example-tool=2");
    assert_eq!(extension.handler, "org.example.Handler");
    assert_eq!(extension.input, "settings.json");
    assert_eq!(checked.output.signing_key, Some("A".repeat(40)));
}

#[test]
fn extension_errors_come_before_output_and_version_errors() {
    let mut input = extended();
    input["packages"] = json!({"install": ["example-tool=1"]});
    input["extensions"][0]["handler"] = json!("command");
    input["output"]["signing_key"] = json!("short");
    let mut messages = Vec::new();
    for (pointer, repaired) in [
        ("/extensions/0/handler", json!("org.example.Handler")),
        ("/output/signing_key", json!("A".repeat(40))),
        ("/packages/install", json!(["example-tool=2"])),
    ] {
        let error = validate_partial(&input).err().expect("a broken rule");
        messages.push(error.to_string());
        *input.pointer_mut(pointer).unwrap() = repaired;
    }
    assert_eq!(
        messages,
        [
            "Extension must name a packaged handler, not a command",
            "Signing identity must be a complete public fingerprint",
            "Workspaces share one package database and cannot select conflicting versions",
        ]
    );
    assert!(validate_partial(&input).is_ok());
}

#[test]
fn extension_and_output_errors_hold_no_input() {
    for pointer in [
        "/extensions",
        "/extensions/0",
        "/extensions/0/user",
        "/extensions/0/workspace",
        "/extensions/0/package",
        "/extensions/0/handler",
        "/extensions/0/input",
        "/output",
        "/output/signing_key",
    ] {
        for value in [json!("canary\0"), json!({"canary": "canary"})] {
            let mut input = extended();
            *input.pointer_mut(pointer).unwrap() = value;
            let error = validate_partial(&input).err().expect("invalid input");
            assert!(
                !format!("{error} {error:?}").contains("canary"),
                "{pointer}"
            );
        }
    }
}

#[test]
fn normalized_output_is_a_valid_recipe() {
    let mut input = extended();
    input["packages"] = json!({
        "install": ["example-tool"],
        "snapshots": [{"directory": "first", "manifest_sha256": "0".repeat(64)}],
    });
    input["repositories"] = json!([{
        "id": "example",
        "uri": "https://packages.example.invalid/debian/",
        "suite": "stable",
        "components": ["main"],
        "packages": ["example-tool"],
        "key": {"fingerprint": "A".repeat(40), "url": "https://packages.example.invalid/key"},
    }]);
    input["users"][0]["workspaces"][1]["vpn_chain"] = json!({
        "outer": "org.example.Outer",
        "inner": "org.example.Inner",
        "exit_group": "egress",
    });
    input["users"].as_array_mut().unwrap().push(json!({
        "id": "second",
        "account": {"name": "colleague"},
        "workspaces": [{"id": "main", "title": " Main "}],
    }));
    input["files"].as_array_mut().unwrap().push(json!({
        "user": "second",
        "workspace": "main",
        "target": "token",
        "value": {"secret": "example.token"},
    }));
    for input in [document(), input] {
        let Ok(checked) = validate_partial(&input) else {
            panic!("the recipe is valid");
        };
        let normalized = serde_json::to_value(&checked).unwrap();
        assert_eq!(normalized["schema"], json!(1));
        assert_ne!(normalized, input);
        let Ok(again) = validate_partial(&normalized) else {
            panic!("the normalized data is valid");
        };
        assert_eq!(serde_json::to_value(&again).unwrap(), normalized);
        let text = serde_json::to_string(&checked).unwrap();
        let Ok(read) = validate_document(text.as_bytes()) else {
            panic!("the normalized text is valid");
        };
        assert_eq!(serde_json::to_value(&read).unwrap(), normalized);
    }
}

#[test]
fn documents_and_parsed_data_have_equal_results() {
    let input = extended();
    let Ok(parsed) = validate_partial(&input) else {
        panic!("the example is valid");
    };
    let Ok(read) = validate_document(input.to_string().as_bytes()) else {
        panic!("the example is valid as text");
    };
    assert_eq!(
        serde_json::to_value(&read).unwrap(),
        serde_json::to_value(&parsed).unwrap()
    );
}
