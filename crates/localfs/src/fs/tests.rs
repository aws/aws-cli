use super::*;
use crate::testing::{Scratch, TestResult};
use crate::{Field, LinkAtWriteTarget};

fn with(overrides: Overrides) -> Result<LocalFs, PolicyViolation> {
    LocalFs::default().with_policy(overrides)
}
fn mode(mode: SymlinkMode) -> Result<LocalFs, PolicyViolation> {
    with(Overrides {
        symlinks: Some(mode),
        ..Overrides::default()
    })
}

#[test]
fn resolve_keeps_the_path_as_spelled() -> TestResult {
    let fs = LocalFs::default();
    let path = fs.resolve(
        OsStr::new("link/../x"),
        ResolveOptions::new(PathKind::InputFile),
    )?;
    assert_eq!(path.path(), Path::new("link/../x"));
    assert_eq!(path.original(), OsStr::new("link/../x"));
    let mut options = ResolveOptions::new(PathKind::InputFile);
    options.base_dir = Some(Path::new("/base"));
    assert_eq!(
        fs.resolve(OsStr::new("a"), options)?.path(),
        Path::new("/base/a")
    );
    assert_eq!(
        fs.resolve(OsStr::new("/abs"), options)?.path(),
        Path::new("/abs")
    );
    options.normalize = true;
    // On Windows a rooted path without a drive takes the current drive.
    assert_eq!(
        fs.resolve(OsStr::new("a/../b"), options)?.path(),
        std::path::absolute("/base/b")?
    );
    Ok(())
}

#[test]
fn resolve_checks_existence_only_when_asked() -> TestResult {
    let scratch = Scratch::new()?;
    let fs = LocalFs::default();
    let missing = scratch.path("missing");
    let mut options = ResolveOptions::new(PathKind::InputFile);
    assert!(fs.resolve(missing.as_os_str(), options).is_ok());
    options.must_exist = true;
    let error = fs
        .resolve(missing.as_os_str(), options)
        .err()
        .ok_or("resolved")?;
    assert_eq!(error.kind(), io::ErrorKind::NotFound);
    let folder = scratch.dir("folder")?;
    assert!(fs.resolve(folder.as_os_str(), options).is_err());
    options.kind = PathKind::InputDir;
    assert!(fs.resolve(folder.as_os_str(), options).is_ok());
    Ok(())
}

#[test]
fn containment_follows_links_and_admits_internal_roots() -> TestResult {
    let scratch = Scratch::new()?;
    let root = scratch.dir("root")?;
    let outside = scratch.file("outside.txt", "x")?;
    let shipped = scratch.file("shipped/model.json", "{}")?;
    let escape = scratch.link("root/escape", &outside)?;
    let fs = with(Overrides {
        root: Some(Some(root.clone())),
        internal_roots: Some(vec![scratch.path("shipped")]),
        ..Overrides::default()
    })?;
    assert!(fs.check_contained(&root.join("new.txt")).is_ok());
    let error = fs.check_contained(&escape).err().ok_or("contained")?;
    assert_eq!(error.kind(), ViolationKind::OutsideRoot);
    assert!(error.message().starts_with(&escape.display().to_string()));
    assert!(fs.check_contained(&shipped).is_ok());
    assert!(fs.check_writable(&shipped, "write to").is_err());
    Ok(())
}

#[test]
fn a_read_only_policy_refuses_outputs_and_changes() -> TestResult {
    let scratch = Scratch::new()?;
    let fs = with(Overrides {
        read_only: Some(true),
        ..Overrides::default()
    })?;
    let target = scratch.path("out.txt");
    let refused = fs.resolve(
        target.as_os_str(),
        ResolveOptions::new(PathKind::OutputFile),
    );
    let error = refused.err().ok_or("resolved")?;
    let violation = crate::violation(&error).ok_or("no violation")?;
    assert_eq!(
        violation.message(),
        format!(
            "Cannot write to {}: the file-system policy is read-only.",
            target.display()
        )
    );
    assert!(
        fs.resolve(target.as_os_str(), ResolveOptions::new(PathKind::InputFile))
            .is_ok()
    );
    assert!(fs.create_dir(&scratch.path("d")).is_err());
    assert!(!scratch.path("d").exists());
    Ok(())
}

struct Links {
    _scratch: Scratch,
    root: PathBuf,
    inside: PathBuf,
    to_inside: PathBuf,
    to_outside: PathBuf,
    to_folder: PathBuf,
    broken: PathBuf,
}
fn links() -> io::Result<Links> {
    let scratch = Scratch::new()?;
    let root = scratch.dir("root")?;
    let inside = scratch.file("root/inside.txt", "x")?;
    let outside = scratch.file("outside.txt", "x")?;
    let folder = scratch.dir("root/folder")?;
    Ok(Links {
        to_inside: scratch.link("root/to-inside", &inside)?,
        to_outside: scratch.link("root/to-outside", &outside)?,
        to_folder: scratch.link("root/to-folder", &folder)?,
        broken: scratch.link("root/broken", &scratch.path("nothing"))?,
        root,
        inside,
        _scratch: scratch,
    })
}
type Decision = Result<Option<(String, SkipKind)>, PolicyViolation>;
fn decide(fs: &LocalFs, links: &Links, path: &Path) -> Decision {
    fs.link_decision(path, &links.root, LinkQuery::default())
}
fn kind(decision: Decision) -> Result<Option<SkipKind>, PolicyViolation> {
    decision.map(|skip| skip.map(|(_, kind)| kind))
}

#[test]
fn follow_skip_and_follow_files_decide_without_the_root() -> TestResult {
    let l = links()?;
    assert_eq!(
        decide(&mode(SymlinkMode::Follow)?, &l, &l.to_outside)?,
        None
    );
    assert_eq!(decide(&mode(SymlinkMode::Skip)?, &l, &l.inside)?, None);
    let skip = decide(&mode(SymlinkMode::Skip)?, &l, &l.to_inside)?;
    assert_eq!(skip, Some(("symbolic link".to_owned(), SkipKind::Link)));
    let files = mode(SymlinkMode::FollowFiles)?;
    assert_eq!(kind(decide(&files, &l, &l.to_outside))?, None);
    assert_eq!(
        kind(decide(&files, &l, &l.to_folder))?,
        Some(SkipKind::Link)
    );
    Ok(())
}

#[test]
fn within_root_and_error_judge_links_by_where_they_resolve() -> TestResult {
    let l = links()?;
    let within = mode(SymlinkMode::WithinRoot)?;
    assert_eq!(kind(decide(&within, &l, &l.to_inside))?, None);
    assert_eq!(
        kind(decide(&within, &l, &l.to_outside))?,
        Some(SkipKind::OutsideRoot)
    );
    assert_eq!(
        kind(decide(&within, &l, &l.broken))?,
        Some(SkipKind::BrokenLink)
    );
    let error = mode(SymlinkMode::Error)?;
    assert_eq!(kind(decide(&error, &l, &l.to_inside))?, None);
    let refused = decide(&error, &l, &l.to_outside).err().ok_or("kept")?;
    assert!(refused.message().contains("which is outside"));
    assert!(decide(&error, &l, &l.broken).is_err());
    Ok(())
}

#[test]
fn a_link_to_the_listed_folder_or_a_parent_is_a_loop_in_every_mode() -> TestResult {
    let scratch = Scratch::new()?;
    let root = scratch.dir("root")?;
    let sub = scratch.dir("root/sub")?;
    let up = scratch.link("root/sub/up", &root)?;
    let query = LinkQuery {
        current_dir: Some(&sub),
        ..LinkQuery::default()
    };
    for symlinks in SymlinkMode::ALL {
        let fs = mode(symlinks)?;
        let decision = fs.link_decision(&up, &root, query)?;
        let expected = match symlinks {
            SymlinkMode::FollowFiles => SkipKind::Link,
            SymlinkMode::Skip => SkipKind::Link,
            _ => SkipKind::Loop,
        };
        assert_eq!(decision.ok_or("kept")?.1, expected, "{symlinks:?}");
    }
    Ok(())
}

#[test]
fn has_link_in_path_stops_at_the_given_folder() -> TestResult {
    let scratch = Scratch::new()?;
    let real = scratch.dir("real")?;
    let link = scratch.link("link", &real)?;
    let fs = LocalFs::default();
    assert_eq!(
        fs.has_link_in_path(&link.join("a/b"), None),
        Some(link.clone())
    );
    assert_eq!(fs.has_link_in_path(&real.join("a"), None), None);
    assert_eq!(
        fs.has_link_in_path(&link.join("a"), Some(&link.join("a"))),
        None
    );
    Ok(())
}

#[test]
fn command_args_map_onto_the_policy() -> TestResult {
    let fs = LocalFs::default();
    let none = fs.with_command_args(SymlinkArgs::default(), true)?;
    assert_eq!(none, fs);
    let no_follow = fs.with_command_args(
        SymlinkArgs {
            follow: Some(false),
            mode: None,
        },
        false,
    )?;
    assert_eq!(no_follow.policy().symlinks(), SymlinkMode::Skip);
    assert_eq!(no_follow.policy().skip_reporting(), SkipReporting::Silent);
    let reported = fs.with_command_args(
        SymlinkArgs {
            follow: Some(false),
            mode: None,
        },
        true,
    )?;
    assert_eq!(reported.policy().skip_reporting(), SkipReporting::Warn);
    let both = SymlinkArgs {
        follow: Some(false),
        mode: Some(SymlinkMode::WithinRoot),
    };
    assert_eq!(
        fs.with_command_args(both, true)?.policy().symlinks(),
        SymlinkMode::WithinRoot
    );
    let env = mode(SymlinkMode::Skip)?;
    let follow = env.with_command_args(
        SymlinkArgs {
            follow: Some(true),
            mode: None,
        },
        true,
    )?;
    assert_eq!(follow.policy().symlinks(), SymlinkMode::Follow);
    assert_eq!(env.with_command_args(SymlinkArgs::default(), false)?, env);
    Ok(())
}

#[test]
fn a_locked_mode_refuses_a_looser_command_option() -> TestResult {
    let fs = with(Overrides {
        symlinks: Some(SymlinkMode::Skip),
        link_at_write_target: Some(LinkAtWriteTarget::Refuse),
        lock: vec![Field::Symlinks],
        ..Overrides::default()
    })?;
    let looser = fs.with_command_args(
        SymlinkArgs {
            follow: Some(true),
            mode: None,
        },
        true,
    );
    assert!(looser.is_err());
    Ok(())
}

#[test]
fn emit_writes_only_when_reporting() -> TestResult {
    let mut report = SkipReport::default();
    report.add(Path::new("/a/link"), "symbolic link", SkipKind::Link);
    let mut silent = Vec::new();
    LocalFs::default().emit(&report, &mut silent)?;
    assert!(silent.is_empty());
    let warn = with(Overrides {
        skip_reporting: Some(SkipReporting::Warn),
        ..Overrides::default()
    })?;
    let mut written = Vec::new();
    warn.emit(&report, &mut written)?;
    assert_eq!(written, b"Skipped 1 item:\n  /a/link: symbolic link\n");
    Ok(())
}
