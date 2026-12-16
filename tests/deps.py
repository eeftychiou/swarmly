"""Collection-time dependency guards for the test suite (#743).

A drifted environment must not fail with a bare ``TypeError: unhashable type: 'FailFast'``
inside aiogram's import: collection is where QA and CI first touch the code, so say what is
wrong and how to fix it.
"""

from __future__ import annotations

#: What a drifted aiogram/pydantic env gets told instead of aiogram's raw TypeError.
AIOGRAM_FAILFAST_MESSAGE = (
    "aiogram/pydantic dependency mismatch: importing aiogram failed because pydantic's "
    "FailFast is unhashable in aiogram 3.33+ (TypeError: unhashable type: 'FailFast'). "
    "Install the bounded pair from pyproject: `uv sync --frozen` (aiogram 3.31.0, "
    "pydantic 2.13.5), or `pip install -e '.[test]'` from a clean environment."
)


def check_aiogram_import_error(error: BaseException) -> None:
    """Map aiogram's FailFast import failure to a clear error; leave other outcomes alone.

    ``ImportError`` stays optional (the suite runs without aiogram installed); unrelated
    errors are re-raised unchanged rather than hidden.
    """
    if isinstance(error, ImportError):
        return
    if isinstance(error, TypeError) and "FailFast" in str(error):
        raise RuntimeError(AIOGRAM_FAILFAST_MESSAGE) from error
    raise error


def check_aiogram() -> None:
    """Import aiogram now, so a broken environment fails at collection with the hint."""
    try:
        import aiogram  # noqa: F401
    except Exception as exc:                           # noqa: BLE001 - decide in the mapper
        check_aiogram_import_error(exc)
