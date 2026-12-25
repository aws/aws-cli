# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"). You
# may not use this file except in compliance with the License. A copy of
# the License is located at
#
#     http://aws.amazon.com/apache2.0/
#
# or in the "license" file accompanying this file. This file is
# distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF
# ANY KIND, either express or implied. See the License for the specific
# language governing permissions and limitations under the License.
"""Unit tests for :mod:`amplifygen3.backend_core.email_templates`."""

import os
import tempfile
import unittest
from pathlib import Path, PurePosixPath

from awscli.customizations.amplifygen3.backend_core.email_templates import (
    deploy_problems,
    FLOW_SPECS,
    TEMPLATE_FLOWS,
    TEMPLATE_LOCALES,
    TemplateName,
    builtin_templates,
    load_email_templates,
    template_name,
    environment_names,
    sends_custom_smtp,
    smtp_coverage,
    templates_warning,
    unused_templates_warning,
    validate_template,
)


class TestValidateTemplate(unittest.TestCase):
    def test_valid_verification_passes(self):
        self.assertEqual(
            validate_template(
                'verification', '<a href="{{confirmationUrl}}">v</a>'
            ),
            [],
        )

    def test_app_name_allowed_everywhere(self):
        self.assertEqual(
            validate_template(
                'resetPassword', "{{appName}} <a href='{{resetUrl}}'>r</a>"
            ),
            [],
        )

    def test_missing_required_is_reported(self):
        problems = validate_template('verification', '<p>no link</p>')
        self.assertTrue(
            any('confirmationUrl' in p and 'missing' in p for p in problems)
        )

    def test_unknown_variable_is_reported(self):
        problems = validate_template(
            'verification', '<a href="{{confirmationUrl}}">v</a>{{nope}}'
        )
        self.assertTrue(any('nope' in p and 'allowed' in p for p in problems))

    def test_malformed_token_is_unknown_not_ignored(self):
        problems = validate_template('resetPassword', '{{reset_url}}')
        self.assertTrue(any('reset_url' in p for p in problems))

    def test_cross_flow_variable_is_unknown(self):
        problems = validate_template(
            'verification', '<a href="{{confirmationUrl}}">v</a>{{resetUrl}}'
        )
        self.assertTrue(any('resetUrl' in p for p in problems))

    def test_change_email_requires_both(self):
        self.assertNotEqual(
            validate_template(
                'changeEmail', '<a href="{{confirmationUrl}}">c</a>'
            ),
            [],
        )
        self.assertEqual(
            validate_template(
                'changeEmail',
                "{{newEmail}} <a href='{{confirmationUrl}}'>c</a>",
            ),
            [],
        )

    def test_subject_directive_is_stripped(self):
        body = '{{!subject: Verify your email}}\n<a href="{{confirmationUrl}}">v</a>'
        self.assertEqual(validate_template('verification', body), [])

    def test_subject_variables_are_checked(self):
        body = '{{!subject: Hi {{newEmail}}}}\n<a href="{{confirmationUrl}}">v</a>'
        problems = validate_template('verification', body)
        self.assertTrue(
            any('subject' in p and 'newEmail' in p for p in problems)
        )

    def test_unknown_flow_is_reported(self):
        self.assertNotEqual(validate_template('notAFlow', 'x'), [])


class TestBuiltinTemplates(unittest.TestCase):
    def test_every_flow_has_a_valid_builtin(self):
        builtins = builtin_templates()
        self.assertEqual(set(builtins), set(TEMPLATE_FLOWS))
        for flow, body in builtins.items():
            self.assertEqual(validate_template(flow, body), [], flow)

    def test_builtin_references_each_required_var(self):
        builtins = builtin_templates()
        for flow, spec in FLOW_SPECS.items():
            for req in spec.required:
                self.assertIn('{{' + req + '}}', builtins[flow])


class TestLoad(unittest.TestCase):
    def setUp(self):
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)

    def tearDown(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def test_load_reads_only_present_known_flows(self):
        tdir = Path('email-templates')
        tdir.mkdir()
        (tdir / 'verification.html').write_text('V')
        (tdir / 'unrelated.html').write_text('X')  # not a known flow
        self.assertEqual(load_email_templates(), {'verification': 'V'})

    def test_load_empty_when_no_directory(self):
        self.assertEqual(load_email_templates(), {})

    def test_load_reads_locale_templates_by_their_file_name(self):
        tdir = Path('email-templates')
        tdir.mkdir()
        (tdir / 'verification.html').write_text('V')
        (tdir / 'verification.FR.html').write_text('F')
        (tdir / 'verification.xx.html').write_text('X')  # not a listed locale
        self.assertEqual(
            load_email_templates(),
            {'verification': 'V', 'verification.FR': 'F'},
        )


class TestTemplateName(unittest.TestCase):
    def test_a_flow_with_an_optional_listed_locale(self):
        self.assertEqual(
            template_name('verification.html'),
            TemplateName('verification', None),
        )
        self.assertEqual(
            template_name('resetPassword.zh.html'),
            TemplateName('resetPassword', 'zh'),
        )
        # The locale matches in any case and is stored lowercase.
        self.assertEqual(
            template_name('magicLink.DE.html').stem, 'magicLink.de'
        )

    def test_anything_else_is_not_a_template(self):
        for name in (
            'Verification.html',
            'welcome.html',
            'verification.xx.html',
            'verification.pt-br.html',
            'verification.fr.v2.html',
            'verification..html',
            'verification.HTML',
            '.html',
            'verification',
            'verification.\u212ao.html',  # KELVIN SIGN lowercases to an ASCII k
        ):
            self.assertIsNone(template_name(name), name)

    def test_every_flow_and_locale_round_trips(self):
        for flow in TEMPLATE_FLOWS:
            for locale in (None,) + TEMPLATE_LOCALES:
                name = TemplateName(flow, locale)
                self.assertEqual(template_name(f'{name.stem}.html'), name)


class _Entry(PurePosixPath):
    """A directory entry that is a plain file, for a listing no disk holds."""

    def is_dir(self):
        return False

    def is_symlink(self):
        return False


class _Listing:
    """A directory holding exactly these file names, whatever the filesystem.

    For names that differ only in case: they are two files on a case-sensitive
    filesystem (Linux) and one file on a case-insensitive one (macOS, Windows),
    so a test cannot create both on disk everywhere.
    """

    def __init__(self, *names):
        self._names = names

    def iterdir(self):
        return iter(_Entry(name) for name in self._names)


class TestDeployProblems(unittest.TestCase):
    """What ``deploy`` refuses before it uploads a project's email templates."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _write(self, name, body):
        (self.dir / name).write_text(body, encoding="utf-8")

    def test_valid_templates_have_no_problems(self):
        self._write("verification.html", "<a href='{{confirmationUrl}}'>v</a>")
        self._write("notes.txt", "not a template")
        self.assertEqual(deploy_problems(self.dir), [])

    def test_an_unknown_flow_is_a_problem(self):
        self._write("welcome.html", "hi")
        problems = deploy_problems(self.dir)
        self.assertEqual(len(problems), 1)
        self.assertIn(
            "email-templates/welcome.html is not an email template",
            problems[0],
        )

    def test_a_template_body_is_left_to_the_service(self):
        # A byte-order mark before the subject line, which the service accepts.
        self._write(
            "resetPassword.html",
            "\ufeff{{!subject: Reset}}\n<p>{{resetUrl}}</p>",
        )
        self._write("magicLink.html", "<p>no link</p>")
        self.assertEqual(deploy_problems(self.dir), [])

    def test_an_upper_case_extension_is_a_problem(self):
        self._write("verification.HTML", "{{confirmationUrl}}")
        problems = deploy_problems(self.dir)
        self.assertEqual(len(problems), 1)
        self.assertIn(
            "email-templates/verification.HTML is not an email template",
            problems[0],
        )

    def test_a_file_named_only_html_is_a_problem(self):
        self._write(".html", "x")
        problems = deploy_problems(self.dir)
        self.assertEqual(len(problems), 1)
        self.assertIn(
            "email-templates/.html is not an email template", problems[0]
        )

    def test_a_template_in_a_listed_locale_is_no_problem(self):
        self._write("verification.html", "{{confirmationUrl}}")
        self._write("verification.fr.html", "{{confirmationUrl}}")
        self._write("resetPassword.ZH.html", "{{resetUrl}}")
        self.assertEqual(deploy_problems(self.dir), [])

    def test_an_unlisted_locale_is_a_problem(self):
        self._write("verification.xx.html", "{{confirmationUrl}}")
        problems = deploy_problems(self.dir)
        self.assertEqual(len(problems), 1)
        self.assertIn(
            "email-templates/verification.xx.html is not an email template",
            problems[0],
        )
        self.assertIn("<flow>.<locale>.html", problems[0])
        self.assertIn("fr, hi", problems[0])

    def test_two_files_naming_one_template_are_a_problem(self):
        # The locale is read in any case, so these name the same template. They
        # are two files only on a case-sensitive filesystem: see _Listing.
        problems = deploy_problems(
            _Listing("verification.FR.html", "verification.fr.html")
        )
        self.assertEqual(len(problems), 1)
        self.assertIn("the same template (verification.fr)", problems[0])
        self.assertIn("verification.FR.html", problems[0])
        self.assertIn("verification.fr.html", problems[0])

    def test_different_templates_are_not_the_same_template(self):
        self.assertEqual(
            deploy_problems(
                _Listing(
                    "verification.html",
                    "verification.fr.html",
                    "verification.hi.html",
                )
            ),
            [],
        )

    def test_a_symlinked_template_is_a_problem(self):
        # The target sits outside self.dir (which deploy_problems scans), in a
        # folder of this test's own.
        with tempfile.TemporaryDirectory() as ext:
            target = Path(ext) / "shared-verification.html"
            target.write_text("{{confirmationUrl}}", encoding="utf-8")
            (self.dir / "verification.html").symlink_to(target)
            problems = deploy_problems(self.dir)
        self.assertEqual(len(problems), 1)
        self.assertIn("verification.html is a symlink", problems[0])


class TestSendsCustomSmtp(unittest.TestCase):
    def test_only_an_smtp_object_under_backend_auth_platform_custom_email_counts(
        self,
    ):
        smtp = {"host": "smtp.example.com", "port": 587}
        self.assertTrue(
            sends_custom_smtp(
                {
                    "backend": {
                        "auth": {"platform": {"customEmail": {"smtp": smtp}}}
                    }
                }
            )
        )
        for config in (
            None,
            {},
            {"backend": None},
            {"backend": {"auth": {}}},
            {"backend": {"auth": {"platform": {"customEmail": {}}}}},
            {
                "backend": {
                    "auth": {"platform": {"customEmail": {"smtp": None}}}
                }
            },
            {
                "backend": {
                    "auth": {
                        "platform": {
                            "customEmail": {"smtp": "smtp.example.com"}
                        }
                    }
                }
            },
            {"platform": {"customEmail": {"smtp": smtp}}},
        ):
            self.assertFalse(sends_custom_smtp(config), config)

    def test_the_warning_names_the_folder_and_the_member(self):
        warning = unused_templates_warning("email-templates")
        self.assertIn("email-templates/", warning)
        self.assertIn("backend.auth.platform.customEmail.smtp", warning)
        self.assertTrue(warning.endswith("\n"))


_SMTP = {
    "platform": {
        "customEmail": {"smtp": {"host": "smtp.example.com", "port": 587}}
    }
}


def _with_smtp():
    return {"backend": {"auth": _SMTP}}


class TestSmtpPerEnvironment(unittest.TestCase):
    """The service reads ``env.<name>.backend.auth`` for that environment, so SMTP set only there counts."""

    def test_an_environment_block_counts_for_that_environment_only(self):
        config = {"env": {"preview": _with_smtp(), "production": {}}}
        self.assertTrue(sends_custom_smtp(config, "preview"))
        self.assertFalse(sends_custom_smtp(config, "production"))
        self.assertFalse(sends_custom_smtp(config, "unlisted"))

    def test_without_an_environment_only_the_root_counts(self):
        config = {"env": {"preview": _with_smtp()}}
        self.assertFalse(sends_custom_smtp(config))

    def test_the_root_covers_every_environment(self):
        config = {**_with_smtp(), "env": {"preview": {}}}
        self.assertTrue(sends_custom_smtp(config, "preview"))
        self.assertTrue(sends_custom_smtp(config, "unlisted"))

    def test_malformed_environment_blocks_are_not_smtp(self):
        for config in (
            {"env": None},
            {"env": []},
            {"env": {"preview": None}},
            {"env": {"preview": "x"}},
            {
                "env": {
                    "preview": {
                        "backend": {
                            "auth": {
                                "platform": {"customEmail": {"smtp": "h"}}
                            }
                        }
                    }
                }
            },
        ):
            self.assertFalse(sends_custom_smtp(config, "preview"), config)

    def test_environment_names_keep_file_order(self):
        self.assertEqual(
            environment_names({"env": {"b": {}, "a": {}}}), ["b", "a"]
        )
        for config in (None, {}, {"env": None}, {"env": []}):
            self.assertEqual(environment_names(config), [], config)

    def test_coverage(self):
        for config, expected in (
            (None, (False, [])),
            ({}, (False, [])),
            (
                {"env": {"preview": {}, "production": {}}},
                (False, ["preview", "production"]),
            ),
            (
                {"env": {"preview": _with_smtp(), "production": {}}},
                (True, ["production"]),
            ),
            (
                {"env": {"preview": _with_smtp(), "production": _with_smtp()}},
                (True, []),
            ),
            (
                {**_with_smtp(), "env": {"preview": {}, "production": {}}},
                (True, []),
            ),
        ):
            self.assertEqual(smtp_coverage(config), expected, config)


class TestTemplatesWarning(unittest.TestCase):
    """One warning, as the whole app's or naming the environments that lack SMTP."""

    def test_the_root_block_means_no_warning(self):
        self.assertEqual(
            templates_warning(
                "email-templates", {**_with_smtp(), "env": {"preview": {}}}
            ),
            "",
        )

    def test_no_smtp_anywhere_is_the_whole_app_warning(self):
        for config in (None, {}, {"env": {"preview": {}, "production": {}}}):
            self.assertEqual(
                templates_warning("email-templates", config),
                unused_templates_warning("email-templates"),
                config,
            )

    def test_every_environment_with_its_own_smtp_means_no_warning(self):
        config = {"env": {"preview": _with_smtp(), "production": _with_smtp()}}
        self.assertEqual(templates_warning("email-templates", config), "")

    def test_some_environments_without_smtp_are_named(self):
        config = {
            "env": {"preview": _with_smtp(), "staging": {}, "production": {}}
        }
        warning = templates_warning("email-templates", config)
        self.assertIn(
            "not used in the staging and production environments", warning
        )
        self.assertNotIn("preview", warning)
        self.assertIn("backend.auth.platform.customEmail.smtp", warning)
        self.assertTrue(warning.endswith("\n"))

    def test_one_environment_reads_in_the_singular(self):
        config = {"env": {"preview": _with_smtp(), "production": {}}}
        warning = templates_warning("email-templates", config)
        self.assertIn("not used in the production environment:", warning)

    def test_judging_one_environment_ignores_the_others(self):
        config = {"env": {"preview": _with_smtp(), "production": {}}}
        self.assertEqual(
            templates_warning("email-templates", config, ["preview"]), ""
        )
        self.assertIn(
            "not used in the production environment:",
            templates_warning("email-templates", config, ["production"]),
        )

    def test_an_environment_env_does_not_name_falls_back_to_the_root_which_has_none(
        self,
    ):
        config = {"env": {"preview": _with_smtp()}}
        self.assertIn(
            "not used in the staging environment:",
            templates_warning("email-templates", config, ["staging"]),
        )

    def test_the_root_covers_an_environment_env_does_not_name(self):
        self.assertEqual(
            templates_warning("email-templates", _with_smtp(), ["staging"]), ""
        )

    def test_judging_one_environment_when_nothing_sets_smtp_is_the_whole_app_warning(
        self,
    ):
        config = {"env": {"preview": {}, "production": {}}}
        self.assertEqual(
            templates_warning("email-templates", config, ["preview"]),
            unused_templates_warning("email-templates"),
        )
