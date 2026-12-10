"""Azure Key Vault: MONGO_CREDS is the secret URL, https://<vault>.vault.azure.net/secrets/<name>[/<version>]."""

from urllib.parse import urlparse

from ..extras import missing_extra_error


def read_secret(ref: str) -> str:
    parts = urlparse(ref)
    path = [part for part in parts.path.split("/") if part]
    if len(path) not in (2, 3) or path[0] != "secrets":
        raise ValueError("An Azure Key Vault MONGO_CREDS must be https://<vault>.vault.azure.net/secrets/<name>")

    try:
        from azure.identity import DefaultAzureCredential
        from azure.keyvault.secrets import SecretClient
    except ImportError as error:
        raise missing_extra_error("MONGO_CREDS in Azure Key Vault", "azure") from error

    client = SecretClient(vault_url=f"{parts.scheme}://{parts.netloc}", credential=DefaultAzureCredential())
    return client.get_secret(path[1], path[2] if len(path) == 3 else None).value
