use super::*;
use crate::testing::{Scratch, TestResult};
use crate::{Overrides, SymlinkMode};

fn policy(overrides: Overrides) -> Result<LocalFs, PolicyViolation> {
    LocalFs::default().with_policy(overrides)
}

#[test]
fn the_default_policy_hands_any_path_over() -> TestResult {
    let scratch = Scratch::new()?;
    let target = scratch.file("t", "x")?;
    let link = scratch.link("l", &target)?;
    let fs = LocalFs::default();
    assert_eq!(fs.for_native(&link, NativeUse::default())?, link.as_path());
    let write = NativeUse {
        write: true,
        ..NativeUse::default()
    };
    assert_eq!(
        fs.for_native(&scratch.path("missing"), write)?,
        scratch.path("missing")
    );
    Ok(())
}

#[test]
fn a_link_the_policy_refuses_is_not_enforceable_natively() -> TestResult {
    let scratch = Scratch::new()?;
    let root = scratch.dir("root")?;
    let inside = scratch.file("root/in", "x")?;
    let outside = scratch.file("out", "x")?;
    let kept = scratch.link("root/kept", &inside)?;
    let escaping = scratch.link("root/escaping", &outside)?;
    let fs = policy(Overrides {
        symlinks: Some(SymlinkMode::WithinRoot),
        ..Overrides::default()
    })?;
    let consumer = NativeUse {
        consumer: Some("the CRT S3 client"),
        ..NativeUse::default()
    };
    let error = fs
        .for_native(&escaping, consumer)
        .err()
        .ok_or("handed over")?;
    assert_eq!(error.kind(), ViolationKind::NotEnforceable);
    assert_eq!(
        error.message(),
        format!(
            "{} is a symbolic link and the CRT S3 client would follow it.",
            escaping.display()
        )
    );
    let rooted = NativeUse {
        root: Some(&root),
        ..consumer
    };
    assert!(fs.for_native(&kept, rooted).is_ok());
    assert!(fs.for_native(&escaping, rooted).is_err());
    let named = NativeUse {
        named: true,
        ..consumer
    };
    assert!(fs.for_native(&escaping, named).is_ok());
    Ok(())
}

#[test]
fn a_refused_write_through_link_is_not_enforceable() -> TestResult {
    let scratch = Scratch::new()?;
    let target = scratch.file("t", "x")?;
    let link = scratch.link("l", &target)?;
    let fs = policy(Overrides {
        link_at_write_target: Some(LinkAtWriteTarget::Refuse),
        ..Overrides::default()
    })?;
    let error = fs.for_native(
        &link,
        NativeUse {
            write: true,
            ..NativeUse::default()
        },
    );
    assert_eq!(
        error.err().ok_or("handed over")?.kind(),
        ViolationKind::NotEnforceable
    );
    let read_only = policy(Overrides {
        read_only: Some(true),
        ..Overrides::default()
    })?;
    assert!(
        read_only
            .for_native(
                &target,
                NativeUse {
                    write: true,
                    ..NativeUse::default()
                }
            )
            .is_err()
    );
    assert!(read_only.for_native(&target, NativeUse::default()).is_ok());
    Ok(())
}
