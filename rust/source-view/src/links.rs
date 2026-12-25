// SPDX-License-Identifier: GPL-3.0-or-later
//! Symlink resolution within a view, using only the retained members.
use std::collections::{BTreeSet, HashMap, HashSet};
use std::iter;

use crate::error::Error;
use crate::interface::{Content, Request, Retained};

const MAX_FOLLOWED: usize = 40;

struct Links<'a> {
    request: &'a Request,
    targets: HashMap<&'a str, &'a str>,
    vanished: HashSet<&'a str>,
}

/// Refuses links that an exclusion breaks or that leave the view undeclared.
pub fn check(
    request: &Request,
    matched: &BTreeSet<String>,
    retained: &[Retained],
) -> Result<(), Error> {
    let links = Links {
        request,
        targets: symlinks(retained).collect(),
        vanished: vanished_directories(matched, retained),
    };
    // Archive order makes the first reported problem reproducible.
    symlinks(retained).try_for_each(|(name, _)| links.resolve(name))
}

impl Links<'_> {
    /// Follows one link component by component, including links on its way.
    fn resolve(&self, name: &str) -> Result<(), Error> {
        let refuse = |reason: &str| Err(Error::Rejected(format!("{reason}: {name}")));
        // Components wait in reverse order, so that the next one is popped.
        let mut pending: Vec<&str> = name.rsplit('/').collect();
        let mut resolved: Vec<&str> = Vec::new();
        let mut followed = 0;
        let mut outside = false;
        while let Some(part) = pending.pop() {
            match part {
                "" | "." => continue,
                ".." => {
                    if resolved.pop().is_some() {
                        continue;
                    }
                    if outside {
                        return Ok(());
                    }
                    return refuse("A retained symlink escapes the snapshot");
                }
                _ => resolved.push(part),
            }
            let current = resolved.join("/");
            if self.vanished.contains(current.as_str())
                || self.request.excluding(&current).is_some()
            {
                return refuse("A retained symlink targets an excluded directory");
            }
            let Some(target) = self.targets.get(current.as_str()).copied() else {
                continue;
            };
            followed += 1;
            if followed > MAX_FOLLOWED {
                return refuse("Retained symlink cycle/depth exceeded");
            }
            if self.request.is_external(&current, target) {
                if !pending.is_empty() {
                    return refuse("A retained symlink traverses an external symlink");
                }
                outside = true;
            }
            if target.starts_with('/') {
                if outside {
                    return Ok(());
                }
                return refuse("A retained symlink escapes the snapshot");
            }
            resolved.pop();
            pending.extend(target.rsplit('/'));
        }
        Ok(())
    }
}

fn symlinks(retained: &[Retained]) -> impl Iterator<Item = (&str, &str)> {
    retained.iter().filter_map(|member| match &member.content {
        Content::Symlink { target } => Some((member.path.as_str(), target.as_str())),
        _ => None,
    })
}

/// Snapshots omit directory entries. Dropping the last member of a directory
/// therefore also removes the target of any link to that directory.
fn vanished_directories<'a>(
    matched: &'a BTreeSet<String>,
    retained: &'a [Retained],
) -> HashSet<&'a str> {
    let mut vanished: HashSet<&str> = matched
        .iter()
        .flat_map(|directory| with_parents(directory).skip(1))
        .collect();
    for member in retained {
        if vanished.is_empty() {
            break;
        }
        for path in with_parents(&member.path) {
            vanished.remove(path);
        }
    }
    vanished
}

fn with_parents(path: &str) -> impl Iterator<Item = &str> {
    iter::successors(Some(path), |path| {
        path.rsplit_once('/').map(|(parent, _)| parent)
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::{json, Value};

    /// Checks a view whose entries are files or `link -> target` pairs.
    fn outcome(exclude: &str, external: Value, entries: &[&str]) -> String {
        let request = json!({"schema": 1, "exclude_directories": [exclude],
                             "external_symlinks": external});
        let request = Request::parse(request.to_string().as_bytes()).unwrap();
        let matched = BTreeSet::from([exclude.to_owned()]);
        let retained: Vec<_> = entries
            .iter()
            .map(|entry| {
                let (path, content) = match entry.split_once(" -> ") {
                    Some((path, target)) => {
                        let target = target.to_owned();
                        (path, Content::Symlink { target })
                    }
                    None => (*entry, Content::Directory),
                };
                Retained {
                    path: path.to_owned(),
                    mode: 0o644,
                    content,
                }
            })
            .collect();
        match check(&request, &matched, &retained) {
            Ok(()) => "accepted".to_owned(),
            Err(error) => error.to_string(),
        }
    }

    #[test]
    fn links_into_excluded_directories_are_refused() {
        let refused = "A retained symlink targets an excluded directory: headers";
        for current in ["v1", "./v2/../v1"] {
            let current = format!("versions/current -> {current}");
            let entries = [
                "headers -> versions/current/headers",
                &current,
                "versions/v2/api.h",
            ];
            assert_eq!(outcome("versions/v1", json!({}), &entries), refused);
            assert_eq!(outcome("versions/v3", json!({}), &entries), "accepted");
        }
    }

    #[test]
    fn a_directory_vanishes_with_its_last_member() {
        assert_eq!(
            outcome("version/headers", json!({}), &["current -> version"]),
            "A retained symlink targets an excluded directory: current"
        );
        let entries = ["current -> version", "version/keep"];
        assert_eq!(outcome("version/headers", json!({}), &entries), "accepted");
    }

    #[test]
    fn only_declared_links_leave_the_view() {
        for target in ["/usr/bin/tool", "../../sdk"] {
            let link = format!("tool -> {target}");
            let escapes = "A retained symlink escapes the snapshot: tool";
            assert_eq!(outcome("x", json!({}), &[&link]), escapes);
            assert_eq!(outcome("x", json!({"tool": "/other"}), &[&link]), escapes);
            let entries = ["alias -> tool", &link];
            assert_eq!(outcome("x", json!({"tool": target}), &entries), "accepted");
        }
        let entries = ["alias -> tool/bin", "tool -> /usr"];
        assert_eq!(
            outcome("x", json!({"tool": "/usr"}), &entries),
            "A retained symlink traverses an external symlink: alias"
        );
    }

    #[test]
    fn cycles_are_refused() {
        assert_eq!(
            outcome("x", json!({}), &["a -> b", "b -> a"]),
            "Retained symlink cycle/depth exceeded: a"
        );
    }
}
