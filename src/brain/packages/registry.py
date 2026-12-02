"""Registered business packages and their fixed SOP boundaries."""

from __future__ import annotations

from contracts.tasks import KernelError
from brain.packages import desk, look, reception
from brain.skills import body_requests
from contracts.vla import MANIPULATION_OPERATIONS


SOPS = {
    "reception": reception.SOP,
    "look": {"id": "look.describe", "version": "1", "description": "只观察并描述现场，不移动物体。"},
    "desk": {"id": "desk.tidy", "version": "1", "description": "按当前桌面关系整理，展开已有技能并核验。"},
}
# Alternative SOPs of a package, reachable only by their exact triggers.
VARIANTS = {"reception": (reception.NAV_ONLY_SOP, reception.SIM_MANIPULATION_SOP,
                          reception.ROS_SIM_MANIPULATION_SOP, reception.SIM_NAVIGATION_SOP)}


def reception_catalog(config, *, mock=False):
    """One validated definition supplies both selection metadata and planning."""
    from brain.packages.reception_skill import load_skill
    skill = load_skill(config)
    variant = dict(reception.NAV_ONLY_SOP, id=skill.sop["id"] + ".nav_only",
                   version=skill.sop["version"],
                   description="仅导航联调：执行当前接待 Skill 的全部导航步骤，不派发抓取与放置。")
    hybrid = dict(reception.SIM_MANIPULATION_SOP, id=skill.sop["id"] + ".sim_manipulation",
                  version=skill.sop["version"])
    if skill.real_steps:
        hybrid.update(id=skill.real_sop['id'] + '.sim_manipulation', version=skill.real_sop['version'],
                      description='导航真机＋操控模拟：与真机接待同一流程，开冰箱、抓可乐及关门使用本地模拟回执。',
                      constraints='严格沿用同版本真机接待的步骤和路线；操控及其核验由本地自动模拟，'
                                  '不调用真实 VLA、不需要真实效果确认凭据，也不代表真实物体效果。')
    ros_hybrid = dict(reception.ROS_SIM_MANIPULATION_SOP, id=skill.sop["id"] + ".ros_sim_manipulation",
                      version=skill.sop["version"])
    primary = skill.sop
    if skill.real_steps and not mock:
        from brain.adapters.ports import select_backend
        from contracts.tasks import Rejected
        try:
            real = select_backend(config, 'reception') == 'reception_real'
        except Rejected:
            real = False
        if real:
            primary = skill.real_sop
    primary['triggers'] = list(primary.get('triggers', [])) + ['开始接待（导航真机＋操控真机）']
    variants = [variant, hybrid, ros_hybrid]
    if skill.real_sop:
        from brain.packages.fridge_test import SOP as fridge_test_sop
        variants.append(dict(fridge_test_sop))
        variants.append(dict(skill.real_sop, id=skill.real_sop['id'] + '.from_fridge',
                             description='机器人已在冰箱前，从开门开始执行真机接待。',
                             constraints='现场确认冰箱作业姿态后开始；后续操控、核验和运送沿用真机接待。',
                             triggers=list(reception.FRIDGE_START_TRIGGERS)))
        if any(step.kind == 'align_station' for step in skill.real_steps):
            variants.append(dict(skill.real_sop, id=skill.real_sop['id'] + '.from_relay2',
                                 description='双手握持后，从中转点 2 继续真机运送并放可乐。',
                                 constraints='现场摆好两罐可乐并撤手，沿用双腕核验和真机运送。',
                                 triggers=list(reception.RELAY2_START_TRIGGERS)))
        variants.append(dict(reception.SIM_NAVIGATION_SOP, id=skill.real_sop['id']+'.sim_navigation',
                             version=skill.real_sop['version']))
    return dict(SOPS, reception=primary), {"reception": tuple(variants)}, skill


def match_name(task) -> str:
    if reception.matches(task):
        return reception.NAME
    if look.matches(task):
        return look.NAME
    if desk.matches(task):
        return desk.NAME
    return ""


def phases_for(name: str):
    if name == "reception":
        return reception.PHASES
    if name == "look":
        return look.PHASES
    raise KernelError(f"业务包没有可执行相位: {name}")


class PackagePolicy:
    def __init__(self, extension=None):
        self.extension = extension

    def recovery_mode(self, name):
        # New SOPs opt in here; no model may invent a recovery policy.
        return {"generic": "reorder_remaining", "reception": "preserve_order"}.get(name, "disabled")

    def phases(self, name):
        if self.extension and name == self.extension.name:
            return []
        return [] if name in {"generic", "desk", "teaching"} else phases_for(name)

    def enabled(self, step, config):
        return not step.optional or reception.inspection_enabled(config)

    def physical(self, kind):
        if self.extension:
            return kind in self.extension.physical_skills
        # Session steps belong to this SOP, not the general action / learning catalog.
        if kind in {'teaching_start', 'teaching_finish'}:
            return False
        from brain.skills.catalog import is_physical
        return is_physical(kind)

    def object_id(self, step):
        from contracts.tasks import OBJECT_ID
        return step.object_id or (OBJECT_ID if step.kind in {"navigate", "inspect", "pick", "place"} else "")

    def request(self, step, task_id, command_id, last_command):
        if step.kind == "navigate":
            body = body_requests.navigation_body(step, task_id, command_id)
        elif step.kind == "inspect":
            proof = step.navigation_step_id or "NAVIGATING_TO_TABLE2"
            body = body_requests.inspection_body(task_id, command_id, last_command(proof),
                                            object_id=self.object_id(step))
        elif step.kind in MANIPULATION_OPERATIONS:
            proof = step.navigation_step_id or ("NAVIGATING_TO_TABLE2" if step.kind == "pick" else "NAVIGATING_TO_TABLE1")
            body = body_requests.manipulation_body(step, task_id, command_id, last_command(proof))
        elif step.body:
            body = {"command_id": command_id, "task_id": task_id,
                    "subtask": step.key, "robot_name": step.robot_name}
        else:
            body = {"command_id": command_id, "task_id": task_id}
        envelope = {"skill": step.kind, "task_id": task_id, "step_id": step.step_id,
                    "deadline_sec": step.deadline_sec, "body": body}
        if step.requires_vla_clearance:
            envelope['requires_vla_clearance'] = True
        if step.required_holding:
            envelope['required_holding'] = step.required_holding
        return envelope

    def effects(self, step, *, final):
        if not final and step.writes == "in_gripper":
            return {"holding": self.object_id(step), "object_location": "in_gripper"}
        if final and step.kind in {"place", "place_cola"} and step.writes:
            return {"object_location": step.writes, "holding": None}
        return {}
