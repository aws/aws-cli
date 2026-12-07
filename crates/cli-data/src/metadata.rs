//! `metadata.json`, which the build writes, and `install.json`, which
//! installers and `aws update` write. A file that cannot be used is ignored
//! with a note.
use crate::files::{self, Problem};
use serde_json::{Map, Value};
use std::path::Path;

pub(crate) const METADATA_FILE_NAME: &str = "metadata.json";
pub(crate) const INSTALL_FILE_NAME: &str = "install.json";
pub const DEFAULT_DISTRIBUTION_SOURCE: &str = "other";
/// The files hold a few hundred bytes.
const FILE_BYTES_MAX: usize = 64 * 1024;
/// `metadata.json` names a component or two.
const USER_AGENT_METADATA_MAX: usize = 8;
const DISTRIBUTION_SOURCE_KEY: &str = "distribution_source";
const USER_AGENT_METADATA_KEY: &str = "user_agent_metadata";

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Metadata {
    distribution_source: Option<String>,
    user_agent_metadata: Vec<String>,
    install_json: Option<String>,
}

impl Metadata {
    pub const EMPTY: Self = Self {
        distribution_source: None,
        user_agent_metadata: Vec::new(),
        install_json: None,
    };

    /// `md/installer#<source>`: `install.json`'s `distribution_source`, else
    /// `metadata.json`'s, else [`DEFAULT_DISTRIBUTION_SOURCE`].
    pub fn distribution_source(&self) -> &str {
        self.distribution_source
            .as_deref()
            .unwrap_or(DEFAULT_DISTRIBUTION_SOURCE)
    }

    pub fn user_agent_metadata(&self) -> &[String] {
        &self.user_agent_metadata
    }

    pub fn install_json(&self) -> Option<&str> {
        self.install_json.as_deref()
    }

    pub(crate) fn load(directory: &Path, notes: &mut Vec<String>) -> Self {
        match files::check_directory(directory) {
            Ok(()) => {}
            Err(Problem::Io(error)) if files::is_absent(&error) => return Self::EMPTY,
            Err(problem) => {
                notes.push(ignored(directory, &problem));
                return Self::EMPTY;
            }
        }
        let built = read_object(&directory.join(METADATA_FILE_NAME), notes);
        let installed = read_object(&directory.join(INSTALL_FILE_NAME), notes);
        // Upstream returns a non-string source as it is; here it names none.
        let distribution_source = [&installed, &built]
            .into_iter()
            .flatten()
            .find_map(|(_, object)| object.get(DISTRIBUTION_SOURCE_KEY)?.as_str())
            .map(str::to_owned);
        let user_agent_metadata = built.as_ref().map_or_else(Vec::new, |(_, object)| {
            user_agent_metadata(directory, object, notes)
        });
        Self {
            distribution_source,
            user_agent_metadata,
            install_json: installed.map(|(text, _)| text),
        }
    }
}

fn read_object(path: &Path, notes: &mut Vec<String>) -> Option<(String, Map<String, Value>)> {
    let parsed = files::read_file(path, FILE_BYTES_MAX).and_then(|bytes| {
        let text = files::utf8(&bytes)?;
        let object = files::json_object(text)?;
        Ok((text.to_owned(), object))
    });
    match parsed {
        Ok(parsed) => Some(parsed),
        Err(Problem::Io(error)) if files::is_absent(&error) => None,
        Err(problem) => {
            notes.push(ignored(path, &problem));
            None
        }
    }
}

fn user_agent_metadata(
    directory: &Path,
    object: &Map<String, Value>,
    notes: &mut Vec<String>,
) -> Vec<String> {
    let Some(value) = object.get(USER_AGENT_METADATA_KEY) else {
        return Vec::new();
    };
    let names = value.as_array().and_then(|values| {
        if values.len() > USER_AGENT_METADATA_MAX {
            return None;
        }
        values
            .iter()
            .map(|value| value.as_str().filter(|name| !name.is_empty()))
            .map(|name| name.map(str::to_owned))
            .collect::<Option<Vec<_>>>()
    });
    names.unwrap_or_else(|| {
        let path = directory.join(METADATA_FILE_NAME);
        notes.push(format!(
            "ignored {USER_AGENT_METADATA_KEY} in {}: not a list of at most \
             {USER_AGENT_METADATA_MAX} nonempty strings",
            path.display()
        ));
        Vec::new()
    })
}

fn ignored(path: &Path, problem: &Problem) -> String {
    format!("ignored {}: {problem}", path.display())
}

#[cfg(test)]
mod tests;
