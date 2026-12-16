"""Anonymous trial spaces: a short-lived owner account with synthetic care data.

The trial data is produced once by the ordinary record services (``template``),
stored as a fixture, and copied into each new trial with bulk inserts (``clone``).
Account lifecycle, limits and cleanup live in ``lifecycle``.
"""
