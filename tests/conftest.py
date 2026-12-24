"""Every test starts from the built-in demo settings, whatever an earlier test configured."""

import copy

import pvewatch
import pytest

_KEYS = ("NODES", "RESOLVERS", "MASTERS", "PORTS")
_SCALARS = ("DNS_NAME", "SSH_USER", "SSH_BY", "CLUSTER_NAME", "USE_MASTERS", "WINDOWS", "SOCK_DIR")


@pytest.fixture(autouse=True)
def demo_settings():
    saved = {k: copy.deepcopy(getattr(pvewatch, k)) for k in _KEYS}
    scalars = {k: getattr(pvewatch, k) for k in _SCALARS}
    yield
    for k, v in saved.items():
        obj = getattr(pvewatch, k)
        obj.clear()
        if isinstance(obj, dict):
            obj.update(v)
        else:
            obj.extend(v)
    for k, v in scalars.items():
        setattr(pvewatch, k, v)
