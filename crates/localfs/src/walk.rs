//! Caller-driven folder traversal, and `os.walk`-ordered walks built on it.
use crate::fs::{LinkQuery, LinkTest, LocalFs};
use crate::path::{is_within, realpath};
use crate::policy::SymlinkMode;
use std::collections::{BTreeMap, HashSet, VecDeque};
use std::ffi::OsString;
use std::io;
use std::path::{Path, PathBuf};

/// Why an item was left out.
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub enum SkipKind {
    Link,
    BrokenLink,
    OutsideRoot,
    Loop,
    SpecialFile,
    Excluded,
    Error,
    /// A caller's own reason.
    Other(String),
}

/// One item a walk or delete left out.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Skipped {
    pub path: PathBuf,
    pub reason: String,
    pub kind: SkipKind,
}

/// The items a walk or delete left out, in the order they were met.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct SkipReport {
    items: Vec<Skipped>,
}
impl SkipReport {
    pub fn add(&mut self, path: &Path, reason: &str, kind: SkipKind) {
        self.items.push(Skipped {
            path: path.to_path_buf(),
            reason: reason.to_owned(),
            kind,
        });
    }
    pub fn items(&self) -> &[Skipped] {
        &self.items
    }
    pub fn len(&self) -> usize {
        self.items.len()
    }
    pub fn is_empty(&self) -> bool {
        self.items.is_empty()
    }
    /// The skipped paths of each kind, each in the order met.
    pub fn by_kind(&self) -> BTreeMap<SkipKind, Vec<&Path>> {
        let mut grouped: BTreeMap<SkipKind, Vec<&Path>> = BTreeMap::new();
        for item in &self.items {
            grouped
                .entry(item.kind.clone())
                .or_default()
                .push(&item.path);
        }
        grouped
    }
    /// `Skipped N item(s):` and one indented line per item; empty when
    /// nothing was skipped.
    pub fn summary(&self) -> String {
        if self.items.is_empty() {
            return String::new();
        }
        let noun = if self.items.len() == 1 {
            "item"
        } else {
            "items"
        };
        let mut text = format!("Skipped {} {noun}:\n", self.items.len());
        for item in &self.items {
            text.push_str(&format!("  {}: {}\n", item.path.display(), item.reason));
        }
        text
    }
}

/// One file or folder a traversal listed.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Entry {
    /// The path below the root, with the platform's separators.
    pub relative_path: PathBuf,
    /// The root joined with the relative path, as spelled.
    pub path: PathBuf,
    pub name: OsString,
    /// A symbolic link (or, on Windows, a junction).
    pub is_link: bool,
    /// A folder once links are followed.
    pub is_dir: bool,
    /// Why the policy refused it; only entries asked for with
    /// `include_skipped` carry one.
    pub skip: Option<(String, SkipKind)>,
}

/// Which loops a traversal refuses to enter.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub enum LoopDetection {
    /// Off in `follow` mode (which follows loops until the OS refuses, as
    /// before), links to the current folder or an ancestor otherwise.
    #[default]
    ByMode,
    Off,
    /// Links to the current folder or one of its ancestors.
    Ancestors,
    /// Also a folder already entered through another path.
    Visited,
}

/// How a traversal decides.
#[derive(Debug, Clone, Copy, Default)]
pub struct TraversalOptions {
    /// Overrides the policy's link mode.
    pub mode: Option<SymlinkMode>,
    /// The command's historical mode, used only while the policy is at its
    /// default: `FollowFiles` for code that never entered folder links.
    pub default_mode: Option<SymlinkMode>,
    pub loops: LoopDetection,
}

/// How [`Traversal::children`] filters one listing.
#[derive(Clone, Copy, Default)]
pub struct ListOptions<'a> {
    /// Return refused entries too, with `skip` set.
    pub include_skipped: bool,
    /// fnmatch patterns on the `/`-joined relative path that drop files and
    /// prune folders.
    pub exclude: &'a [&'a str],
    /// When given, only files matching one are kept.
    pub include: &'a [&'a str],
    /// Prunes folders by relative path before any link decision.
    pub prune_dir: Option<&'a dyn Fn(&Path) -> bool>,
}
impl std::fmt::Debug for ListOptions<'_> {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("ListOptions")
            .field("include_skipped", &self.include_skipped)
            .field("exclude", &self.exclude)
            .field("include", &self.include)
            .field("prune_dir", &self.prune_dir.is_some())
            .finish()
    }
}

/// A caller-driven walk of one folder tree under a policy.
///
/// [`Traversal::children`] lists one folder with every policy decision
/// applied; [`Traversal::enter`] says whether a folder may be descended
/// into. The caller owns the order, filtering and per-entry hooks, and
/// cannot reach a link the policy refused.
#[derive(Debug)]
pub struct Traversal {
    fs: LocalFs,
    root: PathBuf,
    mode: SymlinkMode,
    loops: LoopDetection,
    enter_dir_links: bool,
    report: SkipReport,
    visited: HashSet<PathBuf>,
}

impl LocalFs {
    /// A traversal of `root`.
    pub fn traversal(&self, root: &Path, options: TraversalOptions) -> Traversal {
        let mut mode = options.mode.unwrap_or(self.policy().symlinks());
        let mut enter_dir_links = true;
        if options.mode.is_none() {
            match options.default_mode {
                // The command never entered folder links; a stricter policy
                // decides the links it sees but cannot make it enter more.
                Some(SymlinkMode::FollowFiles) => enter_dir_links = false,
                Some(default) if mode == SymlinkMode::Follow => mode = default,
                _ => {}
            }
        }
        let loops = match options.loops {
            LoopDetection::ByMode if mode == SymlinkMode::Follow => LoopDetection::Off,
            LoopDetection::ByMode => LoopDetection::Ancestors,
            other => other,
        };
        let mut visited = HashSet::new();
        if loops == LoopDetection::Visited {
            visited.insert(realpath(root));
        }
        Traversal {
            fs: self.clone(),
            root: root.to_path_buf(),
            mode,
            loops,
            enter_dir_links,
            report: SkipReport::default(),
            visited,
        }
    }
    /// The files under `root` in `os.walk` order: a folder's files in
    /// listing order, then each of its folders in turn. Folders themselves
    /// are not yielded. A listing failure is yielded as an error and the
    /// walk goes on.
    pub fn walk<'a>(
        &self,
        root: &Path,
        options: TraversalOptions,
        list: ListOptions<'a>,
    ) -> Walk<'a> {
        let mut traversal = self.traversal(root, options);
        let root_entry = Entry {
            relative_path: PathBuf::new(),
            path: root.to_path_buf(),
            name: OsString::new(),
            is_link: false,
            is_dir: true,
            skip: None,
        };
        let entered = traversal.enter(&root_entry);
        Walk {
            traversal,
            list,
            files: VecDeque::new(),
            stack: if entered {
                vec![VecDeque::from([root_entry])]
            } else {
                Vec::new()
            },
            failures: VecDeque::new(),
        }
    }
}

impl Traversal {
    pub fn root(&self) -> &Path {
        &self.root
    }
    pub fn mode(&self) -> SymlinkMode {
        self.mode
    }
    pub fn report(&self) -> &SkipReport {
        &self.report
    }
    pub fn into_report(self) -> SkipReport {
        self.report
    }

    /// Lists `directory` in listing order, every policy decision applied.
    ///
    /// Refused entries are recorded in the report and left out, or returned
    /// with `skip` set under `include_skipped`.
    ///
    /// # Errors
    /// The listing's, or `error` mode meeting an escaping link.
    pub fn children(
        &mut self,
        directory: &Path,
        options: ListOptions<'_>,
    ) -> io::Result<Vec<Entry>> {
        let relative_dir = directory
            .strip_prefix(&self.root)
            .unwrap_or(Path::new(""))
            .to_path_buf();
        let mut result = Vec::new();
        for listed in std::fs::read_dir(directory)? {
            let listed = listed?;
            let name = listed.file_name();
            let full = directory.join(&name);
            let relative = relative_dir.join(&name);
            let is_dir = std::fs::metadata(&full).is_ok_and(|m| m.is_dir());
            if filtered(&relative, is_dir, options) {
                continue;
            }
            if let Some(entry) = self.decide(directory, full, relative, name, is_dir, options)? {
                result.push(entry);
            }
        }
        Ok(result)
    }

    fn decide(
        &mut self,
        directory: &Path,
        full: PathBuf,
        relative: PathBuf,
        name: OsString,
        is_dir: bool,
        options: ListOptions<'_>,
    ) -> io::Result<Option<Entry>> {
        let is_link = self.fs.is_link(&full, LinkTest::Redirect);
        let mut skip = self.policy_skip(directory, &full, is_dir, is_link)?;
        if let Some((reason, kind)) = &skip {
            self.report.add(&full, reason, kind.clone());
            if !options.include_skipped {
                return Ok(None);
            }
        } else if is_dir && is_link && !self.enter_dir_links {
            // The command's own rule (os.walk's default), not a policy
            // skip: left out without a report entry.
            if !options.include_skipped {
                return Ok(None);
            }
            skip = Some(("symbolic link to a folder".into(), SkipKind::Link));
        }
        Ok(Some(Entry {
            relative_path: relative,
            path: full,
            name,
            is_link,
            is_dir,
            skip,
        }))
    }

    fn policy_skip(
        &self,
        directory: &Path,
        full: &Path,
        is_dir: bool,
        is_link: bool,
    ) -> io::Result<Option<(String, SkipKind)>> {
        let query = LinkQuery {
            mode: Some(self.mode),
            test: LinkTest::Redirect,
            current_dir: None,
        };
        if let Some(skip) = self.fs.link_decision(full, &self.root, query)? {
            return Ok(Some(skip));
        }
        if is_dir
            && is_link
            && self.loops != LoopDetection::Off
            && is_within(&realpath(directory), &realpath(full))
        {
            return Ok(Some(("symbolic link loop".into(), SkipKind::Loop)));
        }
        let special = !is_dir
            && !self.fs.policy().allow_special_files()
            && std::fs::metadata(full).is_ok_and(|m| !m.is_file());
        Ok(special.then(|| ("not a regular file".into(), SkipKind::SpecialFile)))
    }

    /// Whether the walk may descend into `entry`: false for files, refused
    /// entries and, with [`LoopDetection::Visited`], a folder already
    /// entered through another path (reported as a loop).
    pub fn enter(&mut self, entry: &Entry) -> bool {
        if !entry.is_dir || entry.skip.is_some() {
            return false;
        }
        let entered_before = self.loops == LoopDetection::Visited
            && !entry.relative_path.as_os_str().is_empty()
            && !self.visited.insert(realpath(&entry.path));
        if entered_before {
            self.report
                .add(&entry.path, "folder already visited", SkipKind::Loop);
            return false;
        }
        true
    }
}

/// The iterator [`LocalFs::walk`] returns.
pub struct Walk<'a> {
    traversal: Traversal,
    list: ListOptions<'a>,
    files: VecDeque<Entry>,
    stack: Vec<VecDeque<Entry>>,
    failures: VecDeque<io::Error>,
}
impl std::fmt::Debug for Walk<'_> {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("Walk")
            .field("traversal", &self.traversal)
            .finish_non_exhaustive()
    }
}
impl Walk<'_> {
    pub fn report(&self) -> &SkipReport {
        self.traversal.report()
    }
    pub fn into_report(self) -> SkipReport {
        self.traversal.into_report()
    }
    /// Lists the next folder on the stack, queuing its files and pushing
    /// its folders. False once the stack is empty.
    fn descend(&mut self) -> bool {
        let Some(frame) = self.stack.last_mut() else {
            return false;
        };
        let Some(directory) = frame.pop_front() else {
            self.stack.pop();
            return true;
        };
        match self.traversal.children(&directory.path, self.list) {
            Ok(children) => {
                let (dirs, files): (Vec<_>, Vec<_>) = children.into_iter().partition(|e| e.is_dir);
                self.files.extend(files);
                let dirs: VecDeque<_> = dirs
                    .into_iter()
                    .filter(|e| self.traversal.enter(e))
                    .collect();
                self.stack.push(dirs);
            }
            Err(error) => self.failures.push_back(error),
        }
        true
    }
}
impl Iterator for Walk<'_> {
    type Item = io::Result<Entry>;
    fn next(&mut self) -> Option<Self::Item> {
        while self.files.is_empty() && self.failures.is_empty() {
            if !self.descend() {
                return None;
            }
        }
        if let Some(error) = self.failures.pop_front() {
            return Some(Err(error));
        }
        self.files.pop_front().map(Ok)
    }
}

fn filtered(relative: &Path, is_dir: bool, options: ListOptions<'_>) -> bool {
    let text = slash_path(relative);
    if is_dir {
        let excluded = options
            .exclude
            .iter()
            .any(|pattern| fnmatch(pattern, &text) || fnmatch(pattern, &format!("{text}/")));
        return excluded || options.prune_dir.is_some_and(|prune| prune(relative));
    }
    options
        .exclude
        .iter()
        .any(|pattern| fnmatch(pattern, &text))
        || (!options.include.is_empty()
            && !options
                .include
                .iter()
                .any(|pattern| fnmatch(pattern, &text)))
}

fn slash_path(path: &Path) -> String {
    let text = path.to_string_lossy();
    if cfg!(windows) {
        text.replace('\\', "/")
    } else {
        text.into_owned()
    }
}

/// `fnmatch.fnmatch` on POSIX: `*` matches any run (separators too), `?`
/// one character, `[...]` a set (`!` negates, `a-z` ranges).
pub fn fnmatch(pattern: &str, text: &str) -> bool {
    let pattern: Vec<char> = pattern.chars().collect();
    let text: Vec<char> = text.chars().collect();
    // Positions reachable in `pattern` after consuming each prefix of `text`.
    let mut states = vec![0usize];
    for &character in &text {
        let mut next = Vec::new();
        for state in expand_stars(&pattern, &states) {
            if let Some((advance, matched)) = step(&pattern, state, character)
                && matched
            {
                next.push(state + advance);
            }
            if pattern.get(state) == Some(&'*') {
                next.push(state);
            }
        }
        next.sort_unstable();
        next.dedup();
        if next.is_empty() {
            return false;
        }
        states = next;
    }
    expand_stars(&pattern, &states).contains(&pattern.len())
}

fn expand_stars(pattern: &[char], states: &[usize]) -> Vec<usize> {
    let mut expanded = Vec::new();
    for &state in states {
        let mut position = state;
        expanded.push(position);
        while pattern.get(position) == Some(&'*') {
            position += 1;
            expanded.push(position);
        }
    }
    expanded.sort_unstable();
    expanded.dedup();
    expanded
}

/// Matches one non-star pattern item at `state` against `character`: how
/// far the pattern advances, and whether it matched.
fn step(pattern: &[char], state: usize, character: char) -> Option<(usize, bool)> {
    match pattern.get(state)? {
        '*' => None,
        '?' => Some((1, true)),
        '[' => Some(match bracket(&pattern[state..], character) {
            Some((length, matched)) => (length, matched),
            None => (1, character == '['),
        }),
        literal => Some((1, *literal == character)),
    }
}

/// A `[...]` set at the start of `pattern`: its length and whether it
/// matches; `None` when it never closes, which makes `[` a literal.
fn bracket(pattern: &[char], character: char) -> Option<(usize, bool)> {
    let mut index = 1;
    let negated = matches!(pattern.get(index), Some('!'));
    if negated {
        index += 1;
    }
    let start = index;
    let mut matched = false;
    while index < pattern.len() && (index == start || pattern[index] != ']') {
        let low = pattern[index];
        if pattern.get(index + 1) == Some(&'-') && pattern.get(index + 2).is_some_and(|c| *c != ']')
        {
            matched |= low <= character && character <= pattern[index + 2];
            index += 3;
        } else {
            matched |= low == character;
            index += 1;
        }
    }
    (index < pattern.len()).then_some((index + 1, matched != negated))
}

#[cfg(test)]
mod tests;
