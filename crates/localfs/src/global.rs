//! The invocation's file access, for code that has no seam to receive it.
use crate::fs::LocalFs;
use std::sync::OnceLock;

static INVOCATION: OnceLock<LocalFs> = OnceLock::new();
static DEFAULT: LocalFs = LocalFs::DEFAULT;

/// Sets the invocation's file access, once, before any command runs.
///
/// The binary installs the bootstrap policy here as soon as it has read the
/// environment. Code deep below a command (credential providers, install
/// data, system tables) reads it with [`invocation`], as Python's
/// `get_localfs(session)` reads the session component.
///
/// # Errors
/// The access was already set; the given one is handed back.
pub fn install(fs: LocalFs) -> Result<(), LocalFs> {
    INVOCATION.set(fs)
}

/// The invocation's file access, or the default policy when nothing was
/// installed (unit tests, and reads made before the environment is read).
pub fn invocation() -> &'static LocalFs {
    INVOCATION.get().unwrap_or(&DEFAULT)
}
