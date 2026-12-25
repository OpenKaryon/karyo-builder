// SPDX-License-Identifier: GPL-3.0-or-later
//! The public contract. `tests/test_rust_yaml.py` compares values with Python.
use std::path::Path;

use karyo_distribution_recipe::{
    load_yaml, Error, Value, MAX_BYTES, MAX_DEPTH, MAX_SCALAR, MAX_TOKENS,
};

fn corpus() -> serde_json::Value {
    let path = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../tests/fixtures/configuration/yaml_corpus.json");
    serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap()
}

fn failure(raw: impl AsRef<[u8]>) -> Option<Error> {
    load_yaml(raw.as_ref()).err()
}

fn string(text: &str) -> Value {
    Value::String(text.to_owned())
}

#[test]
fn the_shared_corpus_is_accepted_or_rejected() {
    let corpus = corpus();
    let focused = &corpus["focused"];
    let mut groups = vec![
        ("accepted", &corpus["accepted"], true),
        ("rejected", &corpus["rejected"], false),
        ("focused, accepted", &focused["accepted"], true),
        ("focused, rejected", &focused["rejected"], false),
    ];
    for (name, documents) in corpus["closed_gaps"].as_object().unwrap() {
        groups.push((name, documents, true));
    }
    let mut wrong = Vec::new();
    for (group, documents, is_valid) in groups {
        for document in documents.as_array().unwrap() {
            let document = document.as_str().unwrap();
            if load_yaml(document.as_bytes()).is_ok() != is_valid {
                wrong.push((group, document));
            }
        }
    }
    assert!(wrong.is_empty(), "{wrong:#?}");
}

#[test]
fn directives_do_not_permit_tags() {
    let directives = "%YAML 1.1\n%FOO bar\n%TAG !e! tag:example.invalid,2000:\n---\n";
    assert!(load_yaml(format!("{directives}a").as_bytes()) == Ok(string("a")));
    for document in ["!e!x a", "!!str a", "! a", "&a b", "*a"] {
        let document = format!("{directives}{document}");
        assert_eq!(failure(document), Some(Error::Unsupported));
    }
}

#[test]
fn no_character_is_reserved() {
    // Every character that can be literal in quotes, except for blanks and breaks.
    let characters: String = ('!'..=char::MAX)
        .filter(|character| {
            !matches!(
                character,
                '"' | '\\' | '\u{7F}'..='\u{9F}' | '\u{2028}' | '\u{2029}'
            ) && !matches!(character, '\u{FFFE}' | '\u{FFFF}')
        })
        .take(200_000)
        .collect();
    let document = format!("\"\t{characters}\\ud83d\\ude00\"");
    assert!(load_yaml(document.as_bytes()) == Ok(string(&format!("\t{characters}\u{1F600}"))));
}

#[test]
fn mappings_keep_order_and_types() {
    let value = load_yaml(b"z: 1\na: [1.5, true, null, '1']\nm: {}\n").unwrap();
    let Value::Mapping(mapping) = value else {
        panic!("the document is a mapping");
    };
    let keys: Vec<_> = mapping
        .entries()
        .iter()
        .map(|(key, _)| key.as_str())
        .collect();
    assert_eq!(keys, ["z", "a", "m"]);
    assert!(matches!(mapping.get("z"), Some(Value::Integer(one)) if one.to_i64() == Some(1)));
    let items = vec![
        Value::Float(1.5),
        Value::Bool(true),
        Value::Null,
        string("1"),
    ];
    assert!(mapping.get("a") == Some(&Value::Sequence(items)));
    assert!(matches!(mapping.get("m"), Some(Value::Mapping(empty)) if empty.entries().is_empty()));
    assert!(mapping.get("missing").is_none());
    assert_eq!(mapping.into_entries().len(), 3);
}

#[test]
fn surrogate_escapes_are_joined_or_refused() {
    for (raw, expected) in [
        (r#""\ud83d\udcdd""#, "\u{1F4DD}"),
        (r#""\\ud83d \uD83D\uDE00""#, "\\ud83d \u{1F600}"),
        (r"'\uD83d'", r"\uD83d"),
        (r"\ud83d", r"\ud83d"),
    ] {
        assert!(load_yaml(raw.as_bytes()) == Ok(string(expected)));
    }
    for raw in [r#""\ud83d""#, r#""\udcdd\ud83d""#, r#"{"\ud83d": 1}"#] {
        assert_eq!(failure(raw), Some(Error::Invalid));
    }
}

#[test]
fn refusals_name_their_reason() {
    for (raw, expected) in [
        ("a: \0", Error::Input),
        ("a: *b", Error::Unsupported),
        ("&a b", Error::Unsupported),
        ("!!str a", Error::Unsupported),
        (
            "%TAG !e! ta#xample.invalid,2000:\n---\na: 1\n",
            Error::Invalid,
        ),
        ("1: a", Error::Key),
        ("[a]: b", Error::Key),
        ("a: 1\n'a': 2", Error::DuplicateKey),
        ("a: 1\u{2028}a: 2", Error::DuplicateKey),
        ("a: .nan", Error::NotFinite),
        ("a: [", Error::Invalid),
    ] {
        assert_eq!(failure(raw), Some(expected));
    }
    assert_eq!(failure(b"a: \xff"), Some(Error::Invalid));
    // An encoded surrogate and an overlong form are not UTF-8.
    assert_eq!(failure(b"a: \xed\xa0\xbd"), Some(Error::Invalid));
    assert_eq!(failure(b"a: \xc0\xaf"), Some(Error::Invalid));
}

#[test]
fn limits_are_inclusive() {
    let nested = |depth| "[".repeat(depth) + &"]".repeat(depth);
    // Stream start and end, two brackets, and two tokens for each item.
    let tokens = |items| format!("[{}]", "1,".repeat(items));
    let scalar = |length| format!("'{}'", "a".repeat(length));
    let bytes = |length| format!("#{}", "a".repeat(length - 1));
    for (valid, invalid, expected) in [
        (nested(MAX_DEPTH), nested(MAX_DEPTH + 1), Error::Depth),
        (
            tokens(MAX_TOKENS / 2 - 2),
            tokens(MAX_TOKENS / 2 - 1),
            Error::Tokens,
        ),
        (scalar(MAX_SCALAR), scalar(MAX_SCALAR + 1), Error::Scalar),
        (bytes(MAX_BYTES), bytes(MAX_BYTES + 1), Error::Input),
    ] {
        assert_eq!(failure(valid), None);
        assert_eq!(failure(invalid), Some(expected));
    }
}

#[test]
fn diagnostics_omit_the_input() {
    let marker = "SYNTHETIC_CONFIGURATION_VALUE";
    let error = failure(format!("key: [{marker}")).unwrap();
    assert!(!format!("{error} {error:?}").contains(marker));
    let value = load_yaml(format!("key: {marker}").as_bytes());
    assert!(!format!("{value:?}").contains(marker));
}
