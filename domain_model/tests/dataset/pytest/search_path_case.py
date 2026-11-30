"""
A test passing only when the module :mod:`inherited_only` cannot be imported.
"""

import importlib.util

# %% the case


def test_the_inherited_module_is_not_importable():
    assert importlib.util.find_spec("inherited_only") is None
