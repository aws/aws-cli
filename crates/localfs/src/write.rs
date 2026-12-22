//! Writing, renaming, creating and deleting.
use crate::error::PolicyViolation;
use crate::fs::LocalFs;
use crate::path::realpath;
use crate::platform::{self, ExtraFlags};
use crate::policy::LinkAtWriteTarget;
use std::fs::{File, OpenOptions};
use std::io::{self, Write};
use std::path::{Path, PathBuf};
#[cfg(not(unix))]
use std::time::Duration;
use std::time::SystemTime;

/// How [`LocalFs::open_write`] opens a file. The default is
/// `File::create`: write, create, truncate, mode 0666 before the umask.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct WriteOptions {
    /// Also open for reading.
    pub read: bool,
    /// The creation mode; `None` is 0666, or 0600 with `secret`.
    pub mode: Option<u32>,
    /// Create the file 0600, and missing parents 0700, at creation time.
    pub secret: bool,
    /// Append (`O_APPEND`) instead of truncating.
    pub append: bool,
    /// Fail if anything, including a dangling link, is at the path
    /// (`O_CREAT|O_EXCL`).
    pub exclusive: bool,
    /// Truncate an existing file (`O_TRUNC`).
    pub truncate: bool,
    /// Create missing parent folders first.
    pub create_parents: bool,
    /// The mode for missing parents; `None` is 0777, or 0700 with `secret`.
    pub parent_mode: Option<u32>,
    /// Write a temp file beside the target and rename it over the target on
    /// [`Writer::commit`]. `None` defers to the policy's `atomic_writes`.
    /// Appending, exclusive and non-truncating writes are never atomic.
    pub atomic: Option<bool>,
    /// An atomic write keeps an existing target's mode.
    pub preserve_mode: bool,
    /// What a link at the path does; the policy can only tighten it. `None`
    /// is the policy's choice for in-place writes and `Replace` for atomic
    /// ones (rename semantics). Exclusive writes never follow a link.
    pub link_at_target: Option<LinkAtWriteTarget>,
}
impl Default for WriteOptions {
    fn default() -> Self {
        Self {
            read: false,
            mode: None,
            secret: false,
            append: false,
            exclusive: false,
            truncate: true,
            create_parents: false,
            parent_mode: None,
            atomic: None,
            preserve_mode: true,
            link_at_target: None,
        }
    }
}
impl WriteOptions {
    fn create_mode(&self) -> Option<u32> {
        self.mode.or(self.secret.then_some(0o600))
    }
}

/// An open write. In-place writes are done once written; an atomic write
/// replaces its target only on [`Writer::commit`], and dropping it
/// uncommitted removes the temp file and leaves the target untouched.
#[derive(Debug)]
pub struct Writer {
    file: File,
    atomic: Option<Pending>,
}
/// An atomic write's temp file, removed when dropped unless committed.
#[derive(Debug)]
struct Pending {
    temp: PathBuf,
    target: PathBuf,
    committed: bool,
}
impl Drop for Pending {
    fn drop(&mut self) {
        if !self.committed {
            let _ = std::fs::remove_file(&self.temp);
        }
    }
}
impl Writer {
    pub fn file(&self) -> &File {
        &self.file
    }
    pub fn file_mut(&mut self) -> &mut File {
        &mut self.file
    }
    pub fn is_atomic(&self) -> bool {
        self.atomic.is_some()
    }
    /// Commits the write: an atomic one is flushed, synced and renamed over
    /// its target; on failure the temp file is removed.
    ///
    /// # Errors
    /// The flush, sync or rename's.
    pub fn commit(mut self) -> io::Result<()> {
        let Some(mut pending) = self.atomic.take() else {
            return self.file.flush();
        };
        self.file.flush()?;
        self.file.sync_all()?;
        std::fs::rename(&pending.temp, &pending.target)?;
        pending.committed = true;
        Ok(())
    }
    /// The handle of an in-place write.
    pub(crate) fn into_file(self) -> File {
        self.file
    }
}
impl Write for Writer {
    fn write(&mut self, bytes: &[u8]) -> io::Result<usize> {
        self.file.write(bytes)
    }
    fn flush(&mut self) -> io::Result<()> {
        self.file.flush()
    }
}
impl LocalFs {
    /// Opens `path` for writing.
    ///
    /// With the default policy and options this is `File::create(path)`.
    /// The options map onto the `open(2)` combinations call sites use.
    ///
    /// # Errors
    /// The operating system's, or a refusal: read-only policy, a file the CLI
    /// ships, a path outside the roots, or a link the link mode refuses.
    pub fn open_write(&self, path: &Path, options: WriteOptions) -> io::Result<Writer> {
        self.check_change(path, "write to")?;
        let atomic = options
            .atomic
            .or(self.policy().atomic_writes())
            .unwrap_or(false)
            && !options.append
            && !options.exclusive
            && options.truncate;
        let requested = options
            .link_at_target
            .or(atomic.then_some(LinkAtWriteTarget::Replace));
        let link_mode = self.link_mode(requested);
        if atomic {
            let target = self.atomic_target(path, link_mode)?;
            self.create_parents_of(&target, &options)?;
            return self.open_atomic(target, &options);
        }
        if options.exclusive {
            self.refuse_link(path, link_mode)?;
        } else {
            self.prepare_target(path, link_mode)?;
        }
        self.create_parents_of(path, &options)?;
        let file = in_place_options(&options, link_mode).open(path)?;
        Ok(Writer { file, atomic: None })
    }
    /// A plain handle for an in-place write, for callers that own the write
    /// themselves (positional writes, writer threads).
    ///
    /// # Errors
    /// As [`LocalFs::open_write`].
    pub fn open_write_handle(&self, path: &Path, options: WriteOptions) -> io::Result<File> {
        let writer = self.open_write(
            path,
            WriteOptions {
                atomic: Some(false),
                ..options
            },
        )?;
        Ok(writer.into_file())
    }
    /// The site's link choice, tightened by the policy.
    pub(crate) fn link_mode(&self, requested: Option<LinkAtWriteTarget>) -> LinkAtWriteTarget {
        let policy = self.policy().link_at_write_target();
        requested.map_or(policy, |requested| requested.max(policy))
    }
    fn refuse_link(&self, path: &Path, mode: LinkAtWriteTarget) -> Result<(), PolicyViolation> {
        if mode == LinkAtWriteTarget::Refuse && self.is_link(path, crate::LinkTest::Symlink) {
            return Err(PolicyViolation::refused(format!(
                "Refusing to write to {}: it is a symbolic link.",
                path.display()
            )));
        }
        Ok(())
    }
    fn prepare_target(&self, path: &Path, mode: LinkAtWriteTarget) -> io::Result<()> {
        self.refuse_link(path, mode)?;
        if mode == LinkAtWriteTarget::Replace && self.is_link(path, crate::LinkTest::Symlink) {
            std::fs::remove_file(path)?;
        }
        Ok(())
    }
    /// The path the temp file is renamed over: the link itself for
    /// `Replace`, its target for `WriteThrough`.
    fn atomic_target(&self, path: &Path, mode: LinkAtWriteTarget) -> io::Result<PathBuf> {
        self.refuse_link(path, mode)?;
        if mode == LinkAtWriteTarget::WriteThrough && self.is_link(path, crate::LinkTest::Symlink) {
            return Ok(realpath(path));
        }
        Ok(path.to_path_buf())
    }
    fn create_parents_of(&self, path: &Path, options: &WriteOptions) -> io::Result<()> {
        if !options.create_parents {
            return Ok(());
        }
        match path
            .parent()
            .filter(|parent| !parent.as_os_str().is_empty())
        {
            Some(parent) => {
                let mode =
                    options
                        .parent_mode
                        .unwrap_or(if options.secret { 0o700 } else { 0o777 });
                self.create_dir_all(parent, mode)
            }
            None => Ok(()),
        }
    }
    fn open_atomic(&self, target: PathBuf, options: &WriteOptions) -> io::Result<Writer> {
        let (file, temp) = create_temp_beside(&target)?;
        let pending = Pending {
            temp,
            target,
            committed: false,
        };
        let mode = final_mode(&pending.target, options);
        set_mode(&pending.temp, mode)?;
        Ok(Writer {
            file,
            atomic: Some(pending),
        })
    }

    /// Renames `src` over `dst` (`os.replace` semantics: a link at `dst` is
    /// replaced itself), unless the site asks `WriteThrough` (rename over the
    /// link's target) or the policy refuses links at write targets.
    ///
    /// # Errors
    /// The operating system's, or a refusal.
    pub fn rename(
        &self,
        src: &Path,
        dst: &Path,
        link_at_target: Option<LinkAtWriteTarget>,
    ) -> io::Result<()> {
        self.check_change(dst, "write to")?;
        let mode = self.link_mode(Some(link_at_target.unwrap_or(LinkAtWriteTarget::Replace)));
        let target = self.atomic_target(dst, mode)?;
        std::fs::rename(src, target)
    }
    /// Deletes one file (`std::fs::remove_file`). A link is removed itself.
    ///
    /// # Errors
    /// The operating system's, or a refusal.
    pub fn remove(&self, path: &Path) -> io::Result<()> {
        self.check_change(path, "delete")?;
        std::fs::remove_file(path)
    }
    /// Creates one folder (`std::fs::create_dir`).
    ///
    /// # Errors
    /// The operating system's, or a refusal.
    pub fn create_dir(&self, path: &Path) -> io::Result<()> {
        self.check_change(path, "create")?;
        std::fs::create_dir(path)
    }
    /// Creates a folder and its missing parents with `mode` (before the
    /// umask; ignored where modes do not exist).
    ///
    /// # Errors
    /// The operating system's, or a refusal.
    pub fn create_dir_all(&self, path: &Path, mode: u32) -> io::Result<()> {
        self.check_change(path, "create")?;
        let mut builder = std::fs::DirBuilder::new();
        builder.recursive(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::DirBuilderExt;
            builder.mode(mode);
        }
        #[cfg(not(unix))]
        let _ = mode;
        builder.create(path)
    }
    /// Sets the access and modification times to `seconds` past the epoch,
    /// following links, as `os.utime(path, (t, t))` does.
    ///
    /// # Errors
    /// The operating system's, or a refusal.
    pub fn set_times(&self, path: &Path, seconds: i64) -> io::Result<()> {
        self.check_change(path, "change")?;
        platform::set_times(path, seconds)
    }
    /// Sets `path`'s permission bits.
    ///
    /// # Errors
    /// The operating system's, or a refusal.
    pub fn set_mode(&self, path: &Path, mode: u32) -> io::Result<()> {
        self.check_change(path, "change")?;
        set_mode(path, mode)
    }
}

fn in_place_options(options: &WriteOptions, link_mode: LinkAtWriteTarget) -> OpenOptions {
    let mut open = OpenOptions::new();
    open.read(options.read).write(true);
    if options.append {
        open.append(true).create(true);
    } else if options.exclusive {
        open.create_new(true);
    } else {
        open.create(true).truncate(options.truncate);
    }
    #[cfg(unix)]
    if let Some(mode) = options.create_mode() {
        use std::os::unix::fs::OpenOptionsExt;
        open.mode(mode);
    }
    ExtraFlags {
        no_follow: link_mode != LinkAtWriteTarget::WriteThrough && !options.exclusive,
        ..ExtraFlags::default()
    }
    .apply(&mut open);
    open
}

/// Creates a new temp file beside `target`, named `.<name>.<random>.tmp`,
/// mode 0600.
fn create_temp_beside(target: &Path) -> io::Result<(File, PathBuf)> {
    let directory = match target.parent() {
        Some(parent) if !parent.as_os_str().is_empty() => parent,
        _ => Path::new("."),
    };
    let name = target.file_name().unwrap_or_default().to_string_lossy();
    let mut last = io::Error::from(io::ErrorKind::AlreadyExists);
    for attempt in 0..100u32 {
        let temp = directory.join(format!(".{name}.{}.tmp", unique_suffix(attempt)));
        let mut open = OpenOptions::new();
        open.write(true).create_new(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            open.mode(0o600);
        }
        match open.open(&temp) {
            Ok(file) => return Ok((file, temp)),
            Err(error) if error.kind() == io::ErrorKind::AlreadyExists => last = error,
            Err(error) => return Err(error),
        }
    }
    Err(last)
}

pub(crate) fn unique_suffix(attempt: u32) -> String {
    use std::hash::{BuildHasher, Hasher};
    let mut hasher = std::collections::hash_map::RandomState::new().build_hasher();
    hasher.write_u32(attempt);
    hasher.write_u32(std::process::id());
    let nanos = SystemTime::now()
        .duration_since(SystemTime::UNIX_EPOCH)
        .map_or(0, |elapsed| elapsed.as_nanos());
    hasher.write_u128(nanos);
    format!("{:016x}", hasher.finish())
}

/// The mode an atomic write's file ends with: the explicit mode, else the
/// existing target's (not a link's), else 0666 less the umask.
fn final_mode(target: &Path, options: &WriteOptions) -> u32 {
    if let Some(mode) = options.create_mode() {
        return mode;
    }
    if options.preserve_mode
        && let Ok(metadata) = std::fs::symlink_metadata(target)
        && !metadata.is_symlink()
    {
        return permission_bits(&metadata);
    }
    0o666 & !umask()
}

#[cfg(unix)]
fn permission_bits(metadata: &std::fs::Metadata) -> u32 {
    use std::os::unix::fs::PermissionsExt;
    metadata.permissions().mode() & 0o7777
}
#[cfg(not(unix))]
fn permission_bits(metadata: &std::fs::Metadata) -> u32 {
    if metadata.permissions().readonly() {
        0o444
    } else {
        0o666
    }
}
#[cfg(unix)]
fn umask() -> u32 {
    platform::umask()
}
#[cfg(not(unix))]
fn umask() -> u32 {
    0
}

fn set_mode(path: &Path, mode: u32) -> io::Result<()> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(path, std::fs::Permissions::from_mode(mode))
    }
    #[cfg(not(unix))]
    {
        let mut permissions = std::fs::metadata(path)?.permissions();
        permissions.set_readonly(mode & 0o222 == 0);
        std::fs::set_permissions(path, permissions)
    }
}

/// `seconds` past the epoch, before it when negative.
#[cfg(not(unix))]
pub(crate) fn timestamp(seconds: i64) -> SystemTime {
    if seconds < 0 {
        SystemTime::UNIX_EPOCH - Duration::from_secs(seconds.unsigned_abs())
    } else {
        SystemTime::UNIX_EPOCH + Duration::from_secs(seconds.unsigned_abs())
    }
}

#[cfg(test)]
mod tests;
