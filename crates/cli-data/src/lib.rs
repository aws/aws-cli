//! The data an AWS CLI install keeps on disk beside its executable.
//!
//! The executable carries its Python payload, models, and CA bundle, so an
//! install only needs files for what differs between artifacts or installs
//! of the same executable. They live in `aws-cli-data/`, beside the
//! executable: on Unix beside its real path (every symlink resolved), on
//! Windows beside the path it was started from:
//!
//! ```text
//! <directory of the executable>/
//! ├── aws
//! └── aws-cli-data/
//!     ├── metadata.json      # written when the artifact is built
//!     ├── install.json       # written when it is installed or updated
//!     └── overrides/         # files that replace embedded payload entries
//!         ├── cacert.pem
//!         ├── endpoints.json
//!         └── partitions.json
//! ```
//!
//! The location follows from the executable alone: nothing here reads the
//! working directory, the home directory, or the environment.
#![forbid(unsafe_code)]

mod files;
mod metadata;
mod overrides;
#[cfg(test)]
mod testing;

pub use metadata::{DEFAULT_DISTRIBUTION_SOURCE, Metadata};
pub use overrides::{Entry, Overrides, Replacement};

use files::Problem;
use std::fmt;
use std::path::{Path, PathBuf};

pub(crate) const DIRECTORY_NAME: &str = "aws-cli-data";

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct InstallData {
    metadata: Metadata,
    overrides: Overrides,
    notes: Vec<String>,
}

impl InstallData {
    pub const EMPTY: Self = Self {
        metadata: Metadata::EMPTY,
        overrides: Overrides::EMPTY,
        notes: Vec::new(),
    };

    /// An executable whose path is unknown reads no data, with a note.
    ///
    /// # Errors
    /// As [`Self::load`].
    pub fn discover(reads_overrides: bool) -> Result<Self, Error> {
        let executable = std::env::current_exe();
        // Resolving on Windows gives the verbatim form, `\\?\C:\…`.
        #[cfg(unix)]
        let executable = executable.and_then(std::fs::canonicalize);
        match executable {
            Ok(executable) => Self::load(&executable, reads_overrides),
            Err(error) => Ok(Self {
                notes: vec![format!(
                    "{DIRECTORY_NAME} not read: the executable's path is unknown ({error})"
                )],
                ..Self::EMPTY
            }),
        }
    }

    /// # Errors
    /// The overrides directory exists but cannot be used, or it holds a
    /// replacement and `reads_overrides` is false.
    pub fn load(executable: &Path, reads_overrides: bool) -> Result<Self, Error> {
        let Some(parent) = executable.parent() else {
            return Ok(Self::EMPTY);
        };
        let directory = parent.join(DIRECTORY_NAME);
        let mut notes = Vec::new();
        let metadata = Metadata::load(&directory, &mut notes);
        let overrides = Overrides::load(&directory)?;
        if !reads_overrides && let Some((_, replacement)) = overrides.iter().next() {
            return Err(Error::new(replacement.path(), Problem::SystemBuild));
        }
        Ok(Self {
            metadata,
            overrides,
            notes,
        })
    }

    pub fn metadata(&self) -> &Metadata {
        &self.metadata
    }

    pub fn overrides(&self) -> &Overrides {
        &self.overrides
    }

    pub fn notes(&self) -> &[String] {
        &self.notes
    }
}

#[derive(Debug)]
pub struct Error {
    path: PathBuf,
    problem: Problem,
}

impl Error {
    fn new(path: impl Into<PathBuf>, problem: impl Into<Problem>) -> Self {
        Self {
            path: path.into(),
            problem: problem.into(),
        }
    }
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}: {}", self.path.display(), self.problem)
    }
}

impl std::error::Error for Error {}

#[cfg(test)]
mod tests;
