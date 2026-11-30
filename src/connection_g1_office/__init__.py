"""Register Isaac office tours through Connection Brain's business extension contract."""

from dataclasses import replace
from functools import partial
import re

from brain.extensions import BusinessExtension, ExtensionTextRoute
from contracts.planning import Plan
from contracts.steps import StepSpec
from contracts.tasks import Rejected

from .port import BACKEND, OfficePort, call, discover_target


PACKAGE = "g1_guide"
TOUR = "g1_guide.office.v1"
GOAL = "g1_guide.office_goal.v1"
NAVIGATE, GESTURE, OBSERVE = "office_navigate", "office_gesture", "office_observe"
POINTS = {"office": "办公室远点 1", "office2": "南侧长廊远点 2", "door": "会议室门口", "far": "室内随机远点"}
SOP = {"id": TOUR, "version": "1", "description": "在 Isaac 办公室导航到所选点位，原地做讲解手势，并用前置 RGB 生成现场讲解。",
       "triggers": ["开始办公室导览"]}
TRIGGER = re.compile(r"^(?:开始|启动|执行)(?:G1\s*)?办公室导览(?:\s|[，,:：。！!]|去|到|$)", re.IGNORECASE)
GOAL_TRIGGER = re.compile(r"^(?:Isaac\s*仿真任务|办公室仿真任务)\s*[：:]\s*(.*)$", re.IGNORECASE)


def parse(_task_id, task):
    kind = task.get("kind")
    fields = {"kind", "target", "text"} if kind == TOUR else {"kind", "text"}
    text = task.get("text")
    if set(task) != fields or not isinstance(text, str) or not 1 <= len(text.strip()) <= 1000:
        raise Rejected("请输入已登记的办公室点位或不超过 1000 字的仿真任务目标")
    if kind == TOUR and (not isinstance(task["target"], str) or task["target"] not in POINTS):
        raise Rejected("办公室导览只接受已登记点位")
    return text.strip(), {**task, "text": text.strip()}


def route_text(text):
    goal = GOAL_TRIGGER.fullmatch(text.strip())
    if goal:
        value = goal[1].strip()
        if not value:
            return ExtensionTextRoute(message="请说出要在 Isaac 办公室完成的目标。")
        return ExtensionTextRoute(task={"kind": GOAL, "text": value})
    match = TRIGGER.match(text.strip())
    if not match:
        return None
    dest = re.sub(r"[\s，,:：。！!]", "", text.strip()[match.end():]).removeprefix("去").removeprefix("到")
    for target, label in POINTS.items():
        name = label.replace(" ", "")
        if dest and (dest == name or (target in {"office", "office2"} and dest.removeprefix("办公室") == name[-3:])):
            return ExtensionTextRoute(task={"kind": TOUR, "target": target, "text": text})
    return ExtensionTextRoute(message="请选择会议室门口、室内随机远点、远点 1 或远点 2。")


def steps(record):
    request = record["selection"]["extension_request"]
    target = record["execution_target"]
    if not target["front_rgb"]:
        raise Rejected("Isaac 前置相机尚未提供新帧")
    if request["kind"] == TOUR:
        key = request["target"]
        if key not in target["points"] or "explain_loop" not in target["gestures"]:
            raise Rejected("当前 Isaac 实例未登记所选点位或讲解手势")
        return Plan((nav_step(key), arm_step("explain_loop"), observe_step()), SOP["description"])

    try:
        reply = call(target["adapter_url"], "/api/agent/next", {"goal": request["text"], "mode": "compile"}, timeout=68.)
    except (OSError, ValueError) as exc:
        raise Rejected("千问未返回可核实的 Isaac 任务规划") from exc
    compiled = reply.get("steps")
    frame = (reply.get("observation") or {}).get("sequence")
    model = reply.get("model")
    if type(frame) is not int or frame < 1 or not isinstance(model, str) or not model:
        raise Rejected("千问规划缺少原模型或前置帧")
    disposition = reply.get("disposition")
    if disposition == "blocked":
        raise Rejected(str(reply.get("reply") or "当前目标缺少可执行的原子技能")[:500])
    if (not isinstance(compiled, list) or len(compiled) > 4
            or disposition != ("planned" if compiled else "observe")):
        raise Rejected("千问未返回完整的办公室计划")
    actions = []
    for position, item in enumerate(compiled, 1):
        if not isinstance(item, dict) or not all(isinstance(item.get(key), str) for key in ("action", "target")):
            raise Rejected("千问返回的办公室步骤格式无效")
        kind, key = item.get("action"), item.get("target")
        if kind == "goto" and key in POINTS.keys() & target["points"].keys():
            spec = nav_step(key)
        elif kind == "gesture" and key in target["gestures"]:
            spec = arm_step(key)
        else:
            raise Rejected("千问建议的动作未登记到 Isaac 执行端")
        actions.append(replace(spec, step_id=f"{spec.step_id}_{position}", prefix=f"{spec.prefix}-{position}"))
    return Plan((*actions, observe_step()), f"{model} · 前置 RGB 第 {frame} 帧 · " + str(reply.get("reply", ""))[:500])


def nav_step(key):
    return StepSpec("OFFICE_NAVIGATE", NAVIGATE, prefix="office-nav", key=key, robot_name="G1",
                    target_name=POINTS[key], display_name="前往" + POINTS[key], evidence="office_arrived",
                    deadline_sec=150., requires_safe_idle=True)


def arm_step(key):
    return StepSpec("OFFICE_GESTURE", GESTURE, prefix="office-arm", key=key, robot_name="G1",
                    display_name="原地演示手势", evidence="office_gesture_completed",
                    deadline_sec=60., requires_safe_idle=True)


def observe_step():
    return StepSpec("OFFICE_OBSERVE", OBSERVE, key="front", robot_name="G1",
                    display_name="用前置 RGB 生成现场讲解", evidence="office_visual_description",
                    deadline_sec=70.)


def validate_effect(contract, evidence):
    if contract.skill == OBSERVE:
        return (type(evidence.get("frame")) is int and evidence["frame"] > 0
                and isinstance(evidence.get("model"), str) and bool(evidence["model"])
                and isinstance(evidence.get("text"), str) and bool(evidence["text"].strip()))
    return evidence.get("simulated") is True and evidence.get("physical_execution") is False


def create_extension(settings):
    url = settings.get("adapter_url")
    # This adapter runs alongside the isolated Isaac preview.
    if set(settings) != {"adapter_url"} or not isinstance(url, str) or not re.fullmatch(
            r"http://127\.0\.0\.1:[1-9][0-9]{0,4}", url):
        raise ValueError("Isaac 业务扩展需要本机 adapter_url")
    return BusinessExtension(
        name=PACKAGE, backend=BACKEND, kinds=frozenset({TOUR, GOAL}), sop=SOP,
        physical_skills=frozenset({NAVIGATE, GESTURE}), observation_skills=frozenset({OBSERVE}),
        parse=parse, discover_target=partial(discover_target, url), build_port=partial(OfficePort, url),
        plan=steps, bind_parameters=lambda _record, step, _attempt: {"target": step.key},
        validate_effect=validate_effect, pending_command=lambda _record: None,
        receipt_fields=lambda task: {"target": task.get("target")},
        launcher={"label": "开始办公室导览", "kind": TOUR, "field": "target", "field_label": "Isaac 办公室点位",
                  "choices": [{"value": key, "label": label} for key, label in POINTS.items()]},
        resolve_text=route_text,
    )
