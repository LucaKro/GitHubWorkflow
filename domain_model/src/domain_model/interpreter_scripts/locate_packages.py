"""
Print where the interpreter running this has each package named on the command line
installed, and how the file names of its compiled extensions end, as JSON; no package is
imported but the namespaces around it.
"""

import json
import sys
from importlib.machinery import EXTENSION_SUFFIXES
from importlib.util import find_spec

directories = {}
for package in sys.argv[1:]:
    names = package.split(".")
    parents = [".".join(names[:depth]) for depth in range(1, len(names))]
    spec = find_spec(package) if all(map(find_spec, parents)) else None
    if spec is not None and spec.submodule_search_locations:
        directories[package] = list(spec.submodule_search_locations)[0]
print(json.dumps({"directories": directories, "suffixes": EXTENSION_SUFFIXES}))
