"""Strict UTF-8 comparison for untrusted authentication text."""
import hmac


def constant_time_text_equal(candidate: str, expected: str) -> bool:
    try:
        candidate_bytes = candidate.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return hmac.compare_digest(candidate_bytes, expected.encode("utf-8"))
