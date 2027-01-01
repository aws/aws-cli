//! The invocation's file access: a policy plus the primitives that apply it.
use crate::error::{PolicyViolation, ViolationKind};
use crate::path::{self, LocalPath, ResolveOptions, is_within, realpath};
use crate::policy::{FileSystemPolicy, Overrides, PathKind, SkipReporting, SymlinkMode};
use crate::walk::{SkipKind, SkipReport};
use std::ffi::{OsStr, OsString};
use std::fs::{Metadata, ReadDir};
use std::io::{self, Write};
use std::path::{Path, PathBuf};

/// File access for one CLI invocation: a policy plus local primitives.
///
/// Cheap to clone. With the default policy every operation makes the same
/// system calls, in the same order, as the standard-library call it
/// replaces, and returns the operating system's error unchanged; a policy
/// refusal is an [`io::Error`] carrying a [`PolicyViolation`].
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct LocalFs {
    policy: FileSystemPolicy,
}

/// Which redirects count as links.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub enum LinkTest {
    /// Symbolic links only (`os.path.islink`).
    #[default]
    Symlink,
    /// Symbolic links and, on Windows, junctions.
    Redirect,
}

/// The shared symlink options a command parsed.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct SymlinkArgs {
    /// `--follow-symlinks` (`Some(true)`), `--no-follow-symlinks`
    /// (`Some(false)`), or neither (`None`).
    pub follow: Option<bool>,
    /// `--symlinks MODE`, where the command has it.
    pub mode: Option<SymlinkMode>,
}

impl LocalFs {
    /// The default policy, as a constant.
    pub const DEFAULT: Self = Self {
        policy: FileSystemPolicy::DEFAULT,
    };
    pub fn new(policy: FileSystemPolicy) -> Self {
        Self { policy }
    }
    /// The bootstrap file access: [`FileSystemPolicy::from_environment`].
    ///
    /// # Errors
    /// The environment names no symlink mode.
    pub fn from_environment(
        var: impl Fn(&str) -> Option<OsString>,
    ) -> Result<Self, PolicyViolation> {
        FileSystemPolicy::from_environment(var).map(Self::new)
    }
    pub fn policy(&self) -> &FileSystemPolicy {
        &self.policy
    }
    /// A `LocalFs` whose policy has `overrides` applied.
    ///
    /// # Errors
    /// An override would loosen a locked field.
    pub fn with_policy(&self, overrides: Overrides) -> Result<Self, PolicyViolation> {
        self.policy.narrow(overrides).map(Self::new)
    }
    /// Applies a command's shared symlink options.
    ///
    /// `--symlinks MODE` wins; `--no-follow-symlinks` means `skip`;
    /// `--follow-symlinks` means `follow`; neither keeps the policy. With
    /// `report_explicit`, a mode other than `follow` switches silent skip
    /// reporting to warn.
    ///
    /// # Errors
    /// The option would loosen a locked symlink mode.
    pub fn with_command_args(
        &self,
        args: SymlinkArgs,
        report_explicit: bool,
    ) -> Result<Self, PolicyViolation> {
        let symlinks = args.mode.or(match args.follow {
            Some(false) => Some(SymlinkMode::Skip),
            Some(true) => Some(SymlinkMode::Follow),
            None => None,
        });
        let effective = symlinks.unwrap_or(SymlinkMode::Follow);
        let skip_reporting = (report_explicit
            && effective != SymlinkMode::Follow
            && self.policy.skip_reporting() == SkipReporting::Silent)
            .then_some(SkipReporting::Warn);
        self.with_policy(Overrides {
            symlinks,
            skip_reporting,
            ..Overrides::default()
        })
    }
    /// Writes `report` to `stream` unless skip reporting is silent.
    ///
    /// # Errors
    /// The stream's.
    pub fn emit(&self, report: &SkipReport, stream: &mut dyn Write) -> io::Result<()> {
        if report.is_empty() || self.policy.skip_reporting() == SkipReporting::Silent {
            return Ok(());
        }
        stream.write_all(report.summary().as_bytes())
    }

    /// Turns a customer-supplied value into a [`LocalPath`].
    ///
    /// The result is kept as spelled unless `normalize` is set; policy checks
    /// use its real path. Symbolic links are never resolved in it.
    ///
    /// # Errors
    /// A refusal (outside the roots, an output under a read-only policy), or
    /// `NotFound` when `must_exist` is set and an input is missing.
    pub fn resolve(&self, value: &OsStr, options: ResolveOptions<'_>) -> io::Result<LocalPath> {
        let mut text = value.to_os_string();
        if options.expand_user {
            text = path::expand_user(&text, std::env::var_os("HOME").as_deref());
        }
        if options.expand_vars {
            text = path::expand_vars(&text, &|name| std::env::var_os(name));
        }
        let mut resolved = PathBuf::from(text);
        if let Some(base) = options.base_dir.filter(|_| resolved.is_relative()) {
            resolved = base.join(resolved);
        }
        if options.normalize {
            resolved = path::absolute(&resolved);
        }
        self.check_contained(&resolved)?;
        if !options.kind.is_input() && self.policy.read_only() {
            return Err(read_only(&resolved, "write to").into());
        }
        if options.must_exist && options.kind.is_input() && !exists_as(&resolved, options.kind) {
            return Err(io::ErrorKind::NotFound.into());
        }
        Ok(LocalPath::new(value.to_os_string(), resolved, options.kind))
    }

    /// Refuses `path` when it escapes the policy's roots.
    ///
    /// # Errors
    /// [`ViolationKind::OutsideRoot`].
    pub fn check_contained(&self, path: &Path) -> Result<(), PolicyViolation> {
        let roots: Vec<&Path> = self
            .policy
            .allowed_roots()
            .iter()
            .map(PathBuf::as_path)
            .chain(self.policy.root())
            .collect();
        if roots.is_empty() {
            return Ok(());
        }
        let real = realpath(path);
        if roots.iter().any(|root| is_within(&real, &realpath(root))) || self.is_internal(path) {
            return Ok(());
        }
        Err(PolicyViolation::new(
            ViolationKind::OutsideRoot,
            format!(
                "{} is outside the folders this command may access.",
                path.display()
            ),
        ))
    }
    /// Whether `path` lies under one of the policy's internal roots (files
    /// the CLI ships), which are readable under any containment and never
    /// writable.
    pub fn is_internal(&self, path: &Path) -> bool {
        let roots = self.policy.internal_roots();
        if roots.is_empty() {
            return false;
        }
        let real = realpath(path);
        roots.iter().any(|root| is_within(&real, &realpath(root)))
    }
    /// Refuses a change to `path` under a read-only policy or inside an
    /// internal root; `verb` names the change in the message.
    ///
    /// # Errors
    /// [`ViolationKind::Refused`].
    pub fn check_writable(&self, path: &Path, verb: &str) -> Result<(), PolicyViolation> {
        if self.policy.read_only() {
            return Err(read_only(path, verb));
        }
        if self.is_internal(path) {
            return Err(PolicyViolation::refused(format!(
                "Cannot {verb} {}: it is a file the AWS CLI ships.",
                path.display()
            )));
        }
        Ok(())
    }
    /// The checks every change makes: writable, then contained.
    pub(crate) fn check_change(&self, path: &Path, verb: &str) -> io::Result<()> {
        self.check_writable(path, verb)?;
        self.check_contained(path)?;
        Ok(())
    }

    /// `std::fs::metadata`: follows links. Applies no policy.
    ///
    /// # Errors
    /// The operating system's.
    pub fn metadata(&self, path: &Path) -> io::Result<Metadata> {
        std::fs::metadata(path)
    }
    /// `std::fs::symlink_metadata`. Applies no policy.
    ///
    /// # Errors
    /// The operating system's.
    pub fn symlink_metadata(&self, path: &Path) -> io::Result<Metadata> {
        std::fs::symlink_metadata(path)
    }
    /// `Path::try_exists` with any failure read as absent, which is
    /// `os.path.exists`.
    pub fn exists(&self, path: &Path) -> bool {
        path.try_exists().unwrap_or(false)
    }
    /// Whether `path` is a folder once links are followed.
    pub fn is_dir(&self, path: &Path) -> bool {
        std::fs::metadata(path).is_ok_and(|metadata| metadata.is_dir())
    }
    /// Whether `path` is a regular file once links are followed.
    pub fn is_file(&self, path: &Path) -> bool {
        std::fs::metadata(path).is_ok_and(|metadata| metadata.is_file())
    }
    /// Whether `path` is a link as `test` counts them. A path that cannot be
    /// examined is none.
    pub fn is_link(&self, path: &Path, test: LinkTest) -> bool {
        crate::platform::is_link(path, test)
    }
    /// `std::fs::read_dir`, contained.
    ///
    /// # Errors
    /// The operating system's, or a containment refusal.
    pub fn read_dir(&self, path: &Path) -> io::Result<ReadDir> {
        self.check_contained(path)?;
        std::fs::read_dir(path)
    }

    /// Decides whether a walk of `root` keeps the link at `path`.
    ///
    /// `None` keeps it; non-links are always kept. With `current_dir` (the
    /// folder being listed), a link to that folder or one of its parents is a
    /// loop in every mode, so custom walkers never recurse until `ELOOP`.
    ///
    /// # Errors
    /// `error` mode met a link that escapes `root`, or a broken link.
    pub fn link_decision(
        &self,
        path: &Path,
        root: &Path,
        decision: LinkQuery<'_>,
    ) -> Result<Option<(String, SkipKind)>, PolicyViolation> {
        if !self.is_link(path, decision.test) {
            return Ok(None);
        }
        let mode = decision.mode.unwrap_or(self.policy.symlinks());
        if let Some(skip) = mode_decision(path, root, mode)? {
            return Ok(Some(skip));
        }
        let looped = decision.current_dir.is_some_and(|current| {
            self.is_dir(path) && is_within(&realpath(current), &realpath(path))
        });
        Ok(looped.then(|| ("symbolic link loop".to_owned(), SkipKind::Loop)))
    }
    /// The first link among `path` and its parents, stopping at `stop_at`.
    pub fn has_link_in_path(&self, path: &Path, stop_at: Option<&Path>) -> Option<PathBuf> {
        let path = path::absolute(path);
        let stop = stop_at.map(path::absolute);
        let mut current = Some(path.as_path());
        while let Some(candidate) = current {
            if self.is_link(candidate, LinkTest::Redirect) {
                return Some(candidate.to_path_buf());
            }
            if stop.as_deref() == Some(candidate) {
                return None;
            }
            current = candidate.parent();
        }
        None
    }
}

/// The link mode and test a [`LocalFs::link_decision`] applies.
#[derive(Debug, Clone, Copy, Default)]
pub struct LinkQuery<'a> {
    /// Overrides the policy's mode.
    pub mode: Option<SymlinkMode>,
    pub test: LinkTest,
    /// The folder being listed, for loop detection.
    pub current_dir: Option<&'a Path>,
}

fn mode_decision(
    path: &Path,
    root: &Path,
    mode: SymlinkMode,
) -> Result<Option<(String, SkipKind)>, PolicyViolation> {
    let skip = |reason: &str, kind| Ok(Some((reason.to_owned(), kind)));
    match mode {
        SymlinkMode::Follow => Ok(None),
        SymlinkMode::FollowFiles if std::fs::metadata(path).is_ok_and(|m| m.is_dir()) => {
            skip("symbolic link to a folder", SkipKind::Link)
        }
        SymlinkMode::FollowFiles => Ok(None),
        SymlinkMode::Skip => skip("symbolic link", SkipKind::Link),
        SymlinkMode::WithinRoot | SymlinkMode::Error => rooted_decision(path, root, mode),
    }
}

fn rooted_decision(
    path: &Path,
    root: &Path,
    mode: SymlinkMode,
) -> Result<Option<(String, SkipKind)>, PolicyViolation> {
    let target = realpath(path);
    let broken = !path.try_exists().unwrap_or(false);
    let inside = is_within(&target, &realpath(root));
    if mode == SymlinkMode::Error {
        if broken || !inside {
            return Err(PolicyViolation::refused(format!(
                "{} is a symbolic link to {}, which is outside {}.",
                path.display(),
                target.display(),
                root.display()
            )));
        }
        return Ok(None);
    }
    if broken {
        return Ok(Some(("broken symbolic link".into(), SkipKind::BrokenLink)));
    }
    if !inside {
        let reason = format!("symbolic link points outside {}", root.display());
        return Ok(Some((reason, SkipKind::OutsideRoot)));
    }
    Ok(None)
}

fn exists_as(path: &Path, kind: PathKind) -> bool {
    match kind {
        PathKind::InputFile => std::fs::metadata(path).is_ok_and(|m| m.is_file()),
        PathKind::InputDir => std::fs::metadata(path).is_ok_and(|m| m.is_dir()),
        _ => path.try_exists().unwrap_or(false),
    }
}

pub(crate) fn read_only(path: &Path, verb: &str) -> PolicyViolation {
    PolicyViolation::refused(format!(
        "Cannot {verb} {}: the file-system policy is read-only.",
        path.display()
    ))
}

#[cfg(test)]
mod tests;
