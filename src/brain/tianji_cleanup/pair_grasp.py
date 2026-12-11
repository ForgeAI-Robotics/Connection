"""Two independent grasps at the current table, one arm at a time."""
from dataclasses import replace

from contracts.steps import StepSpec

PAIR_AREA = "office_waypoint_2_pair_grasp"
PAIR_CLEANUP_AREA = "office_waypoint_2_pair_cleanup"
PAIR_TARGETS = (
    ("cestbon", "the clear bottle with the green label and the white cap"),
    ("luckin", "the Luckin Coffee cup"),
)


def build_pair_grasp_steps(observed, leave_untouched, *, initial_waypoint=2):
    if len(observed) != 2 or {selection["arm"] for _, _, selection in observed} != {"left", "right"}:
        raise ValueError("双目标抓取需要瑞幸和怡宝分别位于画面左右两侧")
    right_first = sorted(observed, key=lambda item: item[2]["arm"] != "right")
    target_area = {2: PAIR_AREA, 3: "office_waypoint_3_pair_grasp"}[initial_waypoint]
    return build_grasp_only_steps(right_first, leave_untouched, target_area=target_area)


def build_pair_cleanup_steps(observed, leave_untouched, graph):
    from .workflow import office_waypoint_snapshot

    steps = [replace(step, target_area=PAIR_CLEANUP_AREA,
                     navigation=dict(step.navigation, moving_vla=True))
             for step in build_pair_grasp_steps(observed, leave_untouched)]
    snapshot = office_waypoint_snapshot(graph)
    first, second = steps
    held = {step.navigation["arm"]: step.object_id for step in steps}
    steps.append(StepSpec(
        "PAIR_NAVIGATE_TO_3", "navigate", prefix="tianji-pair-nav",
        display_name="双臂持物导航到原 3 号位",
        required_holding=second.object_id, object_id=second.object_id,
        requires_gate=True, deadline_sec=900, handoff_before="tianji_grasp_to_nav",
        navigation=dict(selection=second.navigation["selection"], waypoint_snapshot=snapshot,
                        leg=snapshot["point_3"], pair_hold=dict(held)),
    ))
    for grasp, remaining in ((second, first.object_id), (first, None)):
        arm = grasp.navigation["arm"]
        target = grasp.navigation["target"]
        steps.append(StepSpec(
            f"PAIR_DISPOSE_{arm.upper()}", "dispose_trash", prefix=f"tianji-pair-dispose-{arm}",
            display_name=f"3 号位：{'左' if arm == 'left' else '右'}臂投放",
            required_holding=grasp.object_id, object_id=grasp.object_id,
            target_area="office_waypoint_3", requires_gate=True, deadline_sec=300,
            handoff_before="tianji_nav_to_dispose" if remaining else "tianji_dispose_to_dispose",
            navigation=dict(selection=grasp.navigation["selection"], waypoint_snapshot=snapshot,
                            arm=arm, prompt=f"Use the {arm} arm to throw {target} into the trash bin.",
                            pair_hold=dict(held), remaining_object=remaining),
        ))
        del held[arm]
    return steps


def build_grasp_only_steps(observed, leave_untouched, *, target_area=PAIR_AREA):
    steps = []
    required_holding = None
    for key, target, selection in observed:
        arm = selection["arm"]
        prompt = f"Use the {arm} arm to pick up {target}."
        if leave_untouched:
            prompt += " Leave " + ", ".join(leave_untouched) + " untouched."
        object_id = f"pair-{key}"
        label = {"luckin": "瑞幸", "cestbon": "怡宝"}.get(key, target)
        steps.append(StepSpec(
            f"PAIR_GRASP_{arm.upper()}", "grasp_trash", prefix=f"tianji-pair-grasp-{arm}",
            display_name=f"{'左' if arm == 'left' else '右'}臂抓取 · {label}",
            object_id=object_id, target_area=target_area, requires_object_evidence=True,
            requires_gate=True, deadline_sec=300, required_holding=required_holding,
            navigation=dict(selection=selection, arm=arm, prompt=prompt, pair_grasp=True,
                            target=target, leave_untouched=leave_untouched,
                            prior_object=required_holding),
        ))
        required_holding = object_id
    return steps
