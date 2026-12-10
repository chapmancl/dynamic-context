"""AWS Secrets Manager: MONGO_CREDS is a secret ARN or name."""

from ..extras import missing_extra_error


def read_secret(ref: str, default_region: str) -> str:
    try:
        import boto3
    except ImportError as error:
        raise missing_extra_error("MONGO_CREDS in AWS Secrets Manager", "aws") from error

    # arn:aws:secretsmanager:<region>:<account>:secret:<name>
    region = ref.split(":")[3] if ref.startswith("arn:") else default_region
    client = boto3.client("secretsmanager", region_name=region)
    return client.get_secret_value(SecretId=ref)["SecretString"]
