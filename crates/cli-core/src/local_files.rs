//! The bootstrap file access and the seams it backs: the shared config and
//! credentials files (`awscli_config::Fs`) and `file://` parameter files
//! (`awscli_argparse::unpack::Paramfiles`).
//!
//! These reads run before command options are parsed, so only the
//! environment shapes their policy. The paths are files the customer named
//! (`AWS_CONFIG_FILE`, `file://...`), so a link at the path is followed
//! whatever the folder symlink mode: the mode is about what a walk meets.
#![forbid(unsafe_code)]
use crate::EnvMap;
use awscli_argparse::unpack::{FileKind as ParamKind, Paramfiles};
use awscli_config::{FileKind, Metadata, ReadError};
use localfs::{Follow, LocalFs, PolicyViolation, ReadOptions};
use std::path::Path;

/// The bootstrap file access: the environment's policy alone.
///
/// # Errors
/// `AWS_CLI_FILE_SYMLINKS` names no symlink mode.
pub fn bootstrap(env: &impl EnvMap) -> Result<LocalFs, PolicyViolation> {
    LocalFs::from_environment(|name| env.var_os(name).map(ToOwned::to_owned))
}

/// A named file's read: followed, blocking, as `File::open` opens it.
pub const NAMED: ReadOptions<'static> = ReadOptions {
    follow: Follow::Always,
    non_blocking: false,
    no_ctty: false,
};

/// Shared config and credentials file reads through a [`LocalFs`].
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct ConfigFiles(pub LocalFs);
impl awscli_config::Fs for ConfigFiles {
    type Handle = std::fs::File;
    fn metadata(&self, path: &Path) -> Result<Metadata, ReadError> {
        self.0
            .metadata(path)
            .map(|metadata| Metadata {
                kind: if metadata.is_file() {
                    FileKind::Regular
                } else if metadata.is_dir() {
                    FileKind::Directory
                } else {
                    FileKind::Other
                },
                len: metadata.len(),
            })
            .map_err(Into::into)
    }
    fn open(&self, path: &Path) -> Result<Self::Handle, ReadError> {
        self.0.open_read(path, NAMED).map_err(Into::into)
    }
}

/// `file://` and `fileb://` parameter reads through a [`LocalFs`].
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct ParamFiles(pub LocalFs);
impl Paramfiles for ParamFiles {
    fn kind(&self, path: &Path) -> std::io::Result<ParamKind> {
        let metadata = self.0.metadata(path)?;
        Ok(if metadata.is_file() {
            ParamKind::File
        } else if metadata.is_dir() {
            ParamKind::Directory
        } else {
            ParamKind::Stream
        })
    }
    fn read(&self, path: &Path, limit: usize) -> std::io::Result<Vec<u8>> {
        self.0.read_limited(path, NAMED, limit)
    }
}

#[cfg(test)]
mod tests;
