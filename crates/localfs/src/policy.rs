//! The file-system policy for one CLI invocation.
use crate::error::PolicyViolation;
use crate::path::{absolute, is_within};
use std::collections::BTreeSet;
use std::ffi::OsString;
use std::path::{Path, PathBuf};

/// The environment variable that sets the invocation-wide symlink mode.
///
/// An experiment knob standing in for a global flag or profile setting; the
/// bootstrap policy ([`FileSystemPolicy::from_environment`]) reads it.
pub const SYMLINKS_ENV_VAR: &str = "AWS_CLI_FILE_SYMLINKS";

/// What a folder walk does when it meets a symbolic link.
///
/// The order is the tightening order: each mode refuses at least what the
/// ones before it refuse.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub enum SymlinkMode {
    /// Follow every link.
    #[default]
    Follow,
    /// Follow links to files, never enter links to folders (`os.walk`'s
    /// default), for walks that never entered folder links.
    FollowFiles,
    /// Follow links that resolve inside the walk's root.
    WithinRoot,
    /// Leave every link out.
    Skip,
    /// Fail on a link that resolves outside the walk's root, or is broken.
    Error,
}
impl SymlinkMode {
    pub const ALL: [Self; 5] = [
        Self::Follow,
        Self::FollowFiles,
        Self::WithinRoot,
        Self::Skip,
        Self::Error,
    ];
    /// The value the command line and the environment spell.
    pub fn name(self) -> &'static str {
        match self {
            Self::Follow => "follow",
            Self::FollowFiles => "follow-files",
            Self::WithinRoot => "within-root",
            Self::Skip => "skip",
            Self::Error => "error",
        }
    }
    /// Parses a mode name.
    ///
    /// # Errors
    /// An unknown name, with the valid values.
    pub fn parse(value: &str) -> Result<Self, PolicyViolation> {
        Self::ALL
            .into_iter()
            .find(|mode| mode.name() == value)
            .ok_or_else(|| {
                let choices: Vec<_> = Self::ALL.iter().map(|mode| mode.name()).collect();
                PolicyViolation::refused(format!(
                    "Invalid symlink mode \"{value}\". Valid values: {}.",
                    choices.join(", ")
                ))
            })
    }
}

/// What a write does when its target path is a symbolic link.
///
/// The order is the tightening order.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub enum LinkAtWriteTarget {
    /// Open the path and let the kernel follow the link, as `open(2)` does.
    #[default]
    WriteThrough,
    /// Replace the link itself.
    Replace,
    /// Refuse the write.
    Refuse,
}
impl LinkAtWriteTarget {
    pub fn name(self) -> &'static str {
        match self {
            Self::WriteThrough => "write-through",
            Self::Replace => "replace",
            Self::Refuse => "refuse",
        }
    }
}

/// Whether the items a walk or delete left out are printed.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Hash)]
pub enum SkipReporting {
    #[default]
    Silent,
    Warn,
    Report,
}

/// What a customer-supplied path names.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum PathKind {
    InputFile,
    InputDir,
    InputAny,
    OutputFile,
    OutputDir,
}
impl PathKind {
    pub fn is_input(self) -> bool {
        matches!(self, Self::InputFile | Self::InputDir | Self::InputAny)
    }
}

/// A policy field, for locking.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub enum Field {
    Symlinks,
    LinkAtWriteTarget,
    Root,
    AllowSpecialFiles,
    AtomicWrites,
    SkipReporting,
    ReadOnly,
    AllowedRoots,
    InternalRoots,
}
impl Field {
    fn name(self) -> &'static str {
        match self {
            Self::Symlinks => "symlinks",
            Self::LinkAtWriteTarget => "link_at_write_target",
            Self::Root => "root",
            Self::AllowSpecialFiles => "allow_special_files",
            Self::AtomicWrites => "atomic_writes",
            Self::SkipReporting => "skip_reporting",
            Self::ReadOnly => "read_only",
            Self::AllowedRoots => "allowed_roots",
            Self::InternalRoots => "internal_roots",
        }
    }
}

/// How the CLI touches the local file system in one invocation.
///
/// Immutable: [`FileSystemPolicy::narrow`] returns a changed copy. The
/// default reproduces the CLI's historical behavior: follow every link,
/// write through links, no containment, special files allowed, and each
/// call site keeps its own atomic-write behavior.
///
/// `read_only` and `allowed_roots` are reserved for a future sandbox; no
/// command sets them today.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct FileSystemPolicy {
    symlinks: SymlinkMode,
    link_at_write_target: LinkAtWriteTarget,
    root: Option<PathBuf>,
    allow_special_files: AllowSpecial,
    atomic_writes: Option<bool>,
    skip_reporting: SkipReporting,
    read_only: bool,
    allowed_roots: Vec<PathBuf>,
    internal_roots: Vec<PathBuf>,
    locked: BTreeSet<Field>,
}

/// `allow_special_files`, whose default is true.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct AllowSpecial(bool);
impl Default for AllowSpecial {
    fn default() -> Self {
        Self(true)
    }
}

/// The fields [`FileSystemPolicy::narrow`] changes; `None` keeps a field.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Overrides {
    pub symlinks: Option<SymlinkMode>,
    pub link_at_write_target: Option<LinkAtWriteTarget>,
    /// `Some(None)` clears the root.
    pub root: Option<Option<PathBuf>>,
    pub allow_special_files: Option<bool>,
    /// `Some(None)` leaves the choice to each call site.
    pub atomic_writes: Option<Option<bool>>,
    pub skip_reporting: Option<SkipReporting>,
    pub read_only: Option<bool>,
    pub allowed_roots: Option<Vec<PathBuf>>,
    pub internal_roots: Option<Vec<PathBuf>>,
    /// Fields to lock in addition to those already locked. Locks are never
    /// removed.
    pub lock: Vec<Field>,
}

impl FileSystemPolicy {
    /// The default policy, as a constant.
    pub const DEFAULT: Self = Self {
        symlinks: SymlinkMode::Follow,
        link_at_write_target: LinkAtWriteTarget::WriteThrough,
        root: None,
        allow_special_files: AllowSpecial(true),
        atomic_writes: None,
        skip_reporting: SkipReporting::Silent,
        read_only: false,
        allowed_roots: Vec::new(),
        internal_roots: Vec::new(),
        locked: BTreeSet::new(),
    };
    /// The bootstrap policy: what the environment alone says.
    ///
    /// For code that runs before command options are parsed: config and
    /// credential loading, parameter files, installation data. Only
    /// [`SYMLINKS_ENV_VAR`] can change it.
    ///
    /// # Errors
    /// The variable names no mode.
    pub fn from_environment(
        var: impl Fn(&str) -> Option<OsString>,
    ) -> Result<Self, PolicyViolation> {
        let Some(value) = var(SYMLINKS_ENV_VAR).filter(|value| !value.is_empty()) else {
            return Ok(Self::default());
        };
        let mode = SymlinkMode::parse(&value.to_string_lossy())?;
        Ok(Self {
            symlinks: mode,
            ..Self::default()
        })
    }
    pub fn symlinks(&self) -> SymlinkMode {
        self.symlinks
    }
    pub fn link_at_write_target(&self) -> LinkAtWriteTarget {
        self.link_at_write_target
    }
    pub fn root(&self) -> Option<&Path> {
        self.root.as_deref()
    }
    pub fn allow_special_files(&self) -> bool {
        self.allow_special_files.0
    }
    pub fn atomic_writes(&self) -> Option<bool> {
        self.atomic_writes
    }
    pub fn skip_reporting(&self) -> SkipReporting {
        self.skip_reporting
    }
    pub fn read_only(&self) -> bool {
        self.read_only
    }
    pub fn allowed_roots(&self) -> &[PathBuf] {
        &self.allowed_roots
    }
    pub fn internal_roots(&self) -> &[PathBuf] {
        &self.internal_roots
    }
    pub fn is_locked(&self, field: Field) -> bool {
        self.locked.contains(&field)
    }
    pub fn follows_links(&self) -> bool {
        self.symlinks == SymlinkMode::Follow
    }

    /// A copy with `overrides` applied. Roots are made absolute.
    ///
    /// # Errors
    /// An override would loosen a locked field.
    pub fn narrow(&self, overrides: Overrides) -> Result<Self, PolicyViolation> {
        self.check_locks(&overrides)?;
        let mut next = self.clone();
        let Overrides {
            symlinks,
            link_at_write_target,
            root,
            allow_special_files,
            atomic_writes,
            skip_reporting,
            read_only,
            allowed_roots,
            internal_roots,
            lock,
        } = overrides;
        replace(&mut next.symlinks, symlinks);
        replace(&mut next.link_at_write_target, link_at_write_target);
        replace(&mut next.root, root.map(|root| root.map(|r| absolute(&r))));
        replace(
            &mut next.allow_special_files,
            allow_special_files.map(AllowSpecial),
        );
        replace(&mut next.atomic_writes, atomic_writes);
        replace(&mut next.skip_reporting, skip_reporting);
        replace(&mut next.read_only, read_only);
        replace(&mut next.allowed_roots, allowed_roots.map(absolute_all));
        replace(&mut next.internal_roots, internal_roots.map(absolute_all));
        next.locked.extend(lock);
        Ok(next)
    }

    fn check_locks(&self, overrides: &Overrides) -> Result<(), PolicyViolation> {
        let checks = [
            (
                Field::Symlinks,
                overrides.symlinks.map(|new| new >= self.symlinks),
            ),
            (
                Field::LinkAtWriteTarget,
                overrides
                    .link_at_write_target
                    .map(|new| new >= self.link_at_write_target),
            ),
            (
                Field::ReadOnly,
                overrides.read_only.map(|new| new || !self.read_only),
            ),
            (
                Field::AllowSpecialFiles,
                overrides
                    .allow_special_files
                    .map(|new| !new || !self.allow_special_files.0),
            ),
            (
                Field::Root,
                overrides.root.as_ref().map(|new| self.root_tightens(new)),
            ),
            (
                Field::AllowedRoots,
                overrides
                    .allowed_roots
                    .as_ref()
                    .map(|new| self.roots_tighten(new)),
            ),
            (
                Field::AtomicWrites,
                overrides.atomic_writes.map(|new| new == self.atomic_writes),
            ),
            (
                Field::SkipReporting,
                overrides
                    .skip_reporting
                    .map(|new| new == self.skip_reporting),
            ),
            (
                Field::InternalRoots,
                overrides
                    .internal_roots
                    .as_ref()
                    .map(|new| *new == self.internal_roots),
            ),
        ];
        for (field, tightens) in checks {
            if tightens == Some(false) && self.is_locked(field) {
                return Err(PolicyViolation::refused(format!(
                    "File-system policy field \"{}\" is fixed and cannot be loosened.",
                    field.name()
                )));
            }
        }
        Ok(())
    }

    fn root_tightens(&self, new: &Option<PathBuf>) -> bool {
        match (&self.root, new) {
            (None, _) => true,
            (Some(_), None) => false,
            (Some(current), Some(new)) => is_within(&absolute(new), current),
        }
    }

    fn roots_tighten(&self, new: &[PathBuf]) -> bool {
        if self.allowed_roots.is_empty() {
            return true;
        }
        !new.is_empty()
            && new.iter().all(|root| {
                let root = absolute(root);
                self.allowed_roots
                    .iter()
                    .any(|current| is_within(&root, current))
            })
    }
}

fn replace<T>(slot: &mut T, value: Option<T>) {
    if let Some(value) = value {
        *slot = value;
    }
}

fn absolute_all(roots: Vec<PathBuf>) -> Vec<PathBuf> {
    roots.iter().map(|root| absolute(root)).collect()
}

#[cfg(test)]
mod tests;
