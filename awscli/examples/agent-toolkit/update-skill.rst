**Example 1: To update an installed skill**

The following ``update-skill`` example updates the aws-serverless skill to the latest version across all agents where it is installed. ::

    aws agent-toolkit update-skill \
        --skill-name aws-serverless

Output::

    Updated aws-serverless (v1) to Kiro.

For more information, see `Getting started <https://docs.aws.amazon.com/agent-toolkit/latest/userguide/quick-start.html>`__ in the *AWS Agent Toolkit User Guide*.

**Example 2: To update a skill for a specific agent**

The following ``update-skill`` example updates the aws-serverless skill only for Kiro. ::

    aws agent-toolkit update-skill \
        --skill-name aws-serverless \
        --agent kiro

Output::

    Updated aws-serverless (v2) to Kiro.

For more information, see `Getting started <https://docs.aws.amazon.com/agent-toolkit/latest/userguide/quick-start.html>`__ in the *AWS Agent Toolkit User Guide*.

**Example 3: To update a skill that is already up to date**

The following ``update-skill`` example shows the output when the installed skill is already at the latest version. ::

    aws agent-toolkit update-skill \
        --skill-name aws-serverless

Output::

    aws-serverless is already up to date (v2).

For more information, see `Getting started <https://docs.aws.amazon.com/agent-toolkit/latest/userguide/quick-start.html>`__ in the *AWS Agent Toolkit User Guide*.

**Example 4: To update every installed skill**

The following ``update-skill`` example updates all installed skills that are out of date. Skills that are already at the latest version are left alone. ::

    aws agent-toolkit update-skill \
        --all

Output::

    Updated aws-cloudformation (v2) to Kiro.
    Updated aws-serverless (v2) to Kiro.

For more information, see `Getting started <https://docs.aws.amazon.com/agent-toolkit/latest/userguide/quick-start.html>`__ in the *AWS Agent Toolkit User Guide*.

**Example 5: To update every installed skill for a specific agent**

The following ``update-skill`` example updates all out-of-date skills, but only for Kiro. ::

    aws agent-toolkit update-skill \
        --all \
        --agent kiro

Output::

    Updated aws-serverless (v2) to Kiro.

For more information, see `Getting started <https://docs.aws.amazon.com/agent-toolkit/latest/userguide/quick-start.html>`__ in the *AWS Agent Toolkit User Guide*.

**Example 6: To update every installed skill when all skills are already up to date**

The following ``update-skill`` example shows the output when every installed skill is already at the latest version. ::

    aws agent-toolkit update-skill \
        --all

Output::

    All installed AWS skills are already up to date.

For more information, see `Getting started <https://docs.aws.amazon.com/agent-toolkit/latest/userguide/quick-start.html>`__ in the *AWS Agent Toolkit User Guide*.

**Example 7: To update every installed skill when an installed skill is retired**

The following ``update-skill`` example shows the report for a skill that is no longer available in the AWS skill catalog. Retired skills are left in place and reported so they can be removed. ::

    aws agent-toolkit update-skill \
        --all

Output::

    1 updated, 0 skipped, 1 retired, 0 failed, 0 already up to date.

    Retired:
      aws-sdk-js-v3-usage is no longer available in the AWS skill catalog.
    To remove a retired skill, run "aws agent-toolkit remove-skill --skill-name <name>".

For more information, see `Getting started <https://docs.aws.amazon.com/agent-toolkit/latest/userguide/quick-start.html>`__ in the *AWS Agent Toolkit User Guide*.
