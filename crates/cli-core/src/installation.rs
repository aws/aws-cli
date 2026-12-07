//! The entrypoint fills [`Installation`] from the payload and cli-data; this
//! crate reads neither.
use std::path::Path;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Installation<'a> {
    /// Whether the payload embeds botocore's bundle; a system-payload build
    /// packs only the endpoint models.
    pub embedded_trust: bool,
    pub ca_bundle: Option<Replacement<'a>>,
    pub distribution_source: &'a str,
    pub user_agent_metadata: &'a [String],
}

impl Installation<'static> {
    /// An embedded-payload build with no install data.
    pub const EMBEDDED: Self = Self {
        embedded_trust: true,
        ca_bundle: None,
        distribution_source: "other",
        user_agent_metadata: &[],
    };
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Replacement<'a> {
    pub path: &'a Path,
    pub contents: &'a [u8],
}
