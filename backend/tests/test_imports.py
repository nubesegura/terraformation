import importlib
import pkgutil

import terraformation_core


def test_every_core_module_imports():
    """Criterion 1.2: in the core-only environment, no module may need a library the core does not declare."""
    for module in pkgutil.walk_packages(terraformation_core.__path__, "terraformation_core."):
        importlib.import_module(module.name)
