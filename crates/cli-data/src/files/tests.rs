use super::*;
use crate::testing::{Scratch, TestResult};

#[test]
fn a_file_is_read_whole_up_to_the_bound() -> TestResult {
    let scratch = Scratch::new()?;
    let file = scratch.file("file", b"0123456789")?;
    assert_eq!(read_file(&file, 10)?, b"0123456789");
    assert!(matches!(
        read_file(&file, 9),
        Err(Problem::TooLarge { max: 9 })
    ));
    Ok(())
}

#[test]
fn a_path_that_names_nothing_is_absent() -> TestResult {
    let scratch = Scratch::new()?;
    let file = scratch.file("file", b"")?;
    for path in [scratch.path("missing"), file.join("below-a-file")] {
        let result = read_file(&path, 10);
        assert!(
            matches!(&result, Err(Problem::Io(error)) if is_absent(error)),
            "{path:?}: {result:?}"
        );
    }
    Ok(())
}

#[cfg(unix)]
#[test]
fn a_fifo_is_not_a_file_and_opening_it_does_not_wait() -> TestResult {
    let scratch = Scratch::new()?;
    let fifo = scratch.path("fifo");
    let made = std::process::Command::new("mkfifo").arg(&fifo).status()?;
    assert!(made.success(), "mkfifo: {made}");
    assert!(matches!(read_file(&fifo, 10), Err(Problem::NotFile)));
    assert!(matches!(check_directory(&fifo), Err(Problem::NotDirectory)));
    Ok(())
}
