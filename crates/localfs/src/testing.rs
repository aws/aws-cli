//! A scratch folder for the crate's tests.
use std::fs;
use std::io;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};

pub(crate) type TestResult = Result<(), Box<dyn std::error::Error>>;

static NEXT: AtomicUsize = AtomicUsize::new(0);

/// A fresh folder under the system temp folder, deleted when dropped.
#[derive(Debug)]
pub(crate) struct Scratch {
    root: PathBuf,
}
impl Scratch {
    pub(crate) fn new() -> io::Result<Self> {
        let root = std::env::temp_dir().join(format!(
            "localfs-test-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        ));
        fs::create_dir_all(&root)?;
        Ok(Self {
            root: fs::canonicalize(root)?,
        })
    }
    pub(crate) fn path(&self, relative: &str) -> PathBuf {
        self.root.join(relative)
    }
    pub(crate) fn root(&self) -> &Path {
        &self.root
    }
    pub(crate) fn file(&self, relative: &str, contents: &str) -> io::Result<PathBuf> {
        let path = self.path(relative);
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent)?;
        }
        fs::write(&path, contents)?;
        Ok(path)
    }
    pub(crate) fn dir(&self, relative: &str) -> io::Result<PathBuf> {
        let path = self.path(relative);
        fs::create_dir_all(&path)?;
        Ok(path)
    }
    pub(crate) fn link(&self, relative: &str, target: &Path) -> io::Result<PathBuf> {
        let path = self.path(relative);
        #[cfg(unix)]
        std::os::unix::fs::symlink(target, &path)?;
        #[cfg(windows)]
        if target.is_dir() {
            std::os::windows::fs::symlink_dir(target, &path)?;
        } else {
            std::os::windows::fs::symlink_file(target, &path)?;
        }
        Ok(path)
    }
}
impl Drop for Scratch {
    fn drop(&mut self) {
        make_writable(&self.root);
        let _ = fs::remove_dir_all(&self.root);
    }
}

fn make_writable(path: &Path) {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = fs::set_permissions(path, fs::Permissions::from_mode(0o700));
        if let Ok(listing) = fs::read_dir(path) {
            for entry in listing.flatten() {
                if entry.file_type().is_ok_and(|kind| kind.is_dir()) {
                    make_writable(&entry.path());
                }
            }
        }
    }
    #[cfg(not(unix))]
    let _ = path;
}
