# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import re

from lint.core import RegexRule, register


@register
class RegionNotDerivedFromAz(RegexRule):
    id = 'region-not-derived-from-az'
    title = 'Do not derive a region by slicing an availability-zone name'
    rationale = (
        '`availability_zone[:-1]` is wrong for Local Zones and Wavelength '
        'zones (us-east-1-atl-2a gives us-east-1-atl-2). PR 10843 '
        '(changelog 2.39.7, IMDS) replaced exactly this in '
        'InstanceMetadataRegionFetcher with a read of '
        'latest/meta-data/placement/region. This is a regression guard '
        'for that fix; it has 0 hits on the current tree.'
    )
    evidence_prs = (10843,)
    scope = ('awscli/**/*.py',)
    exclude = ('awscli/botocore/data/**',)
    diff_only = False
    fix = (
        'read the region from IMDS latest/meta-data/placement/region or '
        'from the partition data'
    )
    pattern = re.compile(
        r'(?i)(?:availability_?zone|\baz\b|zone)\w*(?:[\'"]\])?'
        r'\s*\[\s*:\s*-\s*1\s*\]'
        r'|placement/availability-zone[\'"/]'
    )
    message = 'region derived from an availability zone: `{match}`'
