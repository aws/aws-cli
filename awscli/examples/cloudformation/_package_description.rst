Packages the local artifacts (local paths) that your AWS CloudFormation template
references. The command uploads local artifacts, such as source code for an AWS
Lambda function or a Swagger file for an AWS API Gateway REST API, to an S3
bucket. The command returns a copy of your template, replacing references to
local artifacts with the S3 location where the command uploaded the artifacts.

Use this command to quickly upload local artifacts that might be required by
your template. After you package your template's artifacts, run the ``deploy``
command to deploy the returned template.

This command can upload local artifacts referenced in the following places:


    - ``BodyS3Location`` property for the ``AWS::ApiGateway::RestApi`` resource
    - ``Code`` property for the ``AWS::Lambda::Function`` resource
    - ``Content`` property for the ``AWS::Lambda::LayerVersion`` resource
    - ``CodeUri`` property for the ``AWS::Serverless::Function`` resource
    - ``ContentUri`` property for the ``AWS::Serverless::LayerVersion`` resource
    - ``Location`` property for the ``AWS::Serverless::Application`` resource
    - ``DefinitionS3Location`` property for the ``AWS::AppSync::GraphQLSchema`` resource
    - ``RequestMappingTemplateS3Location`` property for the ``AWS::AppSync::Resolver`` resource
    - ``ResponseMappingTemplateS3Location`` property for the ``AWS::AppSync::Resolver`` resource
    - ``RequestMappingTemplateS3Location`` property for the ``AWS::AppSync::FunctionConfiguration`` resource
    - ``ResponseMappingTemplateS3Location`` property for the ``AWS::AppSync::FunctionConfiguration`` resource
    - ``DefinitionUri`` property for the ``AWS::Serverless::Api`` resource
    - ``Location`` parameter for the ``AWS::Include`` transform
    - ``SourceBundle`` property for the ``AWS::ElasticBeanstalk::ApplicationVersion`` resource
    - ``TemplateURL`` property for the ``AWS::CloudFormation::Stack`` resource
    - ``TemplateURL`` property for the ``AWS::CloudFormation::StackSet`` resource
    - ``Command.ScriptLocation`` property for the ``AWS::Glue::Job`` resource
    - ``DefinitionS3Location`` property for the ``AWS::StepFunctions::StateMachine`` resource
    - ``DefinitionUri`` property for the ``AWS::Serverless::StateMachine`` resource
    - ``S3`` property for the ``AWS::CodeCommit::Repository`` resource


To specify a local artifact in your template, specify a path to a local file or folder,
as either an absolute or relative path. The relative path is a location
that is relative to your template's location.

For example, if your AWS Lambda function source code is in the
``/home/user/code/lambdafunction/`` folder, specify
``CodeUri: /home/user/code/lambdafunction`` for the
``AWS::Serverless::Function`` resource. The command returns a template and replaces
the local path with the S3 location: ``CodeUri: s3://amzn-s3-demo-bucket/lambdafunction.zip``.

If you specify a file, the command directly uploads it to the S3 bucket. If you
specify a folder, the command zips the folder and then uploads the .zip file.
For most resources, if you don't specify a path, the command zips and uploads the
current working directory. The exception is ``AWS::ApiGateway::RestApi``;
if you don't specify a ``BodyS3Location``, this command will not upload an artifact to S3.

Before the command uploads artifacts, it checks if the artifacts are already
present in the S3 bucket to prevent unnecessary uploads. If the values match, the
command doesn't upload the artifacts. Use the ``--force-upload flag`` to skip this
check and always upload the artifacts. The command uses MD5 checksums to compare
files by default. If MD5 is not available in the environment, a SHA256 checksum is used.

.. note::

   For the ``AWS::CloudFormation::StackSet`` resource, the command also packages
   local artifacts referenced inside the StackSet's template (for example, the
   ``Code`` property of an ``AWS::Lambda::Function`` resource) and uploads them
   to the single S3 bucket specified by ``--s3-bucket``. Some services, such as
   AWS Lambda, require the artifact's S3 bucket to be in the same Region as the
   resource. If your StackSet deploys stack instances to Regions other than the
   bucket's Region, those stack instances can fail to create. For multi-Region
   StackSets, reference artifacts in your StackSet's template by using S3
   locations that are accessible from each target Region instead of local paths.

.. warning::

   **Security considerations**

   The ``package`` command treats the supplied CloudFormation template as
   trusted build input. The properties listed above (for example,
   ``CodeUri``, ``ContentUri``, ``TemplateURL``, and the ``Location`` parameter
   for the ``AWS::Include`` transform) cause the CLI to read files from the
   local filesystem at the paths the template specifies and upload them to the
   S3 bucket you provide, using your own AWS credentials and operating-system
   identity. Paths in the template are not constrained to the template's
   directory; relative paths that traverse above the template directory (for
   example, ``CodeUri: ../src/my-function``) are supported by design to enable
   monorepo, shared-fragment, and nested-stack layouts.

   When the command zips a folder, it follows symbolic links to files and
   folders, including links whose targets are outside the folder being
   packaged. The contents of each link's target are added to the .zip file
   under the link's name. Artifact folders referenced by the template are therefore
   trusted build input in the same way as the template itself.

   Do not run ``aws cloudformation package`` against templates from sources
   you do not trust, or against artifact folders that contain content you do
   not trust. A malicious template author, or anyone who can add a symbolic
   link to an artifact folder, can cause arbitrary readable files on your
   machine, such as credentials or other sensitive files, to be uploaded to
   the configured S3 bucket.

