//! Exclusive advisory locks on a lock file.
use crate::fs::LocalFs;
use crate::platform;
use crate::write::WriteOptions;
use std::fs::File;
use std::io;
use std::path::Path;
use std::time::{Duration, Instant};

/// How [`LocalFs::lock`] waits for and creates its lock file.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct LockOptions {
    /// Give up after this long with `TimedOut`; `None` waits for ever.
    pub timeout: Option<Duration>,
    pub poll_interval: Duration,
    pub create_parents: bool,
    /// The lock file's creation mode.
    pub mode: u32,
}
impl Default for LockOptions {
    fn default() -> Self {
        Self {
            timeout: None,
            poll_interval: Duration::from_millis(50),
            create_parents: false,
            mode: 0o600,
        }
    }
}

/// A held lock, released when dropped. Not reentrant, and processes that do
/// not take the lock are not blocked.
#[derive(Debug)]
pub struct FileLock {
    _file: File,
}

impl LocalFs {
    /// Holds an exclusive advisory lock on `path` until the guard drops.
    ///
    /// The lock file is created if missing (`mode`) and opened without
    /// truncating it. The lock is polled, so a stuck holder cannot block for
    /// ever when a timeout is set.
    ///
    /// # Errors
    /// `TimedOut`, the open's, or a refusal.
    pub fn lock(&self, path: &Path, options: LockOptions) -> io::Result<FileLock> {
        let write = WriteOptions {
            read: true,
            mode: Some(options.mode),
            truncate: false,
            create_parents: options.create_parents,
            atomic: Some(false),
            ..WriteOptions::default()
        };
        let file = self.open_write_handle(path, write)?;
        let deadline = options.timeout.map(|timeout| Instant::now() + timeout);
        while !platform::try_lock(&file)? {
            if deadline.is_some_and(|deadline| Instant::now() >= deadline) {
                return Err(io::Error::new(
                    io::ErrorKind::TimedOut,
                    format!("timed out waiting for {}", path.display()),
                ));
            }
            std::thread::sleep(options.poll_interval);
        }
        Ok(FileLock { _file: file })
    }
}

#[cfg(test)]
mod tests;
