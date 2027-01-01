use super::*;
use crate::testing::{Scratch, TestResult};
use crate::{Overrides, ViolationKind};

fn mode(symlinks: SymlinkMode) -> Result<LocalFs, crate::PolicyViolation> {
    LocalFs::default().with_policy(Overrides {
        symlinks: Some(symlinks),
        ..Overrides::default()
    })
}
fn names(fs: &LocalFs, root: &Path, options: TraversalOptions) -> io::Result<Vec<String>> {
    let mut names: Vec<String> = fs
        .walk(root, options, ListOptions::default())
        .map(|entry| entry.map(|e| e.relative_path.to_string_lossy().replace('\\', "/")))
        .collect::<io::Result<_>>()?;
    names.sort();
    Ok(names)
}
fn tree(scratch: &Scratch) -> io::Result<PathBuf> {
    let root = scratch.dir("root")?;
    scratch.file("root/a.txt", "a")?;
    scratch.file("root/sub/b.txt", "b")?;
    scratch.file("outside/c.txt", "c")?;
    scratch.link("root/in-link.txt", &scratch.path("root/a.txt"))?;
    scratch.link("root/out-dir", &scratch.path("outside"))?;
    scratch.link("root/broken", &scratch.path("nothing"))?;
    Ok(root)
}

#[test]
fn walk_yields_a_folders_files_before_its_subfolders() -> TestResult {
    let scratch = Scratch::new()?;
    let root = scratch.dir("root")?;
    scratch.file("root/z.txt", "z")?;
    scratch.file("root/d/x.txt", "x")?;
    scratch.file("root/d/e/y.txt", "y")?;
    let walked: Vec<PathBuf> = LocalFs::default()
        .walk(&root, TraversalOptions::default(), ListOptions::default())
        .map(|entry| entry.map(|e| e.relative_path))
        .collect::<io::Result<_>>()?;
    let expected: Vec<PathBuf> = ["z.txt", "d/x.txt", "d/e/y.txt"]
        .iter()
        .map(PathBuf::from)
        .collect();
    assert_eq!(walked, expected);
    Ok(())
}

#[test]
fn each_mode_keeps_its_links() -> TestResult {
    let scratch = Scratch::new()?;
    let root = tree(&scratch)?;
    let all = [
        "a.txt",
        "broken",
        "in-link.txt",
        "out-dir/c.txt",
        "sub/b.txt",
    ];
    let options = TraversalOptions::default();
    assert_eq!(names(&mode(SymlinkMode::Follow)?, &root, options)?, all);
    let files = ["a.txt", "broken", "in-link.txt", "sub/b.txt"];
    assert_eq!(
        names(&mode(SymlinkMode::FollowFiles)?, &root, options)?,
        files
    );
    assert_eq!(
        names(&mode(SymlinkMode::WithinRoot)?, &root, options)?,
        ["a.txt", "in-link.txt", "sub/b.txt"]
    );
    assert_eq!(
        names(&mode(SymlinkMode::Skip)?, &root, options)?,
        ["a.txt", "sub/b.txt"]
    );
    Ok(())
}

#[test]
fn error_mode_stops_on_an_escaping_link() -> TestResult {
    let scratch = Scratch::new()?;
    let root = tree(&scratch)?;
    let fs = mode(SymlinkMode::Error)?;
    let failure = fs
        .walk(&root, TraversalOptions::default(), ListOptions::default())
        .find_map(Result::err)
        .ok_or("no failure")?;
    assert_eq!(
        crate::violation(&failure).ok_or("not a violation")?.kind(),
        ViolationKind::Refused
    );
    Ok(())
}

#[test]
fn a_historical_follow_files_walk_never_enters_folder_links() -> TestResult {
    let scratch = Scratch::new()?;
    let root = tree(&scratch)?;
    let options = TraversalOptions {
        default_mode: Some(SymlinkMode::FollowFiles),
        ..TraversalOptions::default()
    };
    let walked = names(&LocalFs::default(), &root, options)?;
    assert_eq!(walked, ["a.txt", "broken", "in-link.txt", "sub/b.txt"]);
    // A stricter policy still decides the file links it sees.
    let walked = names(&mode(SymlinkMode::Skip)?, &root, options)?;
    assert_eq!(walked, ["a.txt", "sub/b.txt"]);
    Ok(())
}

#[test]
fn skipped_items_are_reported_with_their_kind() -> TestResult {
    let scratch = Scratch::new()?;
    let root = tree(&scratch)?;
    let fs = mode(SymlinkMode::WithinRoot)?;
    let mut walk = fs.walk(&root, TraversalOptions::default(), ListOptions::default());
    for entry in walk.by_ref() {
        entry?;
    }
    let report = walk.into_report();
    let kinds = report.by_kind();
    assert_eq!(kinds.get(&SkipKind::BrokenLink).map(Vec::len), Some(1));
    assert_eq!(kinds.get(&SkipKind::OutsideRoot).map(Vec::len), Some(1));
    assert!(report.summary().starts_with("Skipped 2 items:\n"));
    Ok(())
}

#[test]
fn a_loop_is_entered_once_outside_follow_mode() -> TestResult {
    let scratch = Scratch::new()?;
    let root = scratch.dir("root")?;
    scratch.file("root/sub/f.txt", "f")?;
    scratch.link("root/sub/up", &root)?;
    let fs = mode(SymlinkMode::WithinRoot)?;
    let mut walk = fs.walk(&root, TraversalOptions::default(), ListOptions::default());
    let walked: Vec<_> = walk.by_ref().collect::<io::Result<_>>()?;
    assert_eq!(walked.len(), 1);
    assert_eq!(walk.report().items()[0].kind, SkipKind::Loop);
    Ok(())
}

#[test]
fn visited_detection_refuses_a_folder_reached_twice() -> TestResult {
    let scratch = Scratch::new()?;
    let root = scratch.dir("root")?;
    scratch.file("root/real/f.txt", "f")?;
    scratch.link("root/alias", &scratch.path("root/real"))?;
    let options = TraversalOptions {
        loops: LoopDetection::Visited,
        ..TraversalOptions::default()
    };
    let fs = LocalFs::default();
    let mut walk = fs.walk(&root, options, ListOptions::default());
    let walked: Vec<_> = walk.by_ref().collect::<io::Result<_>>()?;
    assert_eq!(walked.len(), 1);
    assert_eq!(walk.report().items()[0].reason, "folder already visited");
    Ok(())
}

#[cfg(unix)]
#[test]
fn special_files_are_skipped_when_not_allowed() -> TestResult {
    let scratch = Scratch::new()?;
    let root = scratch.dir("root")?;
    scratch.file("root/regular", "r")?;
    let fifo = std::ffi::CString::new(scratch.path("root/fifo").as_os_str().as_encoded_bytes())?;
    // SAFETY: `fifo` is NUL-terminated and outlives the call.
    assert_eq!(unsafe { libc::mkfifo(fifo.as_ptr(), 0o600) }, 0);
    let fs = LocalFs::default().with_policy(Overrides {
        allow_special_files: Some(false),
        ..Overrides::default()
    })?;
    let mut walk = fs.walk(&root, TraversalOptions::default(), ListOptions::default());
    let walked: Vec<_> = walk.by_ref().collect::<io::Result<_>>()?;
    assert_eq!(walked.len(), 1);
    assert_eq!(walk.report().items()[0].kind, SkipKind::SpecialFile);
    Ok(())
}

#[test]
fn children_can_return_refused_entries_and_filters_prune() -> TestResult {
    let scratch = Scratch::new()?;
    let root = tree(&scratch)?;
    scratch.file("root/skip.log", "l")?;
    let fs = mode(SymlinkMode::Skip)?;
    let mut traversal = fs.traversal(&root, TraversalOptions::default());
    let exclude = ["*.log", "sub/"];
    let options = ListOptions {
        include_skipped: true,
        exclude: &exclude,
        ..ListOptions::default()
    };
    let mut children = traversal.children(&root, options)?;
    children.sort_by(|a, b| a.name.cmp(&b.name));
    let listed: Vec<_> = children
        .iter()
        .map(|e| (e.name.to_string_lossy().into_owned(), e.skip.is_some()))
        .collect();
    let expected = [
        ("a.txt", false),
        ("broken", true),
        ("in-link.txt", true),
        ("out-dir", true),
    ];
    let expected: Vec<_> = expected
        .iter()
        .map(|(n, s)| ((*n).to_owned(), *s))
        .collect();
    assert_eq!(listed, expected);
    let refused = children.iter().find(|e| e.is_dir).ok_or("no folder")?;
    assert!(!traversal.enter(refused));
    Ok(())
}

#[test]
fn fnmatch_matches_like_python() {
    assert!(fnmatch("*.txt", "a/b.txt"));
    assert!(fnmatch("a?c", "abc") && !fnmatch("a?c", "ac"));
    assert!(fnmatch("[a-c]x", "bx") && !fnmatch("[!a-c]x", "bx"));
    assert!(fnmatch("[]]", "]"));
    assert!(fnmatch("[", "[") && !fnmatch("[", "a"));
    assert!(fnmatch("*", "") && fnmatch("**a", "a"));
    assert!(!fnmatch("*.txt", "a.txt.bak"));
}
