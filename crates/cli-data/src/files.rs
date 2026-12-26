//! Reading the install's files and checking its directories.
use serde_json::{Map, Value};
use std::fmt;
use std::fs::{self, File};
use std::io::{self, Read};
use std::path::Path;

#[derive(Debug)]
pub(crate) enum Problem {
    Io(io::Error),
    NotDirectory,
    NotFile,
    TooLarge { max: usize },
    UnknownFile,
    SystemBuild,
    Malformed(String),
}

impl From<io::Error> for Problem {
    fn from(error: io::Error) -> Self {
        Self::Io(error)
    }
}

impl fmt::Display for Problem {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Io(error) => error.fmt(f),
            Self::NotDirectory => f.write_str("not a directory"),
            Self::NotFile => f.write_str("not a regular file"),
            Self::TooLarge { max } => write!(f, "larger than {max} bytes"),
            Self::UnknownFile => write!(
                f,
                "not a file the AWS CLI reads (expected one of {})",
                crate::Entry::file_names()
            ),
            Self::SystemBuild => f.write_str("a system build reads no overrides"),
            Self::Malformed(reason) => f.write_str(reason),
        }
    }
}

impl std::error::Error for Problem {}

/// `NotADirectory` counts too: a path below a file names nothing.
pub(crate) fn is_absent(error: &io::Error) -> bool {
    matches!(
        error.kind(),
        io::ErrorKind::NotFound | io::ErrorKind::NotADirectory
    )
}

pub(crate) fn check_directory(path: &Path) -> Result<(), Problem> {
    if !localfs::invocation().metadata(path)?.is_dir() {
        return Err(Problem::NotDirectory);
    }
    Ok(())
}

pub(crate) fn read_file(path: &Path, max: usize) -> Result<Vec<u8>, Problem> {
    // Windows cannot open a directory as a file, so a directory is told
    // apart by its path's metadata there.
    let fs = localfs::invocation();
    #[cfg(not(unix))]
    if !fs.metadata(path)?.is_file() {
        return Err(Problem::NotFile);
    }
    // Opens without waiting on a FIFO or a terminal. The CLI ships these
    // files, so a link is followed whatever the symlink mode.
    let options = localfs::ReadOptions {
        follow: localfs::Follow::Always,
        non_blocking: cfg!(unix),
        no_ctty: cfg!(unix),
    };
    let file = fs.open_read(path, options)?;
    let metadata = file.metadata()?;
    if !metadata.is_file() {
        return Err(Problem::NotFile);
    }
    read_bounded(file, &metadata, max)
}

/// A parse that skips a string does not check its UTF-8.
pub(crate) fn utf8(bytes: &[u8]) -> Result<&str, Problem> {
    std::str::from_utf8(bytes).map_err(|_| Problem::Malformed("not UTF-8 text".into()))
}

pub(crate) fn json_object(text: &str) -> Result<Map<String, Value>, Problem> {
    match serde_json::from_str(text) {
        Ok(Value::Object(object)) => Ok(object),
        Ok(_) => Err(not_an_object()),
        Err(error) => Err(invalid_json(&error)),
    }
}

/// Parses without building the values, which for megabytes of endpoints
/// takes a fraction of the time.
pub(crate) fn check_json_object(text: &str) -> Result<(), Problem> {
    use serde::de::IgnoredAny;
    match serde_json::from_str::<std::collections::BTreeMap<String, IgnoredAny>>(text) {
        Ok(_) => Ok(()),
        // Every key is a string and any value is accepted, so the only
        // data error is a document that is not an object.
        Err(error) if error.classify() == serde_json::error::Category::Data => Err(not_an_object()),
        Err(error) => Err(invalid_json(&error)),
    }
}

fn not_an_object() -> Problem {
    Problem::Malformed("not a JSON object".into())
}

fn invalid_json(error: &serde_json::Error) -> Problem {
    Problem::Malformed(format!("invalid JSON: {error}"))
}

fn read_bounded(file: File, metadata: &fs::Metadata, max: usize) -> Result<Vec<u8>, Problem> {
    let too_large = || Problem::TooLarge { max };
    let declared = usize::try_from(metadata.len()).map_err(|_| too_large())?;
    if declared > max {
        return Err(too_large());
    }
    let mut contents = Vec::new();
    contents
        .try_reserve_exact(declared)
        .map_err(|_| io::Error::from(io::ErrorKind::OutOfMemory))?;
    // A file that grows after it was measured is read to one byte past the
    // bound, which tells it apart from one that holds exactly `max`.
    let limit = u64::try_from(max).map_or(u64::MAX, |max| max.saturating_add(1));
    file.take(limit).read_to_end(&mut contents)?;
    if contents.len() > max {
        return Err(too_large());
    }
    Ok(contents)
}

#[cfg(test)]
mod tests;
