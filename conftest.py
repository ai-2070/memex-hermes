"""Pytest configuration for the plugin repo.

The repo root holds the plugin *package* files (``__init__.py``, ``store.py``,
``cli.py``) so that ``hermes plugins install`` can drop the whole tree into
``$HERMES_HOME/plugins/memex/``. That root ``__init__.py`` is a package entry
point, not a test module — keep pytest from importing it (its relative imports
only resolve when Hermes loads it as a package). Tests load the plugin
themselves via importlib (see tests/test_provider.py).
"""

collect_ignore = ["__init__.py", "store.py", "cli.py"]
