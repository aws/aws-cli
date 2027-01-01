use super::*;
use crate::Overrides;
#[cfg(unix)]
use crate::PolicyViolation;
use crate::testing::{Scratch, TestResult};
use std::io::Read;
#[cfg(unix)]
use std::os::unix::fs::PermissionsExt;

#[cfg(unix)]
fn links(mode: LinkAtWriteTarget) -> Result<LocalFs, PolicyViolation> {
    LocalFs::default().with_policy(Overrides {
        link_at_write_target: Some(mode),
        ..Overrides::default()
    })
}
#[cfg(unix)]
fn mode_of(path: &Path) -> io::Result<u32> {
    Ok(std::fs::metadata(path)?.permissions().mode() & 0o777)
}
fn write(fs: &LocalFs, path: &Path, options: WriteOptions, text: &str) -> io::Result<()> {
    let mut writer = fs.open_write(path, options)?;
    writer.write_all(text.as_bytes())?;
    writer.commit()
}

#[test]
fn the_default_write_is_file_create() -> TestResult {
    let scratch = Scratch::new()?;
    let path = scratch.file("a.txt", "old contents")?;
    write(&LocalFs::default(), &path, WriteOptions::default(), "new")?;
    assert_eq!(std::fs::read_to_string(&path)?, "new");
    let missing = scratch.path("no/such/folder/a.txt");
    let ours = LocalFs::default()
        .open_write(&missing, WriteOptions::default())
        .err()
        .ok_or("opened")?;
    let theirs = File::create(&missing).err().ok_or("opened")?;
    assert_eq!(ours.to_string(), theirs.to_string());
    Ok(())
}

#[cfg(unix)]
#[test]
fn secret_and_explicit_modes_apply_at_creation() -> TestResult {
    let scratch = Scratch::new()?;
    let secret = scratch.path("deep/secret.txt");
    let options = WriteOptions {
        secret: true,
        create_parents: true,
        ..WriteOptions::default()
    };
    write(&LocalFs::default(), &secret, options, "s")?;
    assert_eq!(mode_of(&secret)?, 0o600);
    assert_eq!(mode_of(&scratch.path("deep"))? & 0o077, 0);
    let explicit = scratch.path("explicit.txt");
    write(
        &LocalFs::default(),
        &explicit,
        WriteOptions {
            mode: Some(0o640),
            ..WriteOptions::default()
        },
        "e",
    )?;
    assert_eq!(mode_of(&explicit)? & !0o640, 0);
    Ok(())
}

#[test]
fn append_exclusive_and_no_truncate_open_as_asked() -> TestResult {
    let scratch = Scratch::new()?;
    let fs = LocalFs::default();
    let path = scratch.file("log.txt", "one\n")?;
    write(
        &fs,
        &path,
        WriteOptions {
            append: true,
            ..WriteOptions::default()
        },
        "two\n",
    )?;
    assert_eq!(std::fs::read_to_string(&path)?, "one\ntwo\n");
    write(
        &fs,
        &path,
        WriteOptions {
            truncate: false,
            ..WriteOptions::default()
        },
        "ONE",
    )?;
    assert_eq!(std::fs::read_to_string(&path)?, "ONE\ntwo\n");
    let exclusive = WriteOptions {
        exclusive: true,
        ..WriteOptions::default()
    };
    let error = fs.open_write(&path, exclusive).err().ok_or("opened")?;
    assert_eq!(error.kind(), io::ErrorKind::AlreadyExists);
    Ok(())
}

#[cfg(unix)]
#[test]
fn exclusive_refuses_a_dangling_link() -> TestResult {
    let scratch = Scratch::new()?;
    let link = scratch.link("dangling", &scratch.path("target"))?;
    let exclusive = WriteOptions {
        exclusive: true,
        ..WriteOptions::default()
    };
    let error = LocalFs::default()
        .open_write(&link, exclusive)
        .err()
        .ok_or("opened")?;
    assert_eq!(error.kind(), io::ErrorKind::AlreadyExists);
    assert!(!scratch.path("target").exists());
    Ok(())
}

#[cfg(unix)]
#[test]
fn a_link_at_the_target_is_written_through_replaced_or_refused() -> TestResult {
    let scratch = Scratch::new()?;
    let target = scratch.file("target.txt", "target")?;
    let link = scratch.link("link.txt", &target)?;
    write(
        &LocalFs::default(),
        &link,
        WriteOptions::default(),
        "through",
    )?;
    assert_eq!(std::fs::read_to_string(&target)?, "through");
    let refused = links(LinkAtWriteTarget::Refuse)?.open_write(&link, WriteOptions::default());
    let error = refused.err().ok_or("opened")?;
    assert_eq!(
        crate::violation(&error).ok_or("no violation")?.message(),
        format!(
            "Refusing to write to {}: it is a symbolic link.",
            link.display()
        )
    );
    write(
        &links(LinkAtWriteTarget::Replace)?,
        &link,
        WriteOptions::default(),
        "replaced",
    )?;
    assert!(!std::fs::symlink_metadata(&link)?.is_symlink());
    assert_eq!(std::fs::read_to_string(&link)?, "replaced");
    assert_eq!(std::fs::read_to_string(&target)?, "through");
    Ok(())
}

#[test]
fn an_atomic_write_replaces_the_target_only_on_commit() -> TestResult {
    let scratch = Scratch::new()?;
    let path = scratch.file("config", "old")?;
    let fs = LocalFs::default();
    let atomic = WriteOptions {
        atomic: Some(true),
        ..WriteOptions::default()
    };
    let mut writer = fs.open_write(&path, atomic)?;
    assert!(writer.is_atomic());
    writer.write_all(b"new")?;
    assert_eq!(std::fs::read_to_string(&path)?, "old");
    drop(writer);
    assert_eq!(std::fs::read_to_string(&path)?, "old");
    assert_eq!(
        std::fs::read_dir(scratch.root())?.count(),
        1,
        "the temp file is gone"
    );
    write(&fs, &path, atomic, "new")?;
    assert_eq!(std::fs::read_to_string(&path)?, "new");
    assert_eq!(std::fs::read_dir(scratch.root())?.count(), 1);
    Ok(())
}

#[cfg(unix)]
#[test]
fn an_atomic_write_keeps_the_mode_and_replaces_a_link_unless_asked_to_write_through() -> TestResult
{
    let scratch = Scratch::new()?;
    let path = scratch.file("kept", "old")?;
    std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o640))?;
    let atomic = WriteOptions {
        atomic: Some(true),
        ..WriteOptions::default()
    };
    let fs = LocalFs::default();
    write(&fs, &path, atomic, "new")?;
    assert_eq!(mode_of(&path)?, 0o640);
    let target = scratch.file("target", "t")?;
    let link = scratch.link("link", &target)?;
    write(&fs, &link, atomic, "replaced")?;
    assert!(!std::fs::symlink_metadata(&link)?.is_symlink());
    assert_eq!(std::fs::read_to_string(&target)?, "t");
    let link = scratch.link("link2", &target)?;
    let through = WriteOptions {
        link_at_target: Some(LinkAtWriteTarget::WriteThrough),
        ..atomic
    };
    write(&fs, &link, through, "through")?;
    assert!(std::fs::symlink_metadata(&link)?.is_symlink());
    assert_eq!(std::fs::read_to_string(&target)?, "through");
    Ok(())
}

#[test]
fn the_policy_can_make_writes_atomic_but_never_appends() -> TestResult {
    let scratch = Scratch::new()?;
    let fs = LocalFs::default().with_policy(Overrides {
        atomic_writes: Some(Some(true)),
        ..Overrides::default()
    })?;
    let path = scratch.file("f", "x")?;
    assert!(fs.open_write(&path, WriteOptions::default())?.is_atomic());
    assert!(
        !fs.open_write(
            &path,
            WriteOptions {
                append: true,
                ..WriteOptions::default()
            }
        )?
        .is_atomic()
    );
    assert!(
        !fs.open_write(
            &path,
            WriteOptions {
                atomic: Some(false),
                ..WriteOptions::default()
            }
        )?
        .is_atomic()
    );
    Ok(())
}

#[test]
fn a_read_write_handle_reads_back() -> TestResult {
    let scratch = Scratch::new()?;
    let path = scratch.path("temp");
    let mut file = LocalFs::default().open_write_handle(
        &path,
        WriteOptions {
            read: true,
            ..WriteOptions::default()
        },
    )?;
    file.write_all(b"abc")?;
    use std::io::Seek;
    file.seek(io::SeekFrom::Start(0))?;
    let mut text = String::new();
    file.read_to_string(&mut text)?;
    assert_eq!(text, "abc");
    Ok(())
}

#[cfg(unix)]
#[test]
fn rename_replaces_a_link_at_the_destination_by_default() -> TestResult {
    let scratch = Scratch::new()?;
    let target = scratch.file("target", "t")?;
    let link = scratch.link("dst", &target)?;
    let src = scratch.file("src", "s")?;
    let fs = LocalFs::default();
    fs.rename(&src, &link, None)?;
    assert!(!std::fs::symlink_metadata(&link)?.is_symlink());
    assert_eq!(std::fs::read_to_string(&target)?, "t");
    let link = scratch.link("dst2", &target)?;
    let src = scratch.file("src2", "s2")?;
    fs.rename(&src, &link, Some(LinkAtWriteTarget::WriteThrough))?;
    assert!(std::fs::symlink_metadata(&link)?.is_symlink());
    assert_eq!(std::fs::read_to_string(&target)?, "s2");
    let src = scratch.file("src3", "s3")?;
    assert!(
        links(LinkAtWriteTarget::Refuse)?
            .rename(&src, &link, None)
            .is_err()
    );
    Ok(())
}

#[test]
fn remove_create_dir_and_set_times_return_the_os_errors() -> TestResult {
    let scratch = Scratch::new()?;
    let fs = LocalFs::default();
    let missing = scratch.path("missing");
    let ours = fs.remove(&missing).err().ok_or("removed")?;
    let theirs = std::fs::remove_file(&missing).err().ok_or("removed")?;
    assert_eq!(ours.raw_os_error(), theirs.raw_os_error());
    let folder = scratch.path("d");
    fs.create_dir(&folder)?;
    assert_eq!(
        fs.create_dir(&folder).err().ok_or("created")?.kind(),
        io::ErrorKind::AlreadyExists
    );
    let file = scratch.file("timed", "t")?;
    fs.set_times(&file, 1_000_000_000)?;
    let modified = std::fs::metadata(&file)?.modified()?;
    assert_eq!(
        modified,
        SystemTime::UNIX_EPOCH + std::time::Duration::from_secs(1_000_000_000)
    );
    assert!(fs.set_times(&missing, 0).is_err());
    Ok(())
}
