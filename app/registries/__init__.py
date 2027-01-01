"""Extension registries for KeepPlay v1.8.

Adding a library filter, Studio overlay type, download option, or route module
requires registering one entry here instead of editing multiple large files.
"""
from .download_options import (
    DownloadOptionSpec,
    apply_download_options_argv,
    list_download_options,
    normalize_registered_options,
    register_download_option,
)
from .library_filters import (
    LibraryFilterSpec,
    get_library_filter_sql,
    list_library_filters,
    register_library_filter,
)
from .studio_overlays import (
    StudioOverlaySpec,
    get_overlay_spec,
    list_overlay_types,
    register_overlay_type,
)

__all__ = [
    "DownloadOptionSpec",
    "LibraryFilterSpec",
    "StudioOverlaySpec",
    "apply_download_options_argv",
    "get_library_filter_sql",
    "get_overlay_spec",
    "list_download_options",
    "list_library_filters",
    "list_overlay_types",
    "normalize_registered_options",
    "register_download_option",
    "register_library_filter",
    "register_overlay_type",
]
