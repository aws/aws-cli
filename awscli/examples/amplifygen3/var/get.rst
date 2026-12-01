**Example 1: To show one variable's value**

The following ``var get`` example prints the value of a single variable, with
no surrounding text, so it can be captured in a shell variable. ::

    aws amplifygen3 var get API_URL \
        --app my-app \
        --env production

Output::

    https://api.example.com

**Example 2: To read a secret variable**

The following ``var get`` example reads a secret variable. A secret's value
cannot be revealed, including with ``--output``; the command prints a mask
instead. ::

    aws amplifygen3 var get DB_PASSWORD \
        --app my-app \
        --env production

Output::

    ********

The command fails if the variable does not exist, so a script can tell "unset"
apart from "set to an empty value".
