"""Campaign target timeout policy."""

ROWS_PER_TIMEOUT_INCREMENT = 100_000
TIMEOUT_INCREMENT_SECONDS = 120


def timeout_for_rows(row_count: int) -> int:
    """Return 120 seconds for each 100,000 workload rows or part thereof."""

    if isinstance(row_count, bool) or not isinstance(row_count, int) or row_count < 1:
        raise ValueError("campaign target row count must be positive")
    increments = (row_count + ROWS_PER_TIMEOUT_INCREMENT - 1) // ROWS_PER_TIMEOUT_INCREMENT
    return increments * TIMEOUT_INCREMENT_SECONDS
