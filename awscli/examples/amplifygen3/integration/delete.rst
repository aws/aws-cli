**To delete an integration**

The following ``integration delete`` example deletes an integration after
asking for confirmation. The AWS resource it points to, such as an S3 bucket,
is not deleted. ::

    aws amplifygen3 integration delete \
        --name uploads-bucket \
        --yes

Output::

    Deleted integration 'uploads-bucket'

An integration that is still connected to an environment cannot be deleted. Run
``aws amplifygen3 integration get --name uploads-bucket`` to see where it is
connected, and remove each connection with
``aws amplifygen3 integration disconnect``.

Deleting an integration that does not exist exits 0, so a cleanup script can
run twice.
