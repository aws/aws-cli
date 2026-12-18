**To issue a private certificate**

The following ``issue-certificate`` example uses the private CA specified by the ARN to issue a private certificate. The ``--return-values CERTIFICATE`` option makes the response include the certificate and its certificate chain, so you don't need to call ``get-certificate`` afterward. To use this option, you must have the ``acm-pca:GetCertificate`` permission on the private CA. ::

    aws acm-pca issue-certificate \
        --certificate-authority-arn arn:aws:acm-pca:us-west-2:123456789012:certificate-authority/a1b2c3d4-5678-90ab-cdef-EXAMPLE11111 \
        --csr fileb://C:\cert_1.csr \
        --signing-algorithm "SHA256WITHRSA" \
        --validity Value=365,Type="DAYS" \
        --idempotency-token 1234 \
        --return-values CERTIFICATE

Output::

    {
        "CertificateArn": "arn:aws:acm-pca:us-west-2:123456789012:certificate-authority/a1b2c3d4-5678-90ab-cdef-EXAMPLE11111/certificate/6707447683a9b7f4055627ffd55cebcc",
        "Certificate": "-----BEGIN CERTIFICATE-----\nMIIEDzCCAvegAwIBAgIRAJuJ8f6ZVYL7gG/rS3qvrZMwDQYJKoZIhvcNAQELBQAw\ncTELMAkGA1UEBhMCVVMxEzARBgNVBAgMCldhc2hpbmd0b24xEDAOBgNVBAcMB1Nl\ntKCSglgZZrd4FdLw1EkGm+UVXnodwMtJEQyy3oTfZjURPIyyaqskTu/KSS7YDjK0\nKQNy73D6LtmdOEbAyq10XiDxqY41lvKHJ1eZrPaBmYNABxU=\n-----END CERTIFICATE-----\n",
        "CertificateChain": "-----BEGIN CERTIFICATE-----\nMIIDrzCCApegAwIBAgIRAOskdzLvcj1eShkoyEE693AwDQYJKoZIhvcNAQELBQAw\ncTELMAkGA1UEBhMCVVMxEzARBgNVBAgMCldhc2hpbmd0b24xEDAOBgNVBAcMB1Nl\nkdRGB6P2hpxstDOUIwAoCbhoaWwfA4ybJznf+jOQhAziNlRdKQRR8nODWpKt7H9w\ndJ5nxsTk/fniJz86Ddtp6n8s82wYdkN3cVffeK72A9aTCOU=\n-----END CERTIFICATE-----\n"
    }

For more information, see `Issue private end-entity certificates <https://docs.aws.amazon.com/privateca/latest/userguide/PcaIssueCert.html>`__ in the *AWS Private Certificate Authority User Guide*.
