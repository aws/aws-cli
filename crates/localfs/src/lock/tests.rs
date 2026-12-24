use super::*;
use crate::testing::{Scratch, TestResult};

#[test]
fn a_second_lock_times_out_until_the_first_is_released() -> TestResult {
    let scratch = Scratch::new()?;
    let path = scratch.path("locks/cache.lock");
    let fs = LocalFs::default();
    let options = LockOptions {
        timeout: Some(Duration::from_millis(100)),
        poll_interval: Duration::from_millis(10),
        create_parents: true,
        ..LockOptions::default()
    };
    let held = fs.lock(&path, options)?;
    let error = fs.lock(&path, options).err().ok_or("locked twice")?;
    assert_eq!(error.kind(), io::ErrorKind::TimedOut);
    drop(held);
    let _again = fs.lock(&path, options)?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        assert_eq!(
            std::fs::metadata(&path)?.permissions().mode() & 0o777,
            0o600
        );
    }
    Ok(())
}

#[test]
fn the_lock_file_is_not_truncated() -> TestResult {
    let scratch = Scratch::new()?;
    let path = scratch.file("held.lock", "pid 1")?;
    let held = LocalFs::default().lock(&path, LockOptions::default())?;
    // Windows locks are mandatory, so read once the lock is released.
    drop(held);
    assert_eq!(std::fs::read_to_string(&path)?, "pid 1");
    Ok(())
}
