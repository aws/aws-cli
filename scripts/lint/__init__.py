# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Deterministic, diff-aware lint framework for the AWS CLI v2 repo.

The rules encode review preferences learned from past pull requests so
that a change can fail fast, before a human reviewer has to say it.
Run ``python scripts/lint/run.py --help`` for usage, and see
``scripts/lint/README.md`` for how to add a rule.

The linter is stdlib-only and must stay compatible with Python 3.9.
"""
