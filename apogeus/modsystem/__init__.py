"""Система модулей Apogeus: манифесты, SDK, read-only фасад ядра и реестр."""
from __future__ import annotations

from .api import ModuleAPI
from .core_facade import CoreFacade
from .manifest import (
    CORE_SCOPES,
    ID_RE,
    ORIGINS,
    REQUIRED,
    RESTRICTED_LICENSES,
    SIGNAL_TOPIC,
    STATUSES,
    TIERS,
    Manifest,
    ManifestError,
    find_module_dir,
    iter_manifest_paths,
)
from .modcheck import check_module_boundaries, check_source_boundaries
from .registry import Registry
from .responses import (
    ButtonText,
    CardText,
    Command,
    ConfirmText,
    Directive,
    FileText,
    ImageText,
    Job,
    Tool,
)

__all__ = [
    "ButtonText",
    "CORE_SCOPES",
    "CardText",
    "Command",
    "ConfirmText",
    "CoreFacade",
    "Directive",
    "FileText",
    "ID_RE",
    "ImageText",
    "Job",
    "Manifest",
    "ManifestError",
    "ModuleAPI",
    "ORIGINS",
    "REQUIRED",
    "RESTRICTED_LICENSES",
    "Registry",
    "SIGNAL_TOPIC",
    "STATUSES",
    "TIERS",
    "Tool",
    "check_module_boundaries",
    "check_source_boundaries",
    "find_module_dir",
    "iter_manifest_paths",
]
