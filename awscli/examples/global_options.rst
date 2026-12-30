``--debug`` (boolean)
  
  Turn on debug logging.
  
``--endpoint-url`` (string)
  
  Override command's default URL with the given URL.
  
``--no-verify-ssl`` (boolean)
  
  By default, the AWS CLI uses SSL when communicating with AWS services. For each SSL connection, the AWS CLI will verify SSL certificates. This option overrides the default behavior of verifying SSL certificates.
  
``--no-paginate`` (boolean)
  
  Disable automatic pagination. If automatic pagination is disabled, the AWS CLI will only make one call, for the first page of results.
  
``--output`` (string)
  
  The formatting style for command output.
  
  
  *   json
  
  *   text
  
  *   table
  
  *   yaml
  
  *   yaml-stream
  
  *   off
  
  
``--query`` (string)
  
  A JMESPath query to use in filtering the response data.
  
``--profile`` (string)
  
  Use a specific profile from your credential file.
  
``--region`` (string)
  
  The region to use. Overrides config/env settings.
  
``--version`` (string)
  
  Display the version of this tool.
  
``--color`` (string)
  
  Turn on/off color output.
  
  
  *   on
  
  *   off
  
  *   auto
  
  
``--no-sign-request`` (boolean)
  
  Do not sign requests. Credentials will not be loaded if this argument is provided.
  
``--ca-bundle`` (string)
  
  The CA certificate bundle to use when verifying SSL certificates. Overrides config/env settings.
  
``--cli-read-timeout`` (int)
  
  The maximum socket read time in seconds. If the value is set to 0, the socket read will be blocking and not timeout. The default value is 60 seconds.
  
``--cli-connect-timeout`` (int)
  
  The maximum socket connect time in seconds. If the value is set to 0, the socket connect will be blocking and not timeout. The default value is 60 seconds.
  
``--cli-binary-format`` (string)
  
  The formatting style to be used for binary blobs. The default format is base64. The base64 format expects binary blobs to be provided as a base64 encoded string. The raw-in-base64-out format preserves compatibility with AWS CLI V1 behavior and binary values must be passed literally. When providing contents from a file that map to a binary blob ``fileb://`` will always be treated as binary and use the file contents directly regardless of the ``cli-binary-format`` setting. When using ``file://`` the file contents will need to properly formatted for the configured ``cli-binary-format``.
  
  
  *   base64
  
  *   raw-in-base64-out
  
  
``--no-cli-pager`` (boolean)
  
  Disable cli pager for output.
  
``--cli-auto-prompt`` (boolean)
  
  Automatically prompt for CLI input parameters.
  
``--no-cli-auto-prompt`` (boolean)
  
  Disable automatically prompt for CLI input parameters.
  
``--cli-error-format`` (string)
  
  The formatting style for error output. By default, errors are displayed in enhanced format.
  
  
  *   legacy
  
  *   json
  
  *   yaml
  
  *   text
  
  *   table
  
  *   enhanced
  
  
``--trust-unsigned-credential-daemon-build`` (boolean)
  
  Lets a command that sends the credential daemon a secret or starts a sign-in use an unsigned build of the credential daemon on macOS, such as one built from source and installed with sudo, at its system socket. The socket and its folder are still checked, and the process serving it must run as root or the credential daemon's own system account. At any other socket, such a command is refused. Commands that only read credentials don't need it, and on other platforms it has no effect.
  
``--help`` (boolean)
  
  Display help for the command/subcommand.
  
