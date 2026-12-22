//! Opening files for reading.
use crate::error::PolicyViolation;
use crate::fs::{LinkQuery, LocalFs};
use crate::platform::{self, ExtraFlags};
use std::fs::{File, OpenOptions};
use std::io::{self, Read};
use std::path::Path;

/// Whether a read follows a link at the path's last component.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub enum Follow<'a> {
    /// Follow when the policy follows links (`symlinks = follow`).
    #[default]
    Policy,
    /// Always follow: a file the customer named explicitly, such as a
    /// config file or CA bundle, rather than one a walk found.
    Always,
    /// Never follow.
    Never,
    /// Follow when a walk of this root keeps the link
    /// ([`LocalFs::link_decision`]), so a `within-root` walker can open the
    /// in-root links it kept.
    WithinWalk(&'a Path),
}

/// How [`LocalFs::open_read`] opens a file.
#[derive(Debug, Clone, Copy, Default)]
pub struct ReadOptions<'a> {
    pub follow: Follow<'a>,
    /// Open with `O_NONBLOCK`, so a FIFO without a writer cannot block the
    /// open, and leave the handle non-blocking.
    pub non_blocking: bool,
    /// Open with `O_NOCTTY`.
    pub no_ctty: bool,
}

impl LocalFs {
    /// Opens `path` for reading.
    ///
    /// With the default policy and options this is `File::open(path)`: the
    /// same call, the same error. A link the options refuse is detected by
    /// the open itself (`O_NOFOLLOW`) where the platform supports it. A
    /// special file is refused unless the policy allows them; the check is
    /// made on the open handle, opened non-blocking so a FIFO cannot block
    /// it. A folder opens as `File::open` opens one.
    ///
    /// # Errors
    /// The operating system's, or a refusal: a refused link, a special file,
    /// a path outside the roots.
    pub fn open_read(&self, path: &Path, options: ReadOptions<'_>) -> io::Result<File> {
        self.check_contained(path)?;
        let follow = self.read_follows(path, options.follow)?;
        if !follow && self.is_link(path, crate::LinkTest::Symlink) {
            return Err(link_refusal(path).into());
        }
        let checks_special = !self.policy().allow_special_files();
        let flags = ExtraFlags {
            no_follow: !follow,
            non_blocking: options.non_blocking || checks_special,
            no_ctty: options.no_ctty,
        };
        let mut open = OpenOptions::new();
        open.read(true);
        flags.apply(&mut open);
        let file = open.open(path).map_err(|error| {
            if !follow && platform::is_no_follow_refusal(&error) {
                link_refusal(path).into()
            } else {
                error
            }
        })?;
        if checks_special {
            refuse_special(&file, path)?;
            if !options.non_blocking {
                platform::set_blocking(&file)?;
            }
        }
        Ok(file)
    }
    fn read_follows(&self, path: &Path, follow: Follow<'_>) -> Result<bool, PolicyViolation> {
        Ok(match follow {
            Follow::Policy => self.policy().follows_links(),
            Follow::Always => true,
            Follow::Never => false,
            Follow::WithinWalk(root) => {
                !self.is_link(path, crate::LinkTest::Symlink)
                    || self
                        .link_decision(path, root, LinkQuery::default())?
                        .is_none()
            }
        })
    }
    /// Reads at most `limit + 1` bytes of `path`, so a caller can tell a
    /// file of exactly `limit` bytes from a larger one.
    ///
    /// # Errors
    /// As [`LocalFs::open_read`], or the read's.
    pub fn read_limited(
        &self,
        path: &Path,
        options: ReadOptions<'_>,
        limit: usize,
    ) -> io::Result<Vec<u8>> {
        let file = self.open_read(path, options)?;
        let mut bytes = Vec::new();
        file.take(limit as u64 + 1).read_to_end(&mut bytes)?;
        Ok(bytes)
    }
    /// `std::fs::read_to_string` through [`LocalFs::open_read`].
    ///
    /// # Errors
    /// As [`LocalFs::open_read`], or the read's, including invalid UTF-8.
    pub fn read_to_string(&self, path: &Path, options: ReadOptions<'_>) -> io::Result<String> {
        if options.follow == Follow::Always
            && !options.non_blocking
            && !options.no_ctty
            && self.policy().allow_special_files()
        {
            self.check_contained(path)?;
            return std::fs::read_to_string(path);
        }
        let mut text = String::new();
        self.open_read(path, options)?.read_to_string(&mut text)?;
        Ok(text)
    }
}

fn link_refusal(path: &Path) -> PolicyViolation {
    PolicyViolation::refused(format!("{} is a symbolic link.", path.display()))
}

fn refuse_special(file: &File, path: &Path) -> io::Result<()> {
    if platform::is_special(&file.metadata()?) {
        return Err(
            PolicyViolation::refused(format!("{} is not a regular file.", path.display())).into(),
        );
    }
    Ok(())
}

#[cfg(test)]
mod tests;
