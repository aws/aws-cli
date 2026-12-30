Contributing
============

We work hard to provide a high-quality and useful command line interface, and
we greatly value feedback and contributions from our community. Whether it's a
new feature, correction, or additional documentation, we welcome your pull
requests. Please submit any `issues <https://github.com/aws/aws-cli/issues>`__
or `pull requests <https://github.com/aws/aws-cli/pulls>`__ through GitHub.

This document contains guidelines for contributing code and filing issues.


Contributing Code
-----------------

The list below are guidelines to use when submitting pull requests.
These are the same set of guidelines that the core contributors use
when submitting changes, and we ask the same of all community
contributions as well:

* The SDK is released under the
  `Apache license <http://aws.amazon.com/apache2.0/>`__.
  Any code you submit will be released under that license.
* We maintain a high percentage of code coverage in our unit tests.  As
  a general rule of thumb, code changes should not lower the overall
  code coverage percentage for the project.  In practice, this means that
  **every bug fix and feature addition should include unit tests.**
* Code should follow `pep 8 <https://www.python.org/dev/peps/pep-0008/>`__,
  although if you are modifying an existing module, it is more important
  for the code to be consistent if there are any discrepancies.
* Code must work on ``python3.9`` and higher.
* The AWS CLI is cross platform and code must work on at least Linux, Windows,
  and Mac OS X.  Avoid platform specific behavior.
* If you would like to implement support for a significant feature that is not
  yet available in the AWS CLI, please talk to us beforehand to avoid any duplication
  of effort.  You can file an
  `issue <https://github.com/aws/aws-cli/issues>`__
  to discuss the feature request further.


Choosing a changelog type
-------------------------

Use ``scripts/new-change`` to create a changelog entry in
``.changes/next-release/``, and include the generated JSON file in your pull
request. Choose its ``type`` based on the capability and behavior users
experience, rather than the size of the code change:

* ``feature``: A substantial new CLI capability or change in behavior.
  Examples include new global options that apply to all commands, a new
  credentials type, significant changes to foundational commands such as ``s3``,
  and adding or dropping support for a Python version.
  Use this type when the change warrants calling out a new capability or a
  deliberate change to existing expectations. It results in a
  minor version bump.
* ``enhancement``: An incremental improvement to existing functionality or
  a change to an underlying implementation detail. Examples include
  enhancements to a single command or dependency updates. It
  results in a patch version bump.
* ``bugfix``: A correction to an existing code path that restores intended
  behavior, including a regression fix. Examples include bug fixes to a
  single command. A fix can change observable behavior while remaining a
  bug fix when the previous behavior was incorrect. It results
  in a patch version bump.
* ``api-change``: A change to a modeled AWS service API. Examples include
  new service launches or new operations for existing services. New
  service API functionality uses this type rather than automatically
  counting as a CLI ``feature``. These updates ship in patch releases.

A new command or option does not automatically require ``feature``: consider
whether it introduces a substantial capability or incrementally extends an
existing one. Likewise, changing an internal implementation can warrant
``feature`` if it significantly changes default behavior.

If the classification is unclear, describe the previous and resulting
behavior in the pull request and discuss the type with a maintainer.


Git Commits and Workflow
------------------------

When sending a pull request, please follow these guidelines:

* Your PR branch should be based off a recent commit of the ``v2`` branch.
  Preferably the base commit for the PR should use the latest commit of
  ``v2`` at the time the PR was created.  This helps to ensure there are
  no merge conflicts or test failures when the PR is merged back to the v2
  branch.
* The PR should target the ``v2`` branch. A PR against the
  ``master`` or ``develop`` branch will fail.
* Make separate commits for logically separate changes.  Avoid commits such as
  "update", "fix typo again", "more updates".  Rebase your commits before
  submitting your PR to ensure they represent a logical change.
* Avoid merge commits in your PRs.  If you want to pull in the latest changes
  from the ``v2`` branch, rebase on top of the ``v2`` branch instead
  of merging the ``v2`` branch into your feature branch.

Also, ensure your commit messages match this format::

    Short (50 chars or less) summary

    After the 50 char summary and a blank line, you can
    include a body if necessary.  Note that the
    50 char summary does not end with any punctuation.
    Describe your changes in the imperative mood, e.g.
    "Add foo to bar", "Update foo component for bar",
    "Fix race condition for foo".

    The body of the commit message can include:

    * an explanation of the problem and what this change
    tries to solve.

    * rationale behind the specific implementation

    * alternatives considered and why they were discarded,
    if appropriate.

    Please limit the line length in the body of a commit message
    to 80 characters or less.


Example Git Workflow
~~~~~~~~~~~~~~~~~~~~

Below is an example of how you can use git to create a feature branch.
First, make sure you've created a fork of ``aws/aws-cli``.  Then you
can run these commands::


    # Clone the repo and set up the remotes.

    $ git clone git@github.com:myusername/aws-cli.git
    $ cd aws-cli
    $ git remote add upstream https://github.com/aws/aws-cli.git
    $ git fetch upstream
    $ git merge upstream/v2

    # Now to create a feature branch:
    $ git checkout -b my-branch-name

    # Now add your commits for your features.
    $ git add path/to/my/files

    # Make sure our commit message matches format described in the
    # previous section.
    $ git commit -m "Add support for foo"

    # If we want to sync with the latest upstream changes before
    # sending our pull request we can run:
    $ git fetch upstream
    $ git rebase upstream/v2

    # When you're ready to send a PR, make sure you push your commits
    # to your fork:
    $ git push origin my-branch-name

When you push to your remote, the output will contain a URL you
can use to open a pull request.

Codestyle
---------
This project uses `ruff <https://github.com/astral-sh/ruff>`__ to enforce
codestyle requirements, plus repository-specific review checks in
``scripts/review_checks`` (YAML files must load, text files end with a
single newline, no trailing whitespace, and rules that come from past
pull request review comments). CI runs these commands on every pull
request:

.. code-block:: bash

    $ ruff check .
    $ ruff format --check .
    $ python scripts/review-checks

To validate your pull request prior to publishing, run the same commands
locally. Use the ruff version pinned in ``.github/workflows/run-ruff.yml``.
Ruff can automatically fix many issues and format the code:

.. code-block:: bash

    $ ruff check --fix . && ruff format .

See `scripts/review_checks/README.md <scripts/review_checks/README.md>`__ for
how to run, suppress, and add review checks. After any failing checks are
addressed, you can commit the changes prior to publishing the pull request.


Reporting Issues
----------------

*  Check to see if there's an existing issue/pull request for the
   bug/feature. All issues are at
   https://github.com/aws/aws-cli/issues and pull reqs are at
   https://github.com/aws/aws-cli/pulls.
*  If there isn't an existing issue there, please file an issue. The
   ideal report includes:

   * A description of the problem/suggestion.
   * The specific AWS CLI commands you are running.  Please include
     debug logs for these commands by appending the ``--debug`` option
     to each command.  Be sure to remove any sensitive information
     from the debug logs.
   * The AWS CLI version you are using ``aws --version``.

The first thing an AWS CLI developer will do is try to reproduce the
issue you are seeing, so try to reduce your issue to the smallest
possible set of steps that demonstrate the issue.  This will lead
to quicker resolution of your issue.


Automated Tools
---------------

The use of AI tooling for assisted development work is accepted and encouraged
in this repository, but due to the volume of submissions we ask that you observe
the following rules:

* All issue and pull request submissions to this repository that are sourced by
  AI must first be reviewed by a human before submitting to the repository.
  Items reviewed in this way must include a statement like "generated by AI
  tools, and reviewed by <person>"
* Please ensure that your submissions are actually improvements. While we are
  grateful for any proposed fixes, even if they are very small, behavior that
  looks like creating nuisance PRs or artificially inflating submission counts
  is not acceptable.
* We may close issues or pull requests, or limit your ability to interact with
  this repository, for behavior that in our estimation violates these rules or
  any of the other rules in this repository's
  `Code of Conduct <CODE_OF_CONDUCT.md>`__
