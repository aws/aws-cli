//! The error a policy refusal carries inside an [`std::io::Error`].
use std::fmt;
use std::io;

/// Why the policy refused an operation.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum ViolationKind {
    /// The policy refuses the operation itself: a link, a special file, a
    /// read-only policy, a file the CLI ships, or a loosened locked field.
    Refused,
    /// The path falls outside the policy's root or allowed roots.
    OutsideRoot,
    /// A native consumer or child process would not honor the policy.
    NotEnforceable,
}

/// An operation the file-system policy refused.
///
/// Operations return [`io::Error`] so that call sites keep mapping the
/// operating system's errors exactly as before; a refusal travels as an
/// `io::Error` of kind [`io::ErrorKind::Other`] whose payload is this value.
/// [`violation`] recovers it.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PolicyViolation {
    kind: ViolationKind,
    message: String,
}
impl PolicyViolation {
    pub fn new(kind: ViolationKind, message: impl Into<String>) -> Self {
        Self {
            kind,
            message: message.into(),
        }
    }
    pub(crate) fn refused(message: impl Into<String>) -> Self {
        Self::new(ViolationKind::Refused, message)
    }
    pub fn kind(&self) -> ViolationKind {
        self.kind
    }
    /// The message, which names the path as the caller spelled it.
    pub fn message(&self) -> &str {
        &self.message
    }
}
impl fmt::Display for PolicyViolation {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.message)
    }
}
impl std::error::Error for PolicyViolation {}
impl From<PolicyViolation> for io::Error {
    fn from(violation: PolicyViolation) -> Self {
        io::Error::other(violation)
    }
}

/// The refusal `error` carries, if the policy raised it.
pub fn violation(error: &io::Error) -> Option<&PolicyViolation> {
    error.get_ref()?.downcast_ref()
}
