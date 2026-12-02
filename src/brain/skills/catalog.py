"""Skills that already have an execution path.

Voice and help are not listed. They have no executor in this kernel.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SkillEntry:
    skill_id: str
    applies: str
    execution: str
    verifies: str
    physical: bool = True


CATALOG = (
    SkillEntry('open_fridge', '在已登记冰箱作业点开门并核验', 'VlaClient.submit_task', 'door_open'),
    SkillEntry('grasp_cola', '冰箱已打开后抓取已登记可乐并核验', 'VlaClient.submit_task', 'object_held'),
    SkillEntry('close_fridge', '抓取核验后精调站位并关冰箱，核验门关闭及双臂回位', 'VlaClient.submit_task', 'door_closed'),
    SkillEntry('close_fridge_test', '独立复用现有精调和关冰箱流程并核验', 'VlaClient.submit_task', 'door_closed'),
    SkillEntry('place_cola', '确认到达 1 号桌后放可乐并核验', 'VlaClient.submit_task', 'object_at_target'),
    SkillEntry('align_station', '运送可乐时精调中转点 2 站位', 'VlaClient.submit_task', 'station_aligned'),
    SkillEntry(
        "navigate",
        "通用任务或 SOP 沿已登记导航合同移动",
        "DreamClient.submit_navigation",
        "reached",
    ),
    SkillEntry(
        "inspect",
        "dream_inspection_enabled 为真时检查台面",
        "DreamClient.submit_inspection",
        "inspected",
    ),
    SkillEntry(
        "pick",
        "把合同里的物体从台面抓住",
        "VlaClient.submit_task",
        "object_held",
    ),
    SkillEntry(
        "place",
        "把已经抓住的合同物体放到目标台面",
        "VlaClient.submit_task",
        "object_at_target",
    ),
    SkillEntry(
        "describe",
        "用户只要现场描述，不移动、不抓取",
        "camera.capture_scene",
        "scene_description",
        False,
    ),
    SkillEntry("desk_check", "桌面整理最终位置复核", "execution.robot_api.get_objects", "desk_tidy", False),
)


def by_id(skill_id: str) -> SkillEntry | None:
    for entry in CATALOG:
        if entry.skill_id == skill_id:
            return entry
    return None


def registered_ids() -> tuple[str, ...]:
    return tuple(entry.skill_id for entry in CATALOG)


def is_physical(skill_id: str) -> bool:
    entry = by_id(skill_id)
    if entry is None:
        return True
    return entry.physical
