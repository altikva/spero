# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-03
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Providers: WHERE things run. A provider executes commands against a target.

"""Providers: WHERE things run. A provider executes commands against a target.

The host provider runs commands locally or over SSH. The Kubernetes provider
sits behind the same interface, as does the owned provider, which is long-lived
and is the parent of the processes it supervises.
"""

from spero.providers.base import Provider
from spero.providers.command import CommandResult, run_local, run_local_async
from spero.providers.host import LocalProvider, SSHProvider, make_provider, parse_provider_spec
from spero.providers.kubernetes import KubernetesProvider
from spero.providers.owned import OwnedProvider

__all__ = [
    "CommandResult",
    "KubernetesProvider",
    "LocalProvider",
    "OwnedProvider",
    "Provider",
    "SSHProvider",
    "make_provider",
    "parse_provider_spec",
    "run_local",
    "run_local_async",
]
