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
"""Customer email templates: the flow allowlist, validation and built-in bodies.

Templates are HTML bodies that override the built-in auth emails, one file per
flow at ``email-templates/<flow>.html`` in the project, plus one per language a
flow is translated into at ``email-templates/<flow>.<locale>.html``, and are part
of the auth configuration. The service applies them only with :data:`SMTP_MEMBER`
set, the app's own SMTP server. This module is target-agnostic and output-agnostic (it returns
problems and data, never touches an output sink) and backs
``aws amplifygen3 templates scaffold`` / ``validate``
(:mod:`amplifygen3.templates`):

* the six auth flows and each flow's CLOSED variable allowlist, kept in
  lockstep with the flows and variables the backend accepts;
* :func:`validate_template`, which checks a body has every REQUIRED variable
  and no unknown ``{{placeholder}}`` -- the same rules the server applies;
* the built-in HTML bodies ``scaffold`` writes, so a customer starts from a
  working template rather than a blank file;
* :func:`load_email_templates`, which reads the present template files into a
  ``{flow: body}`` map.

The placeholder syntax is a CLOSED set (``{{camelCaseVar}}``), not a template
engine, so validation is set-membership, not expression parsing.
"""

from pathlib import Path
from typing import NamedTuple, Optional

from awscli.customizations.amplifygen3 import _localfs

__all__ = [
    'FLOW_SPECS',
    'TEMPLATES_DIRNAME',
    'TEMPLATE_FLOWS',
    'TEMPLATE_LOCALES',
    'TemplateName',
    'builtin_templates',
    'deploy_problems',
    'load_email_templates',
    'sends_custom_smtp',
    'unused_templates_warning',
    'template_name',
    'templates_dir',
    'validate_template',
]

# The directory (relative to the project root) that holds the per-flow template files.
# One file per flow: `email-templates/<flow>.html`, beside the project's amplify.jsonc.
TEMPLATES_DIRNAME = "email-templates"


class FlowSpec(NamedTuple):
    """One flow's variable allowlist + the default subject a scaffolded template uses."""

    required: tuple  # variables a customized template MUST reference
    optional: tuple  # additional variables it MAY reference (appName is optional everywhere)
    default_subject: str


# Flow key -> spec. The keys are the model `TemplateFlow` enum wire values and the file
# basenames (`email-templates/<flow>.html`). Variable names are camelCase and
# conventional, named per-flow by meaning (resetUrl vs magicLinkUrl) rather than one
# generic `url`. `appName` is optional for every flow.
FLOW_SPECS: dict[str, FlowSpec] = {
    "verification": FlowSpec(
        ("confirmationUrl",), ("appName",), "Verify your email"
    ),
    "resetPassword": FlowSpec(
        ("resetUrl",), ("appName",), "Reset your password"
    ),
    "magicLink": FlowSpec(
        ("magicLinkUrl",), ("appName",), "Your sign-in link"
    ),
    "emailOtp": FlowSpec(("otp",), ("appName",), "Your one-time code"),
    "changeEmail": FlowSpec(
        ("confirmationUrl", "newEmail"),
        ("appName",),
        "Confirm your email change",
    ),
    "deleteUser": FlowSpec(
        ("confirmationUrl",), ("appName",), "Confirm account deletion"
    ),
}

# Stable order for scaffolding and validation output.
TEMPLATE_FLOWS = tuple(FLOW_SPECS.keys())

# The languages a template may be written in, as `email-templates/<flow>.<locale>.html` beside the
# flow's `<flow>.html`: the languages the service can send its auth emails in (the BetterAuth i18n
# plugin's locales), lowercase two-letter codes. Kept equal to the list the service accepts; a file
# naming any other locale fails the deployment.
TEMPLATE_LOCALES = (
    "ar",
    "bn",
    "de",
    "en",
    "es",
    "fa",
    "fr",
    "hi",
    "id",
    "it",
    "ja",
    "ko",
    "nl",
    "pl",
    "pt",
    "ru",
    "sv",
    "th",
    "tr",
    "uk",
    "vi",
    "zh",
)


class TemplateName(NamedTuple):
    """A template file's flow, and its locale (`None` for the flow's `<flow>.html`)."""

    flow: str
    locale: Optional[str]

    @property
    def stem(self) -> str:
        """The name the service stores it under, without `.html` (the locale lowercase)."""
        return f"{self.flow}.{self.locale}" if self.locale else self.flow


# Where amplify.jsonc turns on the customer's own SMTP server. The service applies an app's
# templates only then; without it every auth email is the built-in one and the files do nothing.
SMTP_MEMBER = "backend.auth.platform.customEmail.smtp"


def _sets_smtp(node) -> bool:
    """Whether ``node``, a parsed amplify.jsonc or an ``env.<name>`` block, sets :data:`SMTP_MEMBER`."""
    for key in SMTP_MEMBER.split("."):
        if not isinstance(node, dict):
            return False
        node = node.get(key)
    return isinstance(node, dict)


def sends_custom_smtp(config_data, environment=None) -> bool:
    """Whether ``config_data``, a parsed amplify.jsonc (or None), sets :data:`SMTP_MEMBER`.

    Without ``environment`` only the root block counts. With one, the root block counts and so does
    ``env.<environment>``, which the service reads first for that environment.
    """
    if _sets_smtp(config_data):
        return True
    if environment is None or not isinstance(config_data, dict):
        return False
    environments = config_data.get("env")
    return isinstance(environments, dict) and _sets_smtp(
        environments.get(environment)
    )


def environment_names(config_data) -> list:
    """The environments named under ``env`` in a parsed amplify.jsonc (or None), in file order."""
    environments = (
        config_data.get("env") if isinstance(config_data, dict) else None
    )
    return list(environments) if isinstance(environments, dict) else []


def smtp_coverage(config_data):
    """Where the service will apply the templates, as ``(used, unused_in)``.

    ``used`` is whether any environment sends through the app's own SMTP server. ``unused_in`` lists
    the environments named under ``env`` that do not, and is empty when the root block sets it: the
    root covers every environment. When nothing sets it, ``used`` is False and ``unused_in`` is
    every environment named under ``env``.
    """
    if sends_custom_smtp(config_data):
        return True, []
    names = environment_names(config_data)
    served = [name for name in names if sends_custom_smtp(config_data, name)]
    return bool(served), [name for name in names if name not in served]


def unused_templates_warning(shown_dir: str, environments=None) -> str:
    """The warning for templates in ``shown_dir`` that the service will not use (no custom SMTP).

    With ``environments``, the warning is for those environments only, because others do send
    through the app's own SMTP server.
    """
    if not environments:
        return (
            f"Warning: the email templates in {shown_dir}/ are not used: the service applies them "
            f"only when amplify.jsonc sets {SMTP_MEMBER}. Without it, the built-in emails are sent.\n"
        )
    noun = "environment" if len(environments) == 1 else "environments"
    names = (
        ", ".join(environments[:-1]) + " and " + environments[-1]
        if len(environments) > 1
        else environments[0]
    )
    return (
        f"Warning: the email templates in {shown_dir}/ are not used in the {names} "
        f"{noun}: the service applies them only when amplify.jsonc sets {SMTP_MEMBER} at the root or "
        f"as env.<name>.{SMTP_MEMBER}. Without it, the built-in emails are sent there.\n"
    )


def templates_warning(shown_dir: str, config_data, environments=None) -> str:
    """The warning due for ``config_data`` (a parsed amplify.jsonc or None), or "" when none is.

    The root block covers every environment, so it silences the warning. Otherwise each
    environment's own block counts: when none sets SMTP the warning is the whole app's, and
    when some do it names the ones that do not. ``environments`` limits the judgement to those
    (``deploy`` judges the one it deploys to); an environment ``env`` does not name falls back to
    the root block, which has no SMTP here.
    """
    if sends_custom_smtp(config_data):
        return ""
    used, unused_in = smtp_coverage(config_data)
    if not used:
        return unused_templates_warning(shown_dir)
    if environments is not None:
        named = environment_names(config_data)
        unused_in = [
            name
            for name in environments
            if name in unused_in or name not in named
        ]
    return unused_templates_warning(shown_dir, unused_in) if unused_in else ""


def template_name(file_name: str) -> Optional[TemplateName]:
    """`<flow>.html` or `<flow>.<locale>.html` as a :class:`TemplateName`, else `None`.

    The flow and the `.html` must match exactly; the locale is one of
    :data:`TEMPLATE_LOCALES` in any case (`verification.FR.html` is `fr`), as the service reads it.
    """
    if not file_name.endswith(".html"):
        return None
    flow, dot, locale = file_name[: -len(".html")].partition(".")
    if flow not in FLOW_SPECS:
        return None
    if not dot:
        return TemplateName(flow, None)
    # ASCII only, as the service matches: `str.lower` folds some non-ASCII letters to ASCII ones.
    if not locale.isascii() or locale.lower() not in TEMPLATE_LOCALES:
        return None
    return TemplateName(flow, locale.lower())


# The whitespace the service trims: the set JavaScript's `trim` and `\s` take (Unicode White_Space
# except U+0085, plus U+FEFF, the byte-order mark an editor saving "UTF-8 with BOM" writes first).
# Python's `str.strip` and `\s` differ from it, so a template would read differently here.
_JS_WHITESPACE = (
    "\t\n\x0b\x0c\r \xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008"
    "\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
)
# The same set without the line breaks, which end the subject directive's line.
_JS_LINE_WHITESPACE = _JS_WHITESPACE.replace("\n", "").replace("\r", "")

_SUBJECT_MARKER = "{{!subject:"


def _split_subject_directive(body: str) -> tuple:
    """`(subject, rest)`: a leading `{{!subject: ...}}` line split from the body.

    The anchor is the true first line (leading whitespace other than CR and LF is skipped, a
    byte-order mark included). A first line that opens with `{{!subject:` is always the directive
    and is dropped from the body; its subject is the text up to the line's LAST `}}` (so it may
    hold `{{var}}` placeholders), or `None` when the line does not end with `}}`. A body whose first
    line does not open with the marker has no directive.
    """
    lead = body.lstrip(_JS_LINE_WHITESPACE)
    if not lead.startswith(_SUBJECT_MARKER):
        return None, body
    line, _, rest = lead[len(_SUBJECT_MARKER) :].partition("\n")
    line = line.rstrip(_JS_WHITESPACE)
    subject = line[:-2].strip(_JS_WHITESPACE) if line.endswith("}}") else None
    return subject, rest


def _referenced_vars(body: str) -> list:
    """Every distinct placeholder in a body, in first-seen order.

    A placeholder is the inner text of a `{{...}}` that holds no other brace, trimmed of
    :data:`_JS_WHITESPACE`; empty braces are none. The match is LOOSE (any brace-free text, not
    only camelCase), so a typo such as `{{reset_url}}` is a placeholder and then refused as an
    unknown variable instead of being silently kept.
    """
    found: list = []
    seen: set = set()
    rest = body
    while True:
        open_at = rest.find("{{")
        if open_at < 0:
            return found
        inner = rest[open_at + 2 :]
        close = next((i for i, c in enumerate(inner) if c in "{}"), -1)
        if close >= 0 and inner.startswith("}}", close):
            name = inner[:close].strip(_JS_WHITESPACE)
            if name and name not in seen:
                seen.add(name)
                found.append(name)
            rest = inner[close + 2 :]
        else:
            # No placeholder starts at this `{{`, but one may at the next brace, as in `{{{name}}`.
            rest = rest[open_at + 1 :]


def allowed_vars(flow: str) -> set:
    """Every variable a flow allows (required + optional)."""
    spec = FLOW_SPECS[flow]
    return set(spec.required) | set(spec.optional)


def validate_template(flow: str, body: str) -> list[str]:
    """Validate one template body against its flow's closed allowlist.

    Returns a list of human-readable problems, empty when valid. Enforces both halves of
    the contract the service also checks: every REQUIRED variable is present, and
    no referenced variable is outside the flow's allowlist (typos, cross-flow variables,
    and unsupported names are rejected).
    """
    if flow not in FLOW_SPECS:
        return [
            f'"{flow}" is not a known template flow; allowed: {", ".join(TEMPLATE_FLOWS)}'
        ]

    problems: list[str] = []
    # Split off the leading subject directive, keeping the subject so its variables are checked
    # too (it is rendered with the same placeholders).
    subject, rest = _split_subject_directive(body)
    referenced = _referenced_vars(rest)
    allowed = allowed_vars(flow)

    for req in FLOW_SPECS[flow].required:
        if req not in referenced:
            problems.append(
                f'template "{flow}" is missing the required variable {{{{{req}}}}}'
            )
    for used in sorted(referenced):
        if used not in allowed:
            allowed_list = ", ".join(sorted(allowed))
            problems.append(
                f'template "{flow}" references unknown variable {{{{{used}}}}}; '
                f"allowed: {allowed_list}"
            )
    # The subject is rendered with the same placeholders; reject unknown/cross-flow vars
    # there too (only unknown-variable applies -- a subject need not carry the required
    # action variable).
    if subject is not None:
        for used in sorted(_referenced_vars(subject)):
            if used not in allowed:
                allowed_list = ", ".join(sorted(allowed))
                problems.append(
                    f'template "{flow}" subject references unknown variable {{{{{used}}}}}; '
                    f"allowed: {allowed_list}"
                )
    return problems


# The service's built-in English emails (their layout, wording and button), with each value as the
# flow's `{{variable}}`, kept in step with the service's by hand. The service HTML-escapes
# every value it puts into a template, as it does for its own emails, so the markup matches.
_FOOTER = "Sent by {{appName}}. If you didn't request this, you can ignore this email."
_PASTE_LINK = "Or paste this link into your browser:"

# flow -> (heading, body paragraph HTML, link variable, button label); `emailOtp` has no link.
_BUILTIN_PARTS: dict[str, tuple] = {
    "verification": (
        "Verify your email",
        "<p>Confirm your email address to finish setting up your account.</p>",
        "confirmationUrl",
        "Verify email",
    ),
    "resetPassword": (
        "Reset your password",
        "<p>We received a request to reset your password.</p>",
        "resetUrl",
        "Reset password",
    ),
    "magicLink": (
        "Sign in to {{appName}}",
        "<p>Click below to sign in. This link can only be used once.</p>",
        "magicLinkUrl",
        "Sign in",
    ),
    "emailOtp": (
        "Your one-time code",
        "<p>Use this code to continue:</p>\n"
        '  <p style="font-size:28px;font-weight:700;letter-spacing:4px">{{otp}}</p>\n'
        "  <p style=\"color:#888;font-size:12px\">This code expires shortly. Don't share it with anyone.</p>",
        None,
        None,
    ),
    "changeEmail": (
        "Confirm your email change",
        "<p>Confirm changing your account email to <strong>{{newEmail}}</strong>.</p>",
        "confirmationUrl",
        "Confirm change",
    ),
    "deleteUser": (
        "Confirm account deletion",
        "<p>Confirm that you want to permanently delete your account. This cannot be undone.</p>",
        "confirmationUrl",
        "Delete my account",
    ),
}


def _builtin_body(flow: str) -> str:
    """The HTML body ``templates scaffold`` writes for `flow`: the service's built-in English email.

    The same layout, wording and link as the email the service sends when the app has no
    template for the flow (`_BUILTIN_PARTS`), so a customer edits the email their users get today.
    It references exactly the flow's required variables plus ``appName``, and carries a
    ``{{!subject: ...}}`` line with the built-in subject, so it passes `validate_template`.
    """
    heading, body, link_var, button = _BUILTIN_PARTS[flow]
    action = ""
    if link_var is not None:
        action = (
            f'\n  <p><a href="{{{{{link_var}}}}}">{button}</a></p>'
            f'<p style="color:#888;font-size:12px">{_PASTE_LINK}<br />{{{{{link_var}}}}}</p>'
        )
    return (
        f"{{{{!subject: {FLOW_SPECS[flow].default_subject}}}}}\n"
        '<div style="font-family:system-ui,sans-serif;max-width:480px;margin:0 auto">\n'
        f"  <h2>{heading}</h2>\n"
        f"  {body}{action}\n"
        '  <hr style="border:none;border-top:1px solid #eee;margin:24px 0" />\n'
        f'  <p style="color:#888;font-size:12px">{_FOOTER}</p>\n'
        "</div>\n"
    )


def builtin_templates() -> dict[str, str]:
    """The built-in HTML body for every flow, keyed by flow (scaffold source)."""
    return {flow: _builtin_body(flow) for flow in TEMPLATE_FLOWS}


def templates_dir(project_dir: Optional[Path] = None) -> Path:
    """The project's templates directory (`<project>/email-templates/`)."""
    base = project_dir or Path.cwd()
    return base / TEMPLATES_DIRNAME


def load_email_templates(project_dir: Optional[Path] = None) -> dict[str, str]:
    """Read every present template file into a `{name: body}` map.

    `name` is the file's name without `.html`, as written: `<flow>` or `<flow>.<locale>`
    (:func:`template_name`). A flow whose file is absent is simply omitted -- the service keeps the
    built-in for it. Only template files are read (an unrelated `.html` in the directory is
    ignored; :func:`deploy_problems` reports it). Does NOT validate here; callers run
    :func:`validate_template` so a problem is reported through the command's own error path.
    """
    directory = templates_dir(project_dir)
    templates: dict[str, str] = {}
    fs = _localfs.localfs()
    if not fs.is_dir(directory):
        return templates
    for path in sorted(directory / name for name in fs.list_dir(directory)):
        if template_name(path.name) and fs.is_file(path):
            templates[path.name[: -len(".html")]] = _localfs.read_text(
                fs, path, encoding="utf-8"
            )
    return templates


def deploy_problems(directory: Path) -> list[str]:
    """The files in `directory` that ``deploy`` refuses to upload as templates, empty when none.

    ``deploy`` uploads every ``.html`` file directly in the project's ``email-templates/``, and
    the service sets the branch's templates to exactly those, refusing the deployment when one is
    not named after a flow (``<flow>.html``, or ``<flow>.<locale>.html`` for a locale in
    :data:`TEMPLATE_LOCALES`), or when two name the same template (``verification.fr.html`` and
    ``verification.FR.html``). A symlink is refused too: the upload could leave it
    out, and the service would then drop that flow's template. The template bodies are left to the
    service, whose rules decide what it accepts. Other files and subfolders are not templates and
    are not checked.
    """
    problems: list[str] = []
    seen: dict[str, str] = {}
    # Left on pathlib: callers (and tests) pass any object with iterdir(),
    # and LocalFS lists names (list_dir) or DirEntry objects (scandir),
    # not Paths.
    for path in sorted(directory.iterdir()):
        # Any case: the upload sends `verification.HTML` too, and the service refuses it.
        if not path.name.lower().endswith(".html") or (
            path.is_dir() and not path.is_symlink()
        ):
            continue
        if path.is_symlink():
            problems.append(
                f"{TEMPLATES_DIRNAME}/{path.name} is a symlink: replace it with the file itself"
            )
            continue
        name = template_name(path.name)
        if name is None:
            problems.append(
                f"{TEMPLATES_DIRNAME}/{path.name} is not an email template: name each file "
                f"<flow>.html, or <flow>.<locale>.html for a language, with flow one of "
                f"{', '.join(TEMPLATE_FLOWS)} and locale one of {', '.join(TEMPLATE_LOCALES)}"
            )
        elif name.stem in seen:
            problems.append(
                f"{TEMPLATES_DIRNAME}/{path.name} and {TEMPLATES_DIRNAME}/{seen[name.stem]} are "
                f"the same template ({name.stem}): keep one"
            )
        else:
            seen[name.stem] = path.name
    return problems
