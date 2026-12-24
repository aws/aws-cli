use super::*;
use crate::testing::{Scratch, TestResult};
use crate::{Overrides, SymlinkMode, ViolationKind};

fn policy(symlinks: SymlinkMode, allow_special_files: bool) -> Result<LocalFs, PolicyViolation> {
    LocalFs::default().with_policy(Overrides {
        symlinks: Some(symlinks),
        allow_special_files: Some(allow_special_files),
        ..Overrides::default()
    })
}

#[test]
fn the_default_open_is_file_open() -> TestResult {
    let scratch = Scratch::new()?;
    let path = scratch.file("a.txt", "contents")?;
    let fs = LocalFs::default();
    let text = fs.read_to_string(&path, ReadOptions::default())?;
    assert_eq!(text, "contents");
    let missing = scratch.path("missing");
    let ours = fs
        .open_read(&missing, ReadOptions::default())
        .err()
        .ok_or("opened")?;
    let theirs = File::open(&missing).err().ok_or("opened")?;
    assert_eq!(ours.kind(), theirs.kind());
    assert_eq!(ours.raw_os_error(), theirs.raw_os_error());
    assert_eq!(ours.to_string(), theirs.to_string());
    // A folder opens as File::open opens one.
    let folder = scratch.dir("folder")?;
    assert_eq!(
        fs.open_read(&folder, ReadOptions::default()).is_ok(),
        File::open(&folder).is_ok()
    );
    Ok(())
}

#[test]
fn a_dotdot_after_a_link_resolves_through_the_link() -> TestResult {
    let scratch = Scratch::new()?;
    scratch.file("real/parent.txt", "through the link")?;
    scratch.dir("real/child")?;
    scratch.link("link", &scratch.path("real/child"))?;
    scratch.file("parent.txt", "lexical")?;
    let spelled = scratch.root().join("link/../parent.txt");
    let text = LocalFs::default().read_to_string(&spelled, ReadOptions::default())?;
    // Windows applies `..` to the spelling before it opens the path.
    let expected = if cfg!(windows) {
        "lexical"
    } else {
        "through the link"
    };
    assert_eq!(text, expected);
    Ok(())
}

#[test]
fn a_non_following_read_refuses_a_link_and_names_it() -> TestResult {
    let scratch = Scratch::new()?;
    let target = scratch.file("target.txt", "x")?;
    let link = scratch.link("link.txt", &target)?;
    let fs = policy(SymlinkMode::Skip, true)?;
    let error = fs
        .open_read(&link, ReadOptions::default())
        .err()
        .ok_or("opened")?;
    let violation = crate::violation(&error).ok_or("not a violation")?;
    assert_eq!(violation.kind(), ViolationKind::Refused);
    assert_eq!(
        violation.message(),
        format!("{} is a symbolic link.", link.display())
    );
    let always = ReadOptions {
        follow: Follow::Always,
        ..ReadOptions::default()
    };
    assert_eq!(fs.read_to_string(&link, always)?, "x");
    assert!(fs.open_read(&target, ReadOptions::default()).is_ok());
    Ok(())
}

#[test]
fn a_walk_root_lets_a_within_root_reader_open_the_links_it_kept() -> TestResult {
    let scratch = Scratch::new()?;
    let root = scratch.dir("root")?;
    let inside = scratch.file("root/inside.txt", "in")?;
    let outside = scratch.file("outside.txt", "out")?;
    let kept = scratch.link("root/kept", &inside)?;
    let refused = scratch.link("root/refused", &outside)?;
    let fs = policy(SymlinkMode::WithinRoot, true)?;
    let options = ReadOptions {
        follow: Follow::WithinWalk(&root),
        ..ReadOptions::default()
    };
    assert_eq!(fs.read_to_string(&kept, options)?, "in");
    assert!(fs.open_read(&refused, options).is_err());
    Ok(())
}

#[cfg(unix)]
#[test]
fn a_fifo_is_refused_without_blocking_when_special_files_are_not_allowed() -> TestResult {
    let scratch = Scratch::new()?;
    let fifo = scratch.path("fifo");
    let name = std::ffi::CString::new(fifo.as_os_str().as_encoded_bytes())?;
    // SAFETY: `name` is NUL-terminated and outlives the call.
    assert_eq!(unsafe { libc::mkfifo(name.as_ptr(), 0o600) }, 0);
    let fs = policy(SymlinkMode::Follow, false)?;
    let error = fs
        .open_read(&fifo, ReadOptions::default())
        .err()
        .ok_or("opened")?;
    let violation = crate::violation(&error).ok_or("not a violation")?;
    assert_eq!(
        violation.message(),
        format!("{} is not a regular file.", fifo.display())
    );
    // A regular file is left blocking.
    let file = scratch.file("regular", "r")?;
    let mut handle = fs.open_read(&file, ReadOptions::default())?;
    let mut text = String::new();
    handle.read_to_string(&mut text)?;
    assert_eq!(text, "r");
    Ok(())
}

#[test]
fn read_limited_reads_one_byte_past_the_limit() -> TestResult {
    let scratch = Scratch::new()?;
    let path = scratch.file("big", "0123456789")?;
    let bytes = LocalFs::default().read_limited(&path, ReadOptions::default(), 4)?;
    assert_eq!(bytes, b"01234");
    Ok(())
}
