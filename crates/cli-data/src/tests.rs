use super::*;
use crate::testing::{Scratch, TestResult};

#[test]
fn an_install_is_read_beside_its_executable() -> TestResult {
    let scratch = Scratch::new()?;
    let executable = scratch.executable()?;
    scratch.file(
        "bin/aws-cli-data/metadata.json",
        br#"{"distribution_source": "exe", "user_agent_metadata": ["internal"]}"#,
    )?;
    let pem = scratch.file("bin/aws-cli-data/overrides/cacert.pem", b"pem")?;
    // Nothing above the executable's directory is read.
    scratch.file(
        "aws-cli-data/metadata.json",
        br#"{"distribution_source": "x"}"#,
    )?;
    let data = InstallData::load(&executable, true)?;
    assert_eq!(data.metadata().distribution_source(), "exe");
    assert_eq!(data.metadata().user_agent_metadata(), ["internal"]);
    assert!(data.notes().is_empty(), "{:?}", data.notes());
    let found = data.overrides().get(Entry::CaBundle);
    assert_eq!(found.map(Replacement::path), Some(pem.as_path()));
    Ok(())
}

#[test]
fn a_path_without_a_parent_reads_the_defaults() -> TestResult {
    let root = InstallData::load(Path::new("/"), true)?;
    assert_eq!(root.overrides(), &Overrides::EMPTY);
    Ok(())
}

#[test]
fn a_build_that_reads_no_overrides_refuses_a_replacement() -> TestResult {
    let scratch = Scratch::new()?;
    let executable = scratch.executable()?;
    scratch.file(
        "bin/aws-cli-data/metadata.json",
        br#"{"distribution_source": "exe"}"#,
    )?;
    scratch.directory("bin/aws-cli-data/overrides")?;
    let data = InstallData::load(&executable, false)?;
    assert_eq!(data.metadata().distribution_source(), "exe");
    let pem = scratch.file("bin/aws-cli-data/overrides/cacert.pem", b"pem")?;
    let error = InstallData::load(&executable, false)
        .err()
        .ok_or("a build that reads no overrides loaded one")?;
    assert_eq!(
        error.to_string(),
        format!("{}: a system build reads no overrides", pem.display())
    );
    Ok(())
}
