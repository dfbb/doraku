from __future__ import annotations

import importlib.metadata
import importlib.util
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from doraku.widget.builtin_plugins import get_builtin_widget_plugins
from doraku.widget.plugin import WidgetPlugin, WidgetPluginManifest


@dataclass(slots=True)
class DiscoveryResult:
    plugins: dict[str, WidgetPlugin] = field(default_factory=dict)
    errors: list[dict[str, str]] = field(default_factory=list)


def _validate_plugin(candidate: Any) -> WidgetPlugin:
    manifest = getattr(candidate, "manifest", None)
    if not isinstance(manifest, WidgetPluginManifest):
        raise TypeError("Plugin missing WidgetPluginManifest 'manifest'")
    if not manifest.plugin_id.strip():
        raise ValueError("WidgetPluginManifest.plugin_id cannot be empty")
    if not callable(getattr(candidate, "fetch_card", None)):
        raise TypeError(f"Plugin {manifest.plugin_id} missing callable fetch_card()")
    return candidate


def _extract_module_plugins(mod: Any) -> list[WidgetPlugin]:
    factory = getattr(mod, "create_plugins", None)
    if callable(factory):
        items = factory()
        return [_validate_plugin(p) for p in items]
    single = getattr(mod, "PLUGIN", None)
    if single is not None:
        return [_validate_plugin(single)]
    raise ValueError("Plugin module must define create_plugins() or PLUGIN")


def discover_widget_plugins(
    plugins_dir: Path | None = None,
    *,
    include_entry_points: bool = True,
) -> DiscoveryResult:
    result = DiscoveryResult()
    for builtin in get_builtin_widget_plugins():
        result.plugins[builtin.manifest.plugin_id] = builtin

    if plugins_dir is not None:
        pdir = Path(plugins_dir)
        if pdir.is_dir():
            for py_file in sorted(pdir.glob("*.py")):
                if py_file.name.startswith("_"):
                    continue
                mod_name = f"doraku_widget_ext_{py_file.stem}"
                try:
                    spec = importlib.util.spec_from_file_location(mod_name, py_file)
                    if spec is None or spec.loader is None:
                        raise ImportError(f"Could not create module spec for {py_file}")
                    module = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(module)
                    for plug in _extract_module_plugins(module):
                        result.plugins[plug.manifest.plugin_id] = plug
                except Exception as exc:
                    result.errors.append({"source": str(py_file), "error": f"{type(exc).__name__}: {exc}"})

    if include_entry_points:
        try:
            eps = importlib.metadata.entry_points(group="doraku.widget_plugins")
        except Exception:
            eps = []
        for ep in eps:
            try:
                loaded = ep.load()
                candidates = loaded() if callable(loaded) else loaded
                if isinstance(candidates, (list, tuple)):
                    for c in candidates:
                        plug = _validate_plugin(c)
                        result.plugins[plug.manifest.plugin_id] = plug
                else:
                    plug = _validate_plugin(candidates)
                    result.plugins[plug.manifest.plugin_id] = plug
            except Exception as exc:
                result.errors.append({"source": f"entrypoint:{ep.name}", "error": f"{type(exc).__name__}: {exc}"})

    return result
