// SPDX-License-Identifier: GPL-3.0-or-later
//! Properties of the Rust interface. `tests/test_recipe_model.py` compares the
//! rules themselves with Python.
use karyo_recipe_model::{validate_partial, Account, Error, UNCHECKED};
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
    for section in ["packages", "repositories", "files", "extensions", "output"] {
        assert!(UNCHECKED.contains(&section));
        input[section] = json!("canary");
    }
    input["system"]["base"]["repository"] = json!("https://user:canary@example.invalid/");
    let Ok(checked) = validate_partial(&input) else {
        panic!("only unchecked input is invalid");
    };
    assert!(checked.system.base.repository.is_none());
    let output = serde_json::to_string(&checked).unwrap();
    assert!(!output.contains("canary"));
}
