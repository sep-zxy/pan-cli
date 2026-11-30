"""Dynamic loader for built-in, YAML, and custom Python search slots (Spec 06)."""

from __future__ import annotations

import hashlib
import inspect
import logging
import os
import sys
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import httpx

from pan_cli.config import AppConfig, user_config_dir
from pan_cli.slots.base import SearchSlot

_logger = logging.getLogger("pan_cli")


def build_slot_http_client(
    config: AppConfig,
    *,
    use_proxy: bool = False,
    timeout_sec: float | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> httpx.AsyncClient:
    """Create httpx.AsyncClient honoring per-slot proxy switch."""
    proxy = config.network.proxy_url if use_proxy else None
    proxy_options = {"proxy": proxy} if proxy else {}
    return httpx.AsyncClient(
        trust_env=False,
        timeout=config.network.default_timeout_sec if timeout_sec is None else timeout_sec,
        headers={"User-Agent": config.network.user_agent},
        follow_redirects=True,
        transport=transport,
        **proxy_options,
    )


def _load_custom_slots(path: Path, config: AppConfig) -> list[SearchSlot]:
    identifier = hashlib.sha256(str(path.resolve()).encode("utf-8")).hexdigest()
    name = f"pan_cli_custom_{identifier}"
    spec = spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load {path}")
    module = module_from_spec(spec)
    previous = sys.modules.get(name)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        if previous is None:
            del sys.modules[name]
        else:
            sys.modules[name] = previous
        raise

    slots = []
    for value in vars(module).values():
        if (
            not isinstance(value, type)
            or not issubclass(value, SearchSlot)
            or value.__module__ != name
            or inspect.isabstract(value)
        ):
            continue
        try:
            signature = inspect.signature(value)
            if "config" in signature.parameters:
                parameter = signature.parameters["config"]
                slot = (
                    value(config)
                    if parameter.kind == parameter.POSITIONAL_ONLY
                    else value(config=config)
                )
            else:
                slot = value()
            if getattr(slot, "enabled", True):
                slots.append(slot)
        except Exception as exc:
            _logger.warning("加载自定义插槽 %s:%s 失败：%s", path.name, value.__name__, exc)
    return slots


def load_slots(
    config: AppConfig,
    *,
    plugins_dir: Path | str = "plugins",
    include_fallback: bool = False,
) -> list[SearchSlot]:
    """Load enabled built-in slots, YAML slots, and custom Python slots sorted by priority."""
    # Slots use build_slot_http_client, so import implementations at the loading boundary.
    from pan_cli.slots.cinemafan import CinemafanSlot
    from pan_cli.slots.pansou import PanSouFallbackSlot, PanSouPrimarySlot
    from pan_cli.slots.sidhub import SidhubSlot
    from pan_cli.slots.wpzyz import WpzyzSlot
    from pan_cli.slots.yaml_slot import YamlSearchSlot

    slots: list[SearchSlot] = []
    for slot_type in (SidhubSlot, WpzyzSlot, CinemafanSlot, PanSouPrimarySlot):
        slot_cfg = config.slots.get(slot_type.name)
        if slot_cfg is not None and slot_cfg.enabled:
            slots.append(slot_type(config))
    fallback_cfg = config.slots.get("pansou_fallback")
    if include_fallback and (fallback_cfg is None or fallback_cfg.enabled):
        slots.append(PanSouFallbackSlot(config))

    plugins_path = Path(plugins_dir)
    if plugins_dir == "plugins" and os.environ.get("PAN_CLI_RELEASE") == "1":
        plugins_path = user_config_dir() / "plugins"
    for path in sorted((plugins_path / "yaml").glob("*.yaml")):
        try:
            slot = YamlSearchSlot(path, config)
            if slot.enabled:
                slots.append(slot)
        except Exception as exc:
            _logger.warning("加载 YAML 插槽 %s 失败：%s", path.name, exc)
    for path in sorted((plugins_path / "custom").glob("*.py")):
        try:
            slots.extend(_load_custom_slots(path, config))
        except Exception as exc:
            _logger.warning("加载自定义插件 %s 失败：%s", path.name, exc)
    return sorted(slots, key=lambda slot: slot.priority, reverse=True)
