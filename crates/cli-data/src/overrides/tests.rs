use super::*;
use crate::testing::{Scratch, TestResult};
use std::path::PathBuf;

#[test]
fn each_entry_names_its_payload_entry() {
    assert_eq!(
        Entry::ALL.map(Entry::payload_name),
        [
            "awscli/botocore/cacert.pem",
            "awscli/botocore/data/endpoints.json",
            "awscli/botocore/data/partitions.json",
        ]
    );
    assert_eq!(
        Entry::from_payload_name(b"awscli/botocore/data/s3/x.json"),
        None
    );
}

struct Install {
    scratch: Scratch,
    data: PathBuf,
}

impl Install {
    fn new() -> std::io::Result<Self> {
        let scratch = Scratch::new()?;
        let data = scratch.directory("bin/aws-cli-data")?;
        Ok(Self { scratch, data })
    }

    fn file(&self, name: &str, contents: &[u8]) -> std::io::Result<PathBuf> {
        self.scratch
            .file(&format!("bin/aws-cli-data/overrides/{name}"), contents)
    }

    fn load(&self) -> Result<Overrides, Error> {
        Overrides::load(&self.data)
    }

    fn error(&self) -> Result<(PathBuf, String), Box<dyn std::error::Error>> {
        match self.load() {
            Ok(overrides) => Err(format!("loaded {overrides:?}").into()),
            Err(error) => Ok((error.path, error.problem.to_string())),
        }
    }
}

#[test]
fn a_missing_directory_replaces_nothing() -> TestResult {
    let install = Install::new()?;
    assert_eq!(install.load()?, Overrides::EMPTY);
    std::fs::remove_dir(&install.data)?;
    assert_eq!(install.load()?, Overrides::EMPTY);
    Ok(())
}

#[test]
fn each_file_replaces_its_entry() -> TestResult {
    let install = Install::new()?;
    let pem = install.file("cacert.pem", b"pem")?;
    let partitions = install.file("partitions.json", b"{}")?;
    let overrides = install.load()?;
    let found = overrides.find(b"awscli/botocore/cacert.pem");
    assert_eq!(found.map(Replacement::path), Some(pem.as_path()));
    assert_eq!(found.map(Replacement::contents), Some(&b"pem"[..]));
    let entries: Vec<_> = overrides
        .iter()
        .map(|(entry, o)| (entry, o.path()))
        .collect();
    assert_eq!(
        entries,
        [
            (Entry::CaBundle, pem.as_path()),
            (Entry::Partitions, partitions.as_path())
        ]
    );
    assert!(overrides.get(Entry::Endpoints).is_none());
    install.file("endpoints.json", b"{\"partitions\": []}")?;
    assert_eq!(install.load()?.iter().count(), 3);
    Ok(())
}

#[test]
fn an_empty_directory_replaces_nothing() -> TestResult {
    let install = Install::new()?;
    install.scratch.directory("bin/aws-cli-data/overrides")?;
    assert_eq!(install.load()?, Overrides::EMPTY);
    Ok(())
}

#[test]
fn a_name_the_cli_does_not_read_is_an_error() -> TestResult {
    let install = Install::new()?;
    install.file("cacert.pem", b"pem")?;
    let typo = install.file("partition.json", b"{}")?;
    let (path, problem) = install.error()?;
    assert_eq!(path, typo);
    assert!(
        problem.starts_with("not a file the AWS CLI reads"),
        "{problem}"
    );
    Ok(())
}

#[test]
fn endpoints_or_partitions_that_are_not_a_json_object_are_an_error() -> TestResult {
    let install = Install::new()?;
    // The CA bundle is not JSON, and is read as it is.
    install.file("cacert.pem", b"pem")?;
    for name in ["endpoints.json", "partitions.json"] {
        for (contents, reason) in [
            (&b""[..], "invalid JSON: EOF while parsing a value"),
            (
                b"{\"partitions\": [",
                "invalid JSON: EOF while parsing a list",
            ),
            (b"\xEF\xBB\xBF{}", "invalid JSON: expected value"),
            (b"{\"a\": \"\xff\"}", "not UTF-8 text"),
            (b"[]", "not a JSON object"),
        ] {
            let path = install.file(name, contents)?;
            let (failed, problem) = install.error()?;
            assert_eq!(failed, path);
            assert!(problem.starts_with(reason), "{problem}");
            std::fs::remove_file(&path)?;
        }
    }
    assert_eq!(install.load()?.iter().count(), 1);
    Ok(())
}

#[test]
fn an_entry_that_is_not_a_regular_file_is_an_error() -> TestResult {
    let install = Install::new()?;
    let directory = install
        .scratch
        .directory("bin/aws-cli-data/overrides/cacert.pem")?;
    assert_eq!(install.error()?, (directory, "not a regular file".into()));
    Ok(())
}

#[test]
fn overrides_that_are_a_file_are_an_error() -> TestResult {
    let install = Install::new()?;
    let file = install.scratch.file("bin/aws-cli-data/overrides", b"")?;
    assert_eq!(install.error()?, (file, "not a directory".into()));
    Ok(())
}

#[cfg(unix)]
#[test]
fn a_symlinked_file_is_read_through_its_link() -> TestResult {
    let install = Install::new()?;
    let target = install
        .scratch
        .file("system/ca-bundle.pem", b"system pem")?;
    install.scratch.directory("bin/aws-cli-data/overrides")?;
    let link = install
        .scratch
        .path("bin/aws-cli-data/overrides/cacert.pem");
    std::os::unix::fs::symlink(&target, &link)?;
    let overrides = install.load()?;
    let pem = overrides.get(Entry::CaBundle);
    assert_eq!(pem.map(Replacement::contents), Some(&b"system pem"[..]));
    assert_eq!(pem.map(Replacement::path), Some(link.as_path()));
    Ok(())
}

#[cfg(unix)]
#[test]
fn an_unreadable_file_is_an_error() -> TestResult {
    use std::os::unix::fs::PermissionsExt;
    let install = Install::new()?;
    let pem = install.file("cacert.pem", b"pem")?;
    std::fs::set_permissions(&pem, std::fs::Permissions::from_mode(0o000))?;
    // Root reads even mode 000 (no one may read), so there the file loads.
    if std::fs::read(&pem).is_ok() {
        assert_eq!(install.load()?.iter().count(), 1);
        return Ok(());
    }
    let error = install.load().err().ok_or("loaded an unreadable file")?;
    assert_eq!(error.path, pem);
    assert!(matches!(error.problem, Problem::Io(_)), "{error}");
    Ok(())
}
