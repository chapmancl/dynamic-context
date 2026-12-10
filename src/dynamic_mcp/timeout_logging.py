def is_timeout_error(error: BaseException) -> bool:
    pending = [error]
    seen = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        code = getattr(getattr(current, "error", None), "code", None)
        message = str(current).lower()
        if (isinstance(current, TimeoutError)
                or "timeout" in type(current).__name__.lower()
                or code == -32001
                or "timed out" in message
                or "request timeout" in message):
            return True
        pending.extend(getattr(current, "exceptions", ()))
        for nested in (current.__cause__, current.__context__):
            if nested is not None:
                pending.append(nested)
    return False


def log_timeout(logger, error, *, source, tool, endpoint=None, session_id=None,
                elapsed_ms=None, timeout_s=None, outer_timeout_s=None, attempt=None):
    if not is_timeout_error(error):
        return False
    logger.warning(
        "MCP_TIMEOUT source=%s tool=%r endpoint=%r session_id=%r elapsed_ms=%s "
        "timeout_s=%s outer_timeout_s=%s attempt=%s error_type=%s",
        source, tool, endpoint, session_id, elapsed_ms, timeout_s, outer_timeout_s,
        attempt, type(error).__name__,
    )
    return True