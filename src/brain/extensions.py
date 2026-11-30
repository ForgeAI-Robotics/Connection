"""Configured, trusted business extensions for the shared Brain runtime."""
from dataclasses import dataclass
from importlib import import_module
from typing import Callable

from contracts.tasks import Rejected


class ReconcileExtensionRequest(Rejected):
    """A reused identity needs a read of the original task."""


@dataclass(frozen=True)
class ExtensionTextRoute:
    task: dict | None = None
    message: str = ""


@dataclass(frozen=True)
class BusinessExtension:
    """A business contributes plans and a port. Brain owns admission and state."""

    name: str
    backend: str
    kinds: frozenset[str]
    sop: dict
    physical_skills: frozenset[str]
    observation_skills: frozenset[str]
    parse: Callable
    discover_target: Callable
    build_port: Callable
    plan: Callable
    bind_parameters: Callable
    validate_effect: Callable
    pending_command: Callable
    receipt_fields: Callable
    may_omit_unstarted: Callable | None = None
    launcher: dict | None = None
    resolve_text: Callable | None = None


class Extensions:
    def __init__(self, entries=()):
        from brain.packages.registry import SOPS
        from brain.recovery import SUPPORTED_BACKENDS

        self.packages = {}
        self.kinds = {}
        backends = SUPPORTED_BACKENDS | {"camera", "teaching", "reception_mock", "unselected"}
        for entry in entries:
            if (not isinstance(entry, BusinessExtension) or not entry.name or not entry.backend
                    or not entry.kinds or not entry.sop.get("id") or not entry.sop.get("version")
                    or entry.physical_skills & entry.observation_skills):
                raise ValueError("无效的 Brain 业务扩展声明")
            if (entry.name in self.packages or entry.name in {*SOPS, "generic", "teaching"}
                    or entry.backend in backends or entry.backend.startswith("slaver:")
                    or self.kinds.keys() & entry.kinds):
                raise ValueError("Brain 扩展的业务、任务类型或后端名称重复")
            self.packages[entry.name] = entry
            self.kinds.update(dict.fromkeys(entry.kinds, entry))
            backends.add(entry.backend)

    @classmethod
    def load(cls, config):
        specifications = (config.get("brain") or {}).get("extensions", [])
        if not isinstance(specifications, list):
            raise ValueError("brain.extensions 必须是列表")
        entries = []
        for specification in specifications:
            if not isinstance(specification, dict) or set(specification) - {"factory", "settings"}:
                raise ValueError("业务扩展配置只接受 factory 和 settings")
            reference = specification.get("factory")
            settings = specification.get("settings", {})
            if not isinstance(reference, str) or not isinstance(settings, dict):
                raise ValueError("业务扩展工厂或设置无效")
            module, separator, attribute = reference.partition(":")
            if not separator or not all(part.isidentifier() for part in module.split(".")) or not attribute.isidentifier():
                raise ValueError("业务扩展工厂须为 module:factory")
            entries.append(getattr(import_module(module), attribute)(settings))
        return cls(entries)

    def for_task(self, task):
        kind = task.get("kind")
        plugin = self.kinds.get(kind) if isinstance(kind, str) else None
        if plugin is None:
            raise Rejected("大脑未注册该结构化任务类型")
        return plugin

    def route_text(self, text):
        matches = []
        for extension in self.packages.values():
            if extension.resolve_text is None:
                continue
            result = extension.resolve_text(text)
            if result is not None:
                if (not isinstance(result, ExtensionTextRoute)
                        or (result.task is not None and self.for_task(result.task) is not extension)):
                    raise ValueError("扩展文本路由与登记合同不一致")
                matches.append(result)
        if len(matches) > 1:
            return ExtensionTextRoute(message="这句话匹配多个已登记业务，请明确选择一个业务。")
        return matches[0] if matches else None

    def for_record(self, record):
        marker = extension_name(record)
        if not marker:
            return None
        plugin = self.packages.get(marker)
        if plugin is None or record.get("package") != marker:
            raise Rejected("原任务的业务扩展未加载，须恢复原扩展后核对")
        original = (record.get("selection") or {}).get("sop")
        if original and (original.get("id"), original.get("version")) != (plugin.sop["id"], plugin.sop["version"]):
            raise Rejected("原任务的 SOP 版本与当前扩展不同，须恢复原扩展后核对")
        return plugin


def extension_name(record):
    return record.get("business_extension")


def registered_extensions(application):
    extensions = getattr(getattr(application, "service", None), "extensions", None)
    return extensions if isinstance(extensions, Extensions) else None


def motion_released(record):
    return (
        record.get("state") in {"succeeded", "cancelled"}
        and record.get("resources_cleared") is True
        and not record.get("open_command_id")
        and not record.get("command_unknown")
    )
