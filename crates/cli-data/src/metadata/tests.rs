use super::*;
use crate::testing::{Scratch, TestResult};

fn load(files: &[(&str, &str)]) -> Result<(Metadata, Vec<String>), Box<dyn std::error::Error>> {
    let scratch = Scratch::new()?;
    scratch.directory("bin/aws-cli-data")?;
    for (name, contents) in files {
        scratch.file(&format!("bin/aws-cli-data/{name}"), contents.as_bytes())?;
    }
    let mut notes = Vec::new();
    let metadata = Metadata::load(&scratch.path("bin/aws-cli-data"), &mut notes);
    Ok((metadata, notes))
}

#[test]
fn an_install_without_a_data_directory_has_the_default_metadata() -> TestResult {
    let scratch = Scratch::new()?;
    let mut notes = Vec::new();
    let metadata = Metadata::load(&scratch.path("bin/aws-cli-data"), &mut notes);
    assert_eq!(metadata, Metadata::EMPTY);
    assert_eq!(metadata.distribution_source(), "other");
    assert!(notes.is_empty(), "{notes:?}");
    Ok(())
}

#[test]
fn install_json_names_the_source_before_metadata_json() -> TestResult {
    let install = r#"{"distribution_source": "script-exe", "install_dir": "/opt/aws-cli"}"#;
    let (metadata, notes) = load(&[
        ("metadata.json", r#"{"distribution_source": "exe"}"#),
        ("install.json", install),
    ])?;
    assert_eq!(metadata.distribution_source(), "script-exe");
    assert_eq!(metadata.install_json(), Some(install));
    assert!(notes.is_empty(), "{notes:?}");
    Ok(())
}

#[test]
fn a_source_that_is_not_a_string_names_none() -> TestResult {
    let (metadata, _) = load(&[
        ("install.json", r#"{"distribution_source": 7}"#),
        ("metadata.json", r#"{"distribution_source": "exe"}"#),
    ])?;
    assert_eq!(metadata.distribution_source(), "exe");
    Ok(())
}

#[test]
fn user_agent_metadata_comes_from_metadata_json_alone() -> TestResult {
    let (metadata, notes) = load(&[
        (
            "metadata.json",
            r#"{"distribution_source": "exe", "user_agent_metadata": ["internal", "x"]}"#,
        ),
        ("install.json", r#"{"user_agent_metadata": ["installed"]}"#),
    ])?;
    assert_eq!(metadata.user_agent_metadata(), ["internal", "x"]);
    assert!(notes.is_empty(), "{notes:?}");
    Ok(())
}

#[test]
fn user_agent_metadata_that_is_not_a_short_list_of_names_is_ignored() -> TestResult {
    for value in [
        r#""internal""#,
        r#"["internal", 1]"#,
        r#"["internal", ""]"#,
        r#"["a", "b", "c", "d", "e", "f", "g", "h", "i"]"#,
    ] {
        let contents =
            format!(r#"{{"distribution_source": "exe", "user_agent_metadata": {value}}}"#);
        let (metadata, notes) = load(&[("metadata.json", &contents)])?;
        assert!(metadata.user_agent_metadata().is_empty(), "{value}");
        assert_eq!(metadata.distribution_source(), "exe", "{value}");
        assert_eq!(notes.len(), 1, "{value}: {notes:?}");
        assert!(
            notes[0].starts_with("ignored user_agent_metadata in "),
            "{notes:?}"
        );
    }
    Ok(())
}

#[test]
fn a_file_that_is_not_a_json_object_is_ignored_with_a_note() -> TestResult {
    for contents in ["{", "[]", "\"exe\"", "\u{0}"] {
        let (metadata, notes) = load(&[
            ("install.json", contents),
            ("metadata.json", r#"{"distribution_source": "exe"}"#),
        ])?;
        assert_eq!(metadata.distribution_source(), "exe", "{contents:?}");
        assert_eq!(metadata.install_json(), None, "{contents:?}");
        assert_eq!(notes.len(), 1, "{contents:?}: {notes:?}");
        assert!(notes[0].contains("install.json: "), "{notes:?}");
    }
    let (_, notes) = load(&[("metadata.json", "\u{ff}")])?;
    assert_eq!(notes.len(), 1, "{notes:?}");
    Ok(())
}

#[test]
fn a_file_larger_than_the_bound_is_ignored() -> TestResult {
    let padded = format!(
        r#"{{"distribution_source": "exe", "pad": "{}"}}"#,
        "x".repeat(FILE_BYTES_MAX)
    );
    let (metadata, notes) = load(&[("metadata.json", &padded)])?;
    assert_eq!(metadata, Metadata::EMPTY);
    assert!(
        notes[0].ends_with(&format!("larger than {FILE_BYTES_MAX} bytes")),
        "{notes:?}"
    );
    Ok(())
}

#[test]
fn a_data_path_that_is_a_file_is_noted() -> TestResult {
    let scratch = Scratch::new()?;
    let file = scratch.file("bin/aws-cli-data", b"")?;
    let mut notes = Vec::new();
    assert_eq!(Metadata::load(&file, &mut notes), Metadata::EMPTY);
    assert_eq!(notes.len(), 1, "{notes:?}");
    assert!(notes[0].ends_with("not a directory"), "{notes:?}");
    Ok(())
}
