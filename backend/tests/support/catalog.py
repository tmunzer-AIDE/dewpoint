# SPDX-License-Identifier: Apache-2.0
from dewpoint.engine.registry.catalog import Catalog, spec_from_manifest
from dewpoint.sdk import Plugin


def catalog(*plugins: Plugin) -> Catalog:
    return Catalog(spec_from_manifest(n) for p in plugins for n in p.manifest()["nodes"])
