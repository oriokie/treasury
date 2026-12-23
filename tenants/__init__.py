"""Multi-church routing (SaaS plan, phase 2).

One deployment serves many churches. Each church keeps the full Treasury
schema in a database of its own; a small *control* database lists the churches,
the addresses they answer on and where their data lives.

Nothing here does anything until ``TREASURY_MULTI_CHURCH`` is switched on and a
control database is configured. Until then the app runs exactly as it always
has, on the one database in ``DATABASES["default"]`` (single-church mode).
See docs/MULTI_CHURCH.md.
"""
