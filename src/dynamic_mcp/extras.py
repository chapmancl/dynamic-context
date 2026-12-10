"""The error raised when an optional library for the chosen setting is not installed."""


def missing_extra_error(choice: str, extra: str) -> ImportError:
    return ImportError(f'{choice} needs dynamic-mcp[{extra}]: pip install "dynamic-mcp[{extra}]"')
