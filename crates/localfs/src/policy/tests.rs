use super::*;
use crate::testing::TestResult;
use std::ffi::OsString;

#[test]
fn the_default_policy_reproduces_the_historical_behavior() {
    let policy = FileSystemPolicy::default();
    assert_eq!(policy.symlinks(), SymlinkMode::Follow);
    assert_eq!(
        policy.link_at_write_target(),
        LinkAtWriteTarget::WriteThrough
    );
    assert!(policy.allow_special_files());
    assert_eq!(policy.atomic_writes(), None);
    assert_eq!(policy.skip_reporting(), SkipReporting::Silent);
    assert!(!policy.read_only());
    assert!(policy.root().is_none() && policy.allowed_roots().is_empty());
    assert!(policy.follows_links());
}

#[test]
fn the_bootstrap_policy_reads_only_the_symlink_variable() -> TestResult {
    let unset = FileSystemPolicy::from_environment(|_| None)?;
    assert_eq!(unset, FileSystemPolicy::default());
    let empty = FileSystemPolicy::from_environment(|_| Some(OsString::new()))?;
    assert_eq!(empty, FileSystemPolicy::default());
    let skip = FileSystemPolicy::from_environment(|name| {
        (name == SYMLINKS_ENV_VAR).then(|| OsString::from("within-root"))
    })?;
    assert_eq!(skip.symlinks(), SymlinkMode::WithinRoot);
    Ok(())
}

#[test]
fn an_unknown_mode_names_the_valid_values() -> TestResult {
    let error = FileSystemPolicy::from_environment(|_| Some(OsString::from("sometimes")))
        .err()
        .ok_or("accepted")?;
    assert_eq!(
        error.message(),
        "Invalid symlink mode \"sometimes\". Valid values: follow, follow-files, \
         within-root, skip, error."
    );
    Ok(())
}

#[test]
fn mode_names_round_trip() -> TestResult {
    for mode in SymlinkMode::ALL {
        assert_eq!(SymlinkMode::parse(mode.name())?, mode);
    }
    Ok(())
}

#[test]
fn narrow_replaces_fields_and_makes_roots_absolute() -> TestResult {
    let policy = FileSystemPolicy::default().narrow(Overrides {
        symlinks: Some(SymlinkMode::Skip),
        root: Some(Some(PathBuf::from("relative/../root"))),
        ..Overrides::default()
    })?;
    assert_eq!(policy.symlinks(), SymlinkMode::Skip);
    let root = policy.root().ok_or("root")?;
    assert!(root.is_absolute());
    assert!(root.ends_with("root"));
    assert!(!root.to_string_lossy().contains(".."));
    Ok(())
}

#[test]
fn a_locked_field_can_only_tighten() -> TestResult {
    let locked = FileSystemPolicy::default().narrow(Overrides {
        symlinks: Some(SymlinkMode::WithinRoot),
        lock: vec![Field::Symlinks],
        ..Overrides::default()
    })?;
    let tighter = locked.narrow(Overrides {
        symlinks: Some(SymlinkMode::Error),
        ..Overrides::default()
    })?;
    assert_eq!(tighter.symlinks(), SymlinkMode::Error);
    let looser = locked.narrow(Overrides {
        symlinks: Some(SymlinkMode::Follow),
        ..Overrides::default()
    });
    assert!(looser.is_err_and(|e| e.message().contains("\"symlinks\" is fixed")));
    // An unlocked field still changes freely.
    let special = locked.narrow(Overrides {
        allow_special_files: Some(false),
        ..Overrides::default()
    })?;
    assert!(!special.allow_special_files());
    Ok(())
}

#[test]
fn locked_roots_only_narrow_inside_themselves() -> TestResult {
    let base = std::env::temp_dir();
    let locked = FileSystemPolicy::default().narrow(Overrides {
        root: Some(Some(base.join("a"))),
        read_only: Some(true),
        lock: vec![Field::Root, Field::ReadOnly],
        ..Overrides::default()
    })?;
    assert!(
        locked
            .narrow(Overrides {
                root: Some(Some(base.join("a/b"))),
                ..Overrides::default()
            })
            .is_ok()
    );
    assert!(
        locked
            .narrow(Overrides {
                root: Some(Some(base.join("b"))),
                ..Overrides::default()
            })
            .is_err()
    );
    assert!(
        locked
            .narrow(Overrides {
                root: Some(None),
                ..Overrides::default()
            })
            .is_err()
    );
    assert!(
        locked
            .narrow(Overrides {
                read_only: Some(false),
                ..Overrides::default()
            })
            .is_err()
    );
    Ok(())
}

#[test]
fn path_kinds_know_their_direction() {
    assert!(PathKind::InputFile.is_input() && PathKind::InputAny.is_input());
    assert!(!PathKind::OutputFile.is_input() && !PathKind::OutputDir.is_input());
}

#[test]
fn the_default_constant_is_the_default_policy() {
    assert_eq!(FileSystemPolicy::DEFAULT, FileSystemPolicy::default());
    assert_eq!(crate::LocalFs::DEFAULT, crate::LocalFs::default());
}
