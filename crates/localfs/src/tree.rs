//! Whole folders: deleting, temp folders, and swapping a folder's contents.
use crate::fs::{LinkTest, LocalFs};
use crate::walk::{SkipKind, SkipReport};
use std::io;
use std::path::{Path, PathBuf};

/// A private (0700) temp folder, deleted by [`TempDir::close`] or, ignoring
/// errors, when dropped.
#[derive(Debug)]
pub struct TempDir {
    path: PathBuf,
    open: bool,
}
impl TempDir {
    pub fn path(&self) -> &Path {
        &self.path
    }
    /// Deletes the folder, clearing read-only entries and retrying as
    /// `tempfile.TemporaryDirectory` does.
    ///
    /// # Errors
    /// A cleanup failure other than an entry that already vanished.
    pub fn close(mut self) -> io::Result<()> {
        self.open = false;
        remove_all(&self.path, true)
    }
}
impl Drop for TempDir {
    fn drop(&mut self) {
        if self.open {
            let _ = remove_all(&self.path, true);
        }
    }
}

/// A new folder beside a target, swapped in by [`DirSwap::commit`];
/// dropping it uncommitted deletes it and leaves the target untouched.
#[derive(Debug)]
pub struct DirSwap {
    new: PathBuf,
    target: PathBuf,
    parent: PathBuf,
    base: String,
    open: bool,
}
impl DirSwap {
    /// The new, empty folder to fill.
    pub fn path(&self) -> &Path {
        &self.new
    }
    /// Moves the old folder (if any) aside, renames the new one into place,
    /// then deletes the old one, or returns its path with `keep_old`. A
    /// reader can see the target missing for an instant, never half
    /// written. A link at the target is replaced, not followed.
    ///
    /// # Errors
    /// A rename's (the old folder is put back) or the old folder's deletion.
    pub fn commit(mut self, keep_old: bool) -> io::Result<Option<PathBuf>> {
        self.open = false;
        let old = self.move_old_aside()?;
        if let Err(error) = std::fs::rename(&self.new, &self.target) {
            if let Some(old) = &old {
                let _ = std::fs::rename(old, &self.target);
            }
            let _ = remove_all(&self.new, true);
            return Err(error);
        }
        match old {
            Some(old) if keep_old => Ok(Some(old)),
            Some(old) => remove_old(&old).map(|()| None),
            None => Ok(None),
        }
    }
    fn move_old_aside(&self) -> io::Result<Option<PathBuf>> {
        if std::fs::symlink_metadata(&self.target).is_err() {
            return Ok(None);
        }
        let old = create_unique_dir(&self.parent, &format!(".{}.old-", self.base))?;
        std::fs::remove_dir(&old)?;
        std::fs::rename(&self.target, &old).inspect_err(|_| {
            let _ = remove_all(&self.new, true);
        })?;
        Ok(Some(old))
    }
}
impl Drop for DirSwap {
    fn drop(&mut self) {
        if self.open {
            let _ = remove_all(&self.new, true);
        }
    }
}

impl LocalFs {
    /// Deletes a folder and everything in it. A link at `path` is removed as
    /// a link; links inside are removed, never followed, and recorded in
    /// `report` when given.
    ///
    /// # Errors
    /// The first failure unless `ignore_errors`, or a refusal.
    pub fn remove_tree(
        &self,
        path: &Path,
        report: Option<&mut SkipReport>,
        ignore_errors: bool,
    ) -> io::Result<()> {
        self.check_change(path, "delete")?;
        if self.is_link(path, LinkTest::Symlink) {
            return remove_link(path);
        }
        if let Some(report) = report {
            record_links(path, report);
        }
        match remove_all(path, false) {
            Err(_) if ignore_errors => Ok(()),
            result => result,
        }
    }
    /// Creates a private temp folder under the system's temp folder.
    ///
    /// # Errors
    /// The creation's.
    pub fn temp_dir(&self, prefix: &str) -> io::Result<TempDir> {
        let path = create_unique_dir(&std::env::temp_dir(), prefix)?;
        Ok(TempDir { path, open: true })
    }
    /// Starts replacing the folder at `path`: a new empty folder beside it.
    ///
    /// # Errors
    /// The new folder's creation, or a refusal.
    pub fn replace_dir(&self, path: &Path) -> io::Result<DirSwap> {
        self.check_change(path, "write to")?;
        let absolute = crate::path::absolute(path);
        let parent = absolute
            .parent()
            .map_or_else(|| PathBuf::from("/"), Path::to_path_buf);
        let base = absolute.file_name().map_or_else(
            || "dir".to_owned(),
            |name| name.to_string_lossy().into_owned(),
        );
        let new = create_unique_dir(&parent, &format!(".{base}.new-"))?;
        Ok(DirSwap {
            new,
            target: path.to_path_buf(),
            parent,
            base,
            open: true,
        })
    }
}

fn record_links(path: &Path, report: &mut SkipReport) {
    let mut pending = vec![path.to_path_buf()];
    while let Some(directory) = pending.pop() {
        let Ok(listing) = std::fs::read_dir(&directory) else {
            continue;
        };
        for entry in listing.flatten() {
            let full = entry.path();
            match entry.file_type() {
                Ok(kind) if kind.is_symlink() => {
                    report.add(&full, "symbolic link removed, not followed", SkipKind::Link);
                }
                Ok(kind) if kind.is_dir() => pending.push(full),
                _ => {}
            }
        }
    }
}

fn remove_old(old: &Path) -> io::Result<()> {
    match std::fs::symlink_metadata(old) {
        Ok(metadata) if metadata.is_dir() => remove_all(old, true),
        _ => std::fs::remove_file(old),
    }
}

/// `remove_dir_all`, which never follows links. With `clear_readonly`, a
/// permission failure makes the folders writable and retries once, and an
/// entry that vanished is no failure.
/// Removes the link at `path`, not its target.
fn remove_link(path: &Path) -> io::Result<()> {
    #[cfg(windows)]
    {
        use std::os::windows::fs::FileTypeExt;
        // A Windows folder link is a folder entry and needs `remove_dir`.
        if std::fs::symlink_metadata(path).is_ok_and(|meta| meta.file_type().is_symlink_dir()) {
            return std::fs::remove_dir(path);
        }
    }
    std::fs::remove_file(path)
}

fn remove_all(path: &Path, clear_readonly: bool) -> io::Result<()> {
    match std::fs::remove_dir_all(path) {
        Err(error) if clear_readonly && error.kind() == io::ErrorKind::NotFound => Ok(()),
        Err(error) if clear_readonly && error.kind() == io::ErrorKind::PermissionDenied => {
            make_writable(path);
            std::fs::remove_dir_all(path)
        }
        result => result,
    }
}

fn make_writable(path: &Path) {
    let mut pending = vec![path.to_path_buf()];
    while let Some(directory) = pending.pop() {
        let _ = set_owner_rwx(&directory);
        let Ok(listing) = std::fs::read_dir(&directory) else {
            continue;
        };
        for entry in listing.flatten() {
            if entry.file_type().is_ok_and(|kind| kind.is_dir()) {
                pending.push(entry.path());
            }
        }
    }
}

fn set_owner_rwx(path: &Path) -> io::Result<()> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o700))
    }
    #[cfg(not(unix))]
    {
        let mut permissions = std::fs::metadata(path)?.permissions();
        #[expect(
            clippy::permissions_set_readonly_false,
            reason = "Windows only: clears the read-only attribute"
        )]
        permissions.set_readonly(false);
        std::fs::set_permissions(path, permissions)
    }
}

/// Creates a new 0700 folder named `prefix` plus a random suffix in `parent`.
fn create_unique_dir(parent: &Path, prefix: &str) -> io::Result<PathBuf> {
    let mut last = io::Error::from(io::ErrorKind::AlreadyExists);
    for attempt in 0..100u32 {
        let path = parent.join(format!("{prefix}{}", crate::write::unique_suffix(attempt)));
        #[cfg_attr(not(unix), expect(unused_mut, reason = "only Unix sets a mode"))]
        let mut builder = std::fs::DirBuilder::new();
        #[cfg(unix)]
        {
            use std::os::unix::fs::DirBuilderExt;
            builder.mode(0o700);
        }
        match builder.create(&path) {
            Ok(()) => return Ok(path),
            Err(error) if error.kind() == io::ErrorKind::AlreadyExists => last = error,
            Err(error) => return Err(error),
        }
    }
    Err(last)
}

#[cfg(test)]
mod tests;
