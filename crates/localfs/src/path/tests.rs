use super::*;
use std::ffi::OsString;

#[test]
fn normalize_matches_normpath() {
    assert_eq!(normalize(Path::new("/a/./b/../c")), PathBuf::from("/a/c"));
    assert_eq!(normalize(Path::new("/../a")), PathBuf::from("/a"));
    assert_eq!(normalize(Path::new("a/../..")), PathBuf::from(".."));
    assert_eq!(normalize(Path::new("")), PathBuf::from("."));
}

#[test]
fn absolute_joins_the_working_folder() -> std::io::Result<()> {
    let cwd = std::env::current_dir()?;
    assert_eq!(absolute(Path::new("x/../y")), cwd.join("y"));
    // On Windows a rooted path without a drive takes the current drive.
    assert_eq!(absolute(Path::new("/z")), std::path::absolute("/z")?);
    Ok(())
}

#[test]
fn within_compares_whole_components() {
    assert!(is_within(Path::new("/a/b"), Path::new("/a")));
    assert!(is_within(Path::new("/a"), Path::new("/a")));
    assert!(is_within(Path::new("/a/b"), Path::new("/a/")));
    assert!(!is_within(Path::new("/ab"), Path::new("/a")));
    assert!(is_within(Path::new("/x"), Path::new("/")));
}

#[test]
fn realpath_keeps_a_missing_tail() -> std::io::Result<()> {
    let base = std::fs::canonicalize(std::env::temp_dir())?;
    let missing = base.join("localfs-surely-missing/a/../b");
    assert_eq!(realpath(&missing), base.join("localfs-surely-missing/b"));
    Ok(())
}

#[test]
fn expand_user_matches_expanduser() {
    let home = Some(OsStr::new("/home/u/"));
    assert_eq!(
        expand_user(OsStr::new("~/x"), home),
        OsString::from("/home/u/x")
    );
    assert_eq!(
        expand_user(OsStr::new("~"), home),
        OsString::from("/home/u")
    );
    assert_eq!(
        expand_user(OsStr::new("~other/x"), home),
        OsString::from("~other/x")
    );
    assert_eq!(expand_user(OsStr::new("a/~"), home), OsString::from("a/~"));
    assert_eq!(expand_user(OsStr::new("~/x"), None), OsString::from("~/x"));
    assert_eq!(
        expand_user(OsStr::new("~"), Some(OsStr::new("/"))),
        OsString::from("/")
    );
}

#[test]
fn expand_vars_matches_expandvars() {
    let var = |name: &str| (name == "A").then(|| OsString::from("one"));
    let expand = |value: &str| expand_vars(OsStr::new(value), &var);
    assert_eq!(expand("$A/${A}"), OsString::from("one/one"));
    assert_eq!(expand("$B/${B}"), OsString::from("$B/${B}"));
    assert_eq!(expand("cost$"), OsString::from("cost$"));
    assert_eq!(expand("${A"), OsString::from("${A"));
    assert_eq!(expand("x$A_y"), OsString::from("x$A_y"));
}
