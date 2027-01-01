//! Customer-supplied paths and the lexical helpers policy checks use.
use crate::policy::PathKind;
use std::ffi::{OsStr, OsString};
use std::path::{Component, Path, PathBuf};

/// A customer-supplied path after expansion and policy checks.
///
/// `path` is what operations open: the value after the requested expansions
/// and the join with a base folder, spelled as given (not normalized unless
/// [`ResolveOptions::normalize`] asks), so the kernel resolves `link/../x`
/// and `file/` exactly as an open of the raw value would. `original` is the
/// value as the customer gave it.
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct LocalPath {
    original: OsString,
    path: PathBuf,
    kind: PathKind,
}
impl LocalPath {
    pub(crate) fn new(original: OsString, path: PathBuf, kind: PathKind) -> Self {
        Self {
            original,
            path,
            kind,
        }
    }
    pub fn original(&self) -> &OsStr {
        &self.original
    }
    pub fn path(&self) -> &Path {
        &self.path
    }
    pub fn kind(&self) -> PathKind {
        self.kind
    }
    /// The normalized absolute form, for display and comparisons only.
    pub fn absolute(&self) -> PathBuf {
        absolute(&self.path)
    }
    pub fn into_path(self) -> PathBuf {
        self.path
    }
}
impl AsRef<Path> for LocalPath {
    fn as_ref(&self) -> &Path {
        &self.path
    }
}

/// How [`crate::LocalFs::resolve`] turns a value into a [`LocalPath`].
///
/// Expansion is opt-in, because call sites differ today.
#[derive(Debug, Clone, Copy)]
pub struct ResolveOptions<'a> {
    pub kind: PathKind,
    /// A relative value is joined to this folder.
    pub base_dir: Option<&'a Path>,
    /// Expand a leading `~` or `~user`'s `~` from `HOME`.
    pub expand_user: bool,
    /// Expand `$NAME` and `${NAME}` (after `~`), leaving unknown names.
    pub expand_vars: bool,
    /// An input must exist with the kind's type.
    pub must_exist: bool,
    /// Make the path absolute and lexically normalized, for call sites that
    /// did that (`os.path.abspath`).
    pub normalize: bool,
}
impl ResolveOptions<'_> {
    pub fn new(kind: PathKind) -> Self {
        Self {
            kind,
            base_dir: None,
            expand_user: false,
            expand_vars: false,
            must_exist: false,
            normalize: false,
        }
    }
}

/// `os.path.abspath`: joined to the working folder when relative, then
/// lexically normalized. A working folder that cannot be read leaves a
/// relative path relative.
pub fn absolute(path: &Path) -> PathBuf {
    if path.is_absolute() {
        return normalize(path);
    }
    match std::env::current_dir() {
        Ok(cwd) => normalize(&cwd.join(path)),
        Err(_) => normalize(path),
    }
}

/// `os.path.normpath` without the working folder: `.` dropped, `..` removes
/// the component before it (never above the root).
pub fn normalize(path: &Path) -> PathBuf {
    let mut parts: Vec<Component<'_>> = Vec::new();
    for component in path.components() {
        match component {
            Component::CurDir => {}
            Component::ParentDir => pop_parent(&mut parts),
            other => parts.push(other),
        }
    }
    if parts.is_empty() {
        return PathBuf::from(".");
    }
    parts.iter().collect()
}

fn pop_parent(parts: &mut Vec<Component<'_>>) {
    match parts.last() {
        Some(Component::Normal(_)) => {
            parts.pop();
        }
        Some(Component::RootDir | Component::Prefix(_)) => {}
        _ => parts.push(Component::ParentDir),
    }
}

/// Whether `path` is `root` or lies below it, compared lexically after
/// case folding where the platform folds case.
pub fn is_within(path: &Path, root: &Path) -> bool {
    let path = fold_case(path.as_os_str());
    let root = fold_case(root.as_os_str());
    let separator = std::path::MAIN_SEPARATOR_STR;
    let trimmed = root.trim_end_matches(separator);
    path == root || path.starts_with(&format!("{trimmed}{separator}"))
}

fn fold_case(value: &OsStr) -> String {
    let text = value.to_string_lossy();
    if cfg!(windows) {
        text.to_lowercase().replace('/', "\\")
    } else {
        text.into_owned()
    }
}

/// `os.path.realpath` in its non-strict form: every link that exists is
/// resolved, and a missing tail is appended lexically.
pub fn realpath(path: &Path) -> PathBuf {
    let absolute = absolute(path);
    if let Ok(real) = std::fs::canonicalize(&absolute) {
        return real;
    }
    let mut tail = Vec::new();
    let mut head = absolute.as_path();
    while let Some(parent) = head.parent() {
        if let Some(name) = head.file_name() {
            tail.push(name.to_os_string());
        }
        head = parent;
        if let Ok(real) = std::fs::canonicalize(head) {
            return normalize(&tail.iter().rev().fold(real, |path, name| path.join(name)));
        }
    }
    absolute
}

/// `os.path.expanduser` for `~` and `~/...` from `HOME`.
///
/// `~user` forms and a missing `HOME` leave the value unchanged.
pub fn expand_user(value: &OsStr, home: Option<&OsStr>) -> OsString {
    let bytes = value.as_encoded_bytes();
    let Some(rest) = bytes.strip_prefix(b"~") else {
        return value.to_os_string();
    };
    let separated = rest
        .first()
        .is_none_or(|&byte| std::path::is_separator(char::from(byte)));
    match home {
        Some(home) if separated => {
            let home = home.as_encoded_bytes();
            let kept = home
                .iter()
                .rposition(|&byte| byte != b'/')
                .map_or(0, |last| last + 1);
            let trimmed = &home[..kept];
            let joined = [trimmed, rest].concat();
            if joined.is_empty() {
                return OsString::from("/");
            }
            os_from_bytes(&joined)
        }
        _ => value.to_os_string(),
    }
}

/// `os.path.expandvars` (POSIX): `$NAME` and `${NAME}` where `NAME` is ASCII
/// letters, digits and `_`; unknown names stay as written.
pub fn expand_vars(value: &OsStr, var: &dyn Fn(&str) -> Option<OsString>) -> OsString {
    let bytes = value.as_encoded_bytes();
    let mut out = OsString::new();
    let mut index = 0;
    while index < bytes.len() {
        let (consumed, replacement) = expand_one(&bytes[index..], var);
        match replacement {
            Some(text) => out.push(text),
            None => out.push(os_from_bytes(&bytes[index..index + consumed])),
        }
        index += consumed;
    }
    out
}

fn expand_one(bytes: &[u8], var: &dyn Fn(&str) -> Option<OsString>) -> (usize, Option<OsString>) {
    if bytes.first() != Some(&b'$') {
        let next = bytes
            .iter()
            .position(|&byte| byte == b'$')
            .unwrap_or(bytes.len());
        return (next.max(1), None);
    }
    let braced = bytes.get(1) == Some(&b'{');
    let start = if braced { 2 } else { 1 };
    let name_len = bytes[start..]
        .iter()
        .take_while(|byte| byte.is_ascii_alphanumeric() || **byte == b'_')
        .count();
    let end = start + name_len;
    if name_len == 0 || (braced && bytes.get(end) != Some(&b'}')) {
        return (1, None);
    }
    let consumed = if braced { end + 1 } else { end };
    let name = String::from_utf8_lossy(&bytes[start..end]);
    (consumed, var(&name))
}

fn os_from_bytes(bytes: &[u8]) -> OsString {
    // The slices handed here start and end at ASCII bytes or at the ends of
    // a valid OS string, which `from_encoded_bytes_unchecked` requires.
    #[cfg(unix)]
    {
        use std::os::unix::ffi::OsStrExt;
        OsStr::from_bytes(bytes).to_os_string()
    }
    #[cfg(not(unix))]
    {
        OsString::from(String::from_utf8_lossy(bytes).into_owned())
    }
}

#[cfg(test)]
mod tests;
