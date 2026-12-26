//! Files in `aws-cli-data/overrides/` that replace payload entries, under the
//! names [`Entry`] gives them. Each replaces only the default: a configured
//! CA bundle still wins, as do the Python CLI's `AWS_DATA_PATH` and
//! `~/.aws/models`, which it searches first. Once `overrides/` exists,
//! anything in it that cannot be used is an error; a missing `overrides/`
//! replaces nothing.
use crate::Error;
use crate::files::{self, Problem};
use std::ffi::OsStr;
use std::fmt;
use std::path::{Path, PathBuf};

pub(crate) const DIRECTORY_NAME: &str = "overrides";
/// The CA bundle is a few hundred KiB and the endpoints a few MiB.
const FILE_BYTES_MAX: usize = 64 * 1024 * 1024;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Entry {
    CaBundle,
    /// Only the Python route reads them.
    Endpoints,
    Partitions,
}

impl Entry {
    const ALL: [Self; 3] = [Self::CaBundle, Self::Endpoints, Self::Partitions];

    const fn file_name(self) -> &'static str {
        match self {
            Self::CaBundle => "cacert.pem",
            Self::Endpoints => "endpoints.json",
            Self::Partitions => "partitions.json",
        }
    }

    pub const fn payload_name(self) -> &'static str {
        match self {
            Self::CaBundle => "awscli/botocore/cacert.pem",
            Self::Endpoints => "awscli/botocore/data/endpoints.json",
            Self::Partitions => "awscli/botocore/data/partitions.json",
        }
    }

    fn from_payload_name(name: &[u8]) -> Option<Self> {
        Self::ALL
            .into_iter()
            .find(|entry| entry.payload_name().as_bytes() == name)
    }

    fn from_file_name(name: &OsStr) -> Option<Self> {
        Self::ALL
            .into_iter()
            .find(|entry| OsStr::new(entry.file_name()) == name)
    }

    const fn is_json(self) -> bool {
        matches!(self, Self::Endpoints | Self::Partitions)
    }

    const fn index(self) -> usize {
        self as usize
    }

    pub(crate) fn file_names() -> String {
        Self::ALL.map(Self::file_name).join(", ")
    }
}

/// Read whole at load, so on the native route nothing reopens the path after
/// the checks.
#[derive(Clone, PartialEq, Eq)]
pub struct Replacement {
    path: PathBuf,
    contents: Box<[u8]>,
}

impl Replacement {
    pub fn path(&self) -> &Path {
        &self.path
    }

    pub fn contents(&self) -> &[u8] {
        &self.contents
    }
}

impl fmt::Debug for Replacement {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Replacement")
            .field("path", &self.path)
            .field("len", &self.contents.len())
            .finish()
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Overrides {
    entries: [Option<Replacement>; Entry::ALL.len()],
}

impl Overrides {
    pub const EMPTY: Self = Self {
        entries: [None, None, None],
    };

    pub fn get(&self, entry: Entry) -> Option<&Replacement> {
        self.entries.get(entry.index())?.as_ref()
    }

    pub fn find(&self, name: &[u8]) -> Option<&Replacement> {
        self.get(Entry::from_payload_name(name)?)
    }

    pub fn iter(&self) -> impl Iterator<Item = (Entry, &Replacement)> {
        Entry::ALL
            .into_iter()
            .filter_map(|entry| Some((entry, self.get(entry)?)))
    }

    pub(crate) fn load(data: &Path) -> Result<Self, Error> {
        let directory = data.join(DIRECTORY_NAME);
        let fs = localfs::invocation();
        match fs.symlink_metadata(&directory) {
            Ok(_) => {}
            Err(error) if files::is_absent(&error) => return Ok(Self::EMPTY),
            Err(error) => return Err(Error::new(directory, error)),
        }
        files::check_directory(&directory).map_err(|problem| Error::new(&directory, problem))?;
        let listing = fs
            .read_dir(&directory)
            .map_err(|error| Error::new(&directory, error))?;
        let mut overrides = Self::EMPTY;
        for item in listing {
            let item = item.map_err(|error| Error::new(&directory, error))?;
            let path = item.path();
            let entry = Entry::from_file_name(&item.file_name())
                .ok_or_else(|| Error::new(&path, Problem::UnknownFile))?;
            let contents = files::read_file(&path, FILE_BYTES_MAX)
                .and_then(|contents| {
                    if entry.is_json() {
                        files::check_json_object(files::utf8(&contents)?)?;
                    }
                    Ok(contents)
                })
                .map_err(|problem| Error::new(&path, problem))?;
            overrides.entries[entry.index()] = Some(Replacement {
                path,
                contents: contents.into_boxed_slice(),
            });
        }
        Ok(overrides)
    }
}

#[cfg(test)]
mod tests;
