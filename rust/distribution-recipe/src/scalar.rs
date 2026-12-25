// SPDX-License-Identifier: GPL-3.0-or-later
//! Types of plain scalars, as the resolvers of the Python loader choose them.
use crate::error::Error;
use crate::value::{Integer, Value};
use crate::yaml::MAX_INTEGER_DIGITS;

pub fn resolve(text: String) -> Result<Value, Error> {
    match text.as_str() {
        "" | "~" | "null" | "Null" | "NULL" => return Ok(Value::Null),
        "true" => return Ok(Value::Bool(true)),
        "false" => return Ok(Value::Bool(false)),
        // PyYAML gives a plain merge key a tag that has no safe constructor.
        "<<" => return Err(Error::Invalid),
        ".nan" | ".NaN" | ".NAN" => return Err(Error::NotFinite),
        _ => {}
    }
    if matches!(
        text.strip_prefix(['-', '+']).unwrap_or(&text),
        ".inf" | ".Inf" | ".INF"
    ) {
        return Err(Error::NotFinite);
    }
    match number(&text) {
        None => Ok(Value::String(text)),
        Some(Number::Integer) => {
            if text.trim_start_matches('-').len() > MAX_INTEGER_DIGITS {
                return Err(Error::Integer);
            }
            Ok(Value::Integer(Integer::new(&text)))
        }
        Some(Number::Float) => match text.parse::<f64>() {
            Ok(float) if float.is_finite() => Ok(Value::Float(float)),
            _ => Err(Error::NotFinite),
        },
    }
}

enum Number {
    Integer,
    Float,
}

/// Recognizes exactly the numbers of the JSON grammar.
fn number(text: &str) -> Option<Number> {
    let (integer, rest) = digits(text.strip_prefix('-').unwrap_or(text));
    if integer.is_empty() || integer.len() > 1 && integer.starts_with('0') {
        return None;
    }
    if rest.is_empty() {
        return Some(Number::Integer);
    }
    let rest = match rest.strip_prefix('.') {
        None => rest,
        Some(fraction) => match digits(fraction) {
            ("", _) => return None,
            (_, rest) => rest,
        },
    };
    if !rest.is_empty() {
        let exponent = rest.strip_prefix(['e', 'E'])?;
        let exponent = exponent.strip_prefix(['-', '+']).unwrap_or(exponent);
        if !matches!(digits(exponent), (digits, "") if !digits.is_empty()) {
            return None;
        }
    }
    Some(Number::Float)
}

/// Splits leading ASCII digits from the rest.
fn digits(text: &str) -> (&str, &str) {
    let end = text
        .find(|character: char| !character.is_ascii_digit())
        .unwrap_or(text.len());
    text.split_at(end)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn numbers_follow_the_json_grammar() {
        for (text, expected) in [("0", "0"), ("-0", "0"), ("42", "42"), ("-7", "-7")] {
            assert!(resolve(text.to_owned()) == Ok(Value::Integer(Integer::new(expected))));
        }
        for text in ["0.5", "-0.0", "1e-07", "1E5", "1e+3", "-2.50e10", "0e0"] {
            let Ok(Value::Float(float)) = resolve(text.to_owned()) else {
                panic!("{text} is a float");
            };
            // The bits distinguish negative zero.
            assert_eq!(float.to_bits(), text.parse::<f64>().unwrap().to_bits());
        }
        for text in [
            "22:30", "0755", "-0755", "00.5", "0x1F", "1_000", "+1", ".5", "1.", "1e", "1.e1", "-",
            "--1", "1.2.3", "1e5x", "٣", "on", "True", "=", ".iNf", "+.nan",
        ] {
            assert!(resolve(text.to_owned()) == Ok(Value::String(text.to_owned())));
        }
    }

    #[test]
    fn values_without_a_json_form_are_refused() {
        for text in [
            ".nan",
            ".NaN",
            ".inf",
            "-.inf",
            "+.INF",
            "1e999",
            "-1.0e+999",
        ] {
            assert!(resolve(text.to_owned()) == Err(Error::NotFinite));
        }
        assert!(resolve("<<".to_owned()) == Err(Error::Invalid));
        assert!(resolve("-".to_owned() + &"9".repeat(MAX_INTEGER_DIGITS)).is_ok());
        assert!(resolve("9".repeat(MAX_INTEGER_DIGITS + 1)) == Err(Error::Integer));
    }
}
