//! Shared local file-system access for the AWS CLI's native commands.
//!
//! Call sites use a [`LocalFs`] instead of calling `std::fs` directly, so
//! that file-access options such as `--no-follow-symlinks` mean the same
//! thing everywhere and a future sandbox has one place to apply its rules.
//!
//! - [`FileSystemPolicy`] says how links, write targets, special files,
//!   containment and atomic writes are handled. Its default reproduces what
//!   every call site did before the layer existed.
//! - [`LocalFs`] applies a policy: [`LocalFs::resolve`] for customer paths,
//!   [`LocalFs::open_read`] and [`LocalFs::open_write`] for files,
//!   [`LocalFs::traversal`] and [`LocalFs::walk`] for folders,
//!   [`LocalFs::for_native`] before a path reaches the CRT or a child.
//! - [`LocalFs::from_environment`] is the policy for code that runs before
//!   command options are parsed (config and credential files): the
//!   environment alone ([`SYMLINKS_ENV_VAR`]). The binary [`install`]s it,
//!   and code without a seam to receive it reads it with [`invocation`].
//!
//! Operations return [`std::io::Error`] unchanged from the operating
//! system, so call sites keep their exact error mapping; a policy refusal
//! is an `io::Error` carrying a [`PolicyViolation`] ([`violation`]).
mod error;
mod fs;
mod global;
mod lock;
mod native;
mod path;
mod platform;
mod policy;
mod read;
mod tree;
mod walk;
mod write;

#[cfg(test)]
mod testing;

pub use error::{PolicyViolation, ViolationKind, violation};
pub use fs::{LinkQuery, LinkTest, LocalFs, SymlinkArgs};
pub use global::{install, invocation};
pub use lock::{FileLock, LockOptions};
pub use native::NativeUse;
pub use path::{
    LocalPath, ResolveOptions, absolute, expand_user, expand_vars, is_within, normalize, realpath,
};
pub use policy::{
    Field, FileSystemPolicy, LinkAtWriteTarget, Overrides, PathKind, SYMLINKS_ENV_VAR,
    SkipReporting, SymlinkMode,
};
pub use read::{Follow, ReadOptions};
pub use tree::{DirSwap, TempDir};
pub use walk::{
    Entry, ListOptions, LoopDetection, SkipKind, SkipReport, Skipped, Traversal, TraversalOptions,
    Walk, fnmatch,
};
pub use write::{WriteOptions, Writer};
