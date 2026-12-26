use super::*;
use awscli_config::Fs;
use std::collections::HashMap;

struct Env(HashMap<&'static str, &'static str>);
impl EnvMap for Env {
    fn var(&self, name: &str) -> Option<&str> {
        self.0.get(name).copied()
    }
    fn names(&self) -> Vec<&str> {
        self.0.keys().copied().collect()
    }
}

#[test]
fn the_bootstrap_policy_comes_from_the_environment_alone() {
    let unset = bootstrap(&Env(HashMap::new()));
    assert_eq!(unset, Ok(LocalFs::default()));
    let skip = bootstrap(&Env(HashMap::from([("AWS_CLI_FILE_SYMLINKS", "skip")])));
    let skip = skip.map(|fs| fs.policy().symlinks());
    assert_eq!(skip, Ok(localfs::SymlinkMode::Skip));
    assert!(bootstrap(&Env(HashMap::from([("AWS_CLI_FILE_SYMLINKS", "x")]))).is_err());
}

#[test]
fn config_and_parameter_reads_match_the_std_seams() -> Result<(), Box<dyn std::error::Error>> {
    let path = std::env::current_exe()?;
    let ours = ConfigFiles::default().metadata(&path)?;
    let theirs = awscli_config::StdFs.metadata(&path)?;
    assert_eq!((ours.kind, ours.len), (theirs.kind, theirs.len));
    let missing = path.with_extension("missing-for-localfs");
    let ours = ConfigFiles::default()
        .open(&missing)
        .err()
        .ok_or("opened")?;
    let theirs = awscli_config::StdFs.open(&missing).err().ok_or("opened")?;
    assert_eq!(ours, theirs);
    let std_params = awscli_argparse::unpack::FsParamfiles;
    let ours = ParamFiles::default().read(&path, 16)?;
    assert_eq!(ours, std_params.read(&path, 16)?);
    assert_eq!(ParamFiles::default().kind(&path)?, std_params.kind(&path)?);
    Ok(())
}
