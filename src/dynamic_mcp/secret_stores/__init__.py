"""Secret stores that MONGO_CREDS can name. The store is chosen from the format of the reference."""

import json
from typing import Any, Callable, Dict, List, Tuple


def _is_azure(ref: str) -> bool:
    return ref.startswith("https://") and ".vault.azure.net/secrets/" in ref


def _read_azure(ref: str, settings: Any) -> str:
    from .azure import read_secret

    return read_secret(ref)


def _read_aws(ref: str, settings: Any) -> str:
    from .aws import read_secret

    return read_secret(ref, settings.aws_region)


# The first match wins; AWS takes any other value (an ARN or a plain secret name), so it stays last.
STORES: List[Tuple[str, Callable[[str], bool], Callable[[str, Any], str]]] = [
    ("azure", _is_azure, _read_azure),
    ("aws", lambda ref: True, _read_aws),
]


def load_secret(ref: str, settings: Any) -> Dict[str, Any]:
    """Read the JSON secret named by ref: {username, password, uri, voyageapikey}, any of them optional."""
    for _name, matches, read in STORES:
        if matches(ref):
            return json.loads(read(ref, settings))
    raise ValueError("MONGO_CREDS does not name a supported secret store")
