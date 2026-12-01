"""Single source of truth for the application version.

The release pipeline overwrites this value from the git tag (v1.2.0 -> "1.2.0").
Keep it as dot-separated integers so the updater can compare versions.
"""

__version__ = "1.01.01"
