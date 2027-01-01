//! Checks before a path is handed to native code or a child process.
use crate::error::{PolicyViolation, ViolationKind};
use crate::fs::{LinkQuery, LinkTest, LocalFs};
use crate::policy::LinkAtWriteTarget;
use std::path::Path;

/// What a native consumer does with the path it is handed.
#[derive(Debug, Clone, Copy, Default)]
pub struct NativeUse<'a> {
    /// The consumer writes the path (creates, truncates or replaces it).
    pub write: bool,
    /// The walk root the path was found under, for `within-root` decisions.
    pub root: Option<&'a Path>,
    /// The path was named explicitly (a CA bundle, a config file), so the
    /// folder symlink mode does not apply to it.
    pub named: bool,
    /// The consumer, for messages: "the CRT S3 client".
    pub consumer: Option<&'a str>,
}

impl LocalFs {
    /// Checks `path` before native code or a child process opens it.
    ///
    /// For consumers that only take a path (the CRT's `send_filepath` and
    /// `recv_filepath`, its CA bundle, a child process). Applies what can be
    /// checked on a path: containment, read-only, links and special files.
    /// The consumer opens the path later, so a race window remains. With
    /// the default policy it checks nothing and touches no file.
    ///
    /// # Errors
    /// [`ViolationKind::NotEnforceable`] when the policy refuses a link the
    /// consumer would follow, or another refusal.
    pub fn for_native<'p>(
        &self,
        path: &'p Path,
        used: NativeUse<'_>,
    ) -> Result<&'p Path, PolicyViolation> {
        self.check_contained(path)?;
        let what = used.consumer.unwrap_or("this operation");
        if used.write {
            self.check_writable(path, "write to")?;
            let refuses = self.policy().link_at_write_target() == LinkAtWriteTarget::Refuse;
            if refuses && self.is_link(path, LinkTest::Symlink) {
                return Err(not_enforceable(path, what, "write through"));
            }
        } else if !used.named
            && !self.policy().follows_links()
            && self.is_link(path, LinkTest::Symlink)
        {
            let kept = match used.root {
                Some(root) => self
                    .link_decision(path, root, LinkQuery::default())?
                    .is_none(),
                None => false,
            };
            if !kept {
                return Err(not_enforceable(path, what, "follow"));
            }
        }
        if !self.policy().allow_special_files()
            && std::fs::metadata(path).is_ok_and(|m| crate::platform::is_special(&m))
        {
            return Err(PolicyViolation::refused(format!(
                "{} is not a regular file.",
                path.display()
            )));
        }
        Ok(path)
    }
}

fn not_enforceable(path: &Path, what: &str, verb: &str) -> PolicyViolation {
    PolicyViolation::new(
        ViolationKind::NotEnforceable,
        format!(
            "{} is a symbolic link and {what} would {verb} it.",
            path.display()
        ),
    )
}

#[cfg(test)]
mod tests;
