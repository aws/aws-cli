use super::*;
use crate::testing::{Scratch, TestResult};

#[test]
fn remove_tree_removes_links_without_following_them() -> TestResult {
    let scratch = Scratch::new()?;
    let kept = scratch.file("kept/file.txt", "keep me")?;
    scratch.file("tree/a/b.txt", "b")?;
    let inner = scratch.link("tree/a/link", &scratch.path("kept"))?;
    let mut report = SkipReport::default();
    LocalFs::default().remove_tree(&scratch.path("tree"), Some(&mut report), false)?;
    assert!(!scratch.path("tree").exists());
    assert!(kept.exists());
    assert_eq!(report.items().len(), 1);
    assert_eq!(report.items()[0].path, inner);
    assert_eq!(report.items()[0].kind, SkipKind::Link);
    Ok(())
}

#[test]
fn remove_tree_on_a_link_removes_only_the_link() -> TestResult {
    let scratch = Scratch::new()?;
    let kept = scratch.file("kept/file.txt", "keep me")?;
    let link = scratch.link("link", &scratch.path("kept"))?;
    LocalFs::default().remove_tree(&link, None, false)?;
    assert!(std::fs::symlink_metadata(&link).is_err());
    assert!(kept.exists());
    Ok(())
}

#[test]
fn a_missing_tree_fails_unless_errors_are_ignored() -> TestResult {
    let scratch = Scratch::new()?;
    let fs = LocalFs::default();
    assert!(
        fs.remove_tree(&scratch.path("missing"), None, false)
            .is_err()
    );
    assert!(fs.remove_tree(&scratch.path("missing"), None, true).is_ok());
    Ok(())
}

#[cfg(unix)]
#[test]
fn a_temp_dir_is_private_and_close_clears_read_only_entries() -> TestResult {
    use std::os::unix::fs::PermissionsExt;
    let temp = LocalFs::default().temp_dir("localfs-test-")?;
    let path = temp.path().to_path_buf();
    assert_eq!(
        std::fs::metadata(&path)?.permissions().mode() & 0o777,
        0o700
    );
    let locked = path.join("locked");
    std::fs::create_dir(&locked)?;
    std::fs::write(locked.join("f"), "x")?;
    std::fs::set_permissions(&locked, std::fs::Permissions::from_mode(0o500))?;
    temp.close()?;
    assert!(!path.exists());
    Ok(())
}

#[test]
fn a_dropped_temp_dir_is_deleted() -> TestResult {
    let temp = LocalFs::default().temp_dir("localfs-test-")?;
    let path = temp.path().to_path_buf();
    std::fs::write(path.join("f"), "x")?;
    drop(temp);
    assert!(!path.exists());
    Ok(())
}

#[test]
fn replace_dir_swaps_in_the_new_contents() -> TestResult {
    let scratch = Scratch::new()?;
    let target = scratch.dir("skills")?;
    std::fs::write(target.join("old.txt"), "old")?;
    let fs = LocalFs::default();
    let swap = fs.replace_dir(&target)?;
    std::fs::write(swap.path().join("new.txt"), "new")?;
    assert!(target.join("old.txt").exists());
    assert_eq!(swap.commit(false)?, None);
    assert!(target.join("new.txt").exists());
    assert!(!target.join("old.txt").exists());
    assert_eq!(std::fs::read_dir(scratch.root())?.count(), 1);
    Ok(())
}

#[test]
fn an_uncommitted_replace_leaves_the_target_untouched() -> TestResult {
    let scratch = Scratch::new()?;
    let target = scratch.dir("skills")?;
    std::fs::write(target.join("old.txt"), "old")?;
    let swap = LocalFs::default().replace_dir(&target)?;
    std::fs::write(swap.path().join("new.txt"), "new")?;
    drop(swap);
    assert!(target.join("old.txt").exists());
    assert_eq!(std::fs::read_dir(scratch.root())?.count(), 1);
    let kept = LocalFs::default()
        .replace_dir(&target)?
        .commit(true)?
        .ok_or("no old folder")?;
    assert!(kept.join("old.txt").exists());
    Ok(())
}
