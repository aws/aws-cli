**Example 1: To give an app access to all Bedrock foundation models**

The following ``integration connect bedrock`` example registers Amazon Bedrock
as an integration with no model restriction, which allows all foundation models
and inference profiles in any Region. Use this when your app calls several
models. To allow a single model that is only offered through an inference
profile, such as a recent Anthropic Claude model, pass the profile ARN with
``--arn``.

Your app gets ``BEDROCK_REGION``. ::

    aws amplifygen3 integration connect bedrock \
        --name claude \
        --app my-app \
        --env preview

Output::

    Created Bedrock integration 'claude'
    Connected to preview

**Example 2: To allow a single foundation model**

The following ``integration connect bedrock`` example restricts the
integration to one model. Your app also gets ``BEDROCK_MODEL_ID``. ::

    aws amplifygen3 integration connect bedrock \
        --name claude \
        --arn arn:aws:bedrock:us-west-2::foundation-model/anthropic.claude-3-sonnet-20240229-v1:0 \
        --app my-app \
        --env preview

Output::

    Created Bedrock integration 'claude'
    Connected to preview
