**To make an earlier deployment serve an environment**

The following ``deployment promote`` example switches an environment to an
earlier deployment. Nothing is rebuilt, and the change reaches all visitors in
about 5 to 10 seconds. The deployment that was serving before stays in history
and can be promoted again later. The deployment you promote must have succeeded and must be a deployment
of the ``--env`` environment; an ID of another environment fails with a
not-found error. ::

    aws amplifygen3 deployment promote \
        --app my-app \
        --env production \
        --id d-def456uvw

Output::

    Promoted deployment 'd-def456uvw' in environment 'production'. It now serves traffic for the environment domain.
      Visit:  https://production.my-app.example.com

To return to the previous deployment without looking up its ID, use
``aws amplifygen3 rollback``.
