//! The operating-system calls the layer makes beyond `std::fs`.
use crate::fs::LinkTest;
use std::fs::{File, OpenOptions};
use std::io;
use std::path::Path;

/// Whether `path` is a link as `test` counts them; a path that cannot be
/// examined is none.
pub(crate) fn is_link(path: &Path, test: LinkTest) -> bool {
    #[cfg(windows)]
    {
        windows::is_link(path, test)
    }
    #[cfg(not(windows))]
    {
        let _ = test;
        std::fs::symlink_metadata(path).is_ok_and(|metadata| metadata.is_symlink())
    }
}

/// Adds the flags an open asks for beyond `std::fs::OpenOptions`.
#[derive(Debug, Clone, Copy, Default)]
pub(crate) struct ExtraFlags {
    pub no_follow: bool,
    pub non_blocking: bool,
    pub no_ctty: bool,
}
impl ExtraFlags {
    pub(crate) fn apply(self, options: &mut OpenOptions) {
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            let mut flags = 0;
            if self.no_follow {
                flags |= libc::O_NOFOLLOW;
            }
            if self.non_blocking {
                flags |= libc::O_NONBLOCK;
            }
            if self.no_ctty {
                flags |= libc::O_NOCTTY;
            }
            if flags != 0 {
                options.custom_flags(flags);
            }
        }
        #[cfg(not(unix))]
        {
            let _ = (self.no_follow, self.non_blocking, self.no_ctty, options);
        }
    }
}

/// Whether `error` is the open's refusal of a link under `O_NOFOLLOW`.
pub(crate) fn is_no_follow_refusal(error: &io::Error) -> bool {
    #[cfg(unix)]
    {
        error.raw_os_error() == Some(libc::ELOOP)
    }
    #[cfg(not(unix))]
    {
        let _ = error;
        false
    }
}

/// Puts a descriptor opened non-blocking back into blocking mode.
pub(crate) fn set_blocking(file: &File) -> io::Result<()> {
    #[cfg(unix)]
    {
        use std::os::fd::AsRawFd;
        let fd = file.as_raw_fd();
        // SAFETY: `fd` is a descriptor `file` keeps open for the call.
        let flags = unsafe { libc::fcntl(fd, libc::F_GETFL) };
        if flags < 0 {
            return Err(io::Error::last_os_error());
        }
        // SAFETY: as above; only the status flags change.
        if unsafe { libc::fcntl(fd, libc::F_SETFL, flags & !libc::O_NONBLOCK) } < 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(())
    }
    #[cfg(not(unix))]
    {
        let _ = file;
        Ok(())
    }
}

/// Whether `metadata` describes a FIFO, socket or device.
pub(crate) fn is_special(metadata: &std::fs::Metadata) -> bool {
    !metadata.is_file() && !metadata.is_dir() && !metadata.is_symlink()
}

/// Sets the access and modification times of `path` to `seconds` past the
/// epoch, by path, following links (`os.utime(path, (t, t))`). Retries an
/// interrupted call.
#[cfg(unix)]
pub(crate) fn set_times(path: &Path, seconds: i64) -> io::Result<()> {
    use std::os::unix::ffi::OsStrExt;
    let path = std::ffi::CString::new(path.as_os_str().as_bytes())
        .map_err(|_| io::Error::from(io::ErrorKind::InvalidInput))?;
    let time = libc::timespec {
        tv_sec: seconds as _,
        tv_nsec: 0,
    };
    let times = [time, time];
    for _ in 0..u16::MAX {
        // SAFETY: the path is NUL-terminated and both timespecs outlive the call.
        if unsafe { libc::utimensat(libc::AT_FDCWD, path.as_ptr(), times.as_ptr(), 0) } == 0 {
            return Ok(());
        }
        let error = io::Error::last_os_error();
        if error.raw_os_error() != Some(libc::EINTR) {
            return Err(error);
        }
    }
    Err(io::ErrorKind::Interrupted.into())
}

/// Sets both times through a handle opened for writing, which grants the
/// right to set them.
#[cfg(not(unix))]
pub(crate) fn set_times(path: &Path, seconds: i64) -> io::Result<()> {
    let timestamp = crate::write::timestamp(seconds);
    OpenOptions::new().write(true).open(path).and_then(|file| {
        file.set_times(
            std::fs::FileTimes::new()
                .set_accessed(timestamp)
                .set_modified(timestamp),
        )
    })
}

/// Takes the exclusive advisory lock on `file` without waiting.
pub(crate) fn try_lock(file: &File) -> io::Result<bool> {
    match file.try_lock() {
        Ok(()) => Ok(true),
        Err(std::fs::TryLockError::WouldBlock) => Ok(false),
        Err(std::fs::TryLockError::Error(error)) => Err(error),
    }
}

/// The process's file-creation mask.
#[cfg(unix)]
pub(crate) fn umask() -> u32 {
    // SAFETY: umask only swaps the process mask; it is restored at once.
    let mask = unsafe { libc::umask(0o022) };
    // SAFETY: as above.
    unsafe { libc::umask(mask) };
    mask as u32
}

#[cfg(windows)]
mod windows;
