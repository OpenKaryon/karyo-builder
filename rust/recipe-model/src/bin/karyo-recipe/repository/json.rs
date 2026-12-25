// SPDX-License-Identifier: GPL-3.0-or-later
//! JSON data that keeps the order of its fields, unlike `serde_json::Value`.
//!
//! The manifest repeats the recipe and the records of the SDK in their own order. None of
//! them has fractions or integers beyond 64 bits, which are refused here instead of being
//! rounded. A repeated field is ambiguous and is refused as well.
use std::collections::HashSet;
use std::fmt;

use serde::de::{Deserialize, Deserializer, Error, MapAccess, SeqAccess, Visitor};
use serde::ser::{Serialize, Serializer};

pub(super) enum Json {
    Null,
    Bool(bool),
    Unsigned(u64),
    Signed(i64),
    Text(String),
    List(Vec<Json>),
    Fields(Vec<(String, Json)>),
}

impl<'de> Deserialize<'de> for Json {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        // The parser of serde_json limits the depth of this recursion.
        deserializer.deserialize_any(Reader)
    }
}

struct Reader;

impl<'de> Visitor<'de> for Reader {
    type Value = Json;

    fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str("JSON data without fractions")
    }

    fn visit_unit<E: Error>(self) -> Result<Json, E> {
        Ok(Json::Null)
    }

    fn visit_bool<E: Error>(self, value: bool) -> Result<Json, E> {
        Ok(Json::Bool(value))
    }

    fn visit_u64<E: Error>(self, value: u64) -> Result<Json, E> {
        Ok(Json::Unsigned(value))
    }

    fn visit_i64<E: Error>(self, value: i64) -> Result<Json, E> {
        Ok(Json::Signed(value))
    }

    fn visit_str<E: Error>(self, value: &str) -> Result<Json, E> {
        Ok(Json::Text(value.to_owned()))
    }

    fn visit_seq<A: SeqAccess<'de>>(self, mut access: A) -> Result<Json, A::Error> {
        let mut items = Vec::new();
        while let Some(item) = access.next_element()? {
            items.push(item);
        }
        Ok(Json::List(items))
    }

    fn visit_map<A: MapAccess<'de>>(self, mut access: A) -> Result<Json, A::Error> {
        let mut known = HashSet::new();
        let mut fields = Vec::new();
        while let Some((name, value)) = access.next_entry::<String, Json>()? {
            if !known.insert(name.clone()) {
                return Err(A::Error::custom("repeated field"));
            }
            fields.push((name, value));
        }
        Ok(Json::Fields(fields))
    }
}

impl Serialize for Json {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        match self {
            Self::Null => serializer.serialize_unit(),
            Self::Bool(value) => serializer.serialize_bool(*value),
            Self::Unsigned(value) => serializer.serialize_u64(*value),
            Self::Signed(value) => serializer.serialize_i64(*value),
            Self::Text(value) => serializer.serialize_str(value),
            Self::List(items) => serializer.collect_seq(items),
            Self::Fields(fields) => {
                serializer.collect_map(fields.iter().map(|(name, value)| (name, value)))
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn data_keeps_its_order_and_values() {
        for text in [
            "null",
            r#"{"z":[],"a":{},"m":[true,-1,18446744073709551615,{"b":null,"a":""}]}"#,
            r#"{"$serde_json::private::RawValue":"[","é":"\u0001\"\\"}"#,
        ] {
            let value: Json = serde_json::from_str(text).unwrap();
            assert_eq!(serde_json::to_string(&value).unwrap(), text);
        }
    }

    #[test]
    fn inexact_and_ambiguous_data_is_refused() {
        let deep = "[".repeat(100_000);
        for text in [
            "0.5",
            "1e3",
            "18446744073709551616",
            "NaN",
            r#"{"a":1,"a":1}"#,
            r#"[{"b":{"a":1,"a":2}}]"#,
            "[] []",
            "",
            &deep,
        ] {
            assert!(serde_json::from_str::<Json>(text).is_err(), "{text:.40}");
        }
    }
}
