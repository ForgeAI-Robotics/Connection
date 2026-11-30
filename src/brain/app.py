"""Explicit composition. Importing this module never starts the application."""
from copy import deepcopy


def create_runtime(config, port, *, package="reception", extension=None):
    from brain.kernel.runtime import TaskRuntime
    from brain.packages.registry import PackagePolicy
    from brain.storage.releases import bound_release
    from brain.storage.tasks import KernelStore
    from brain.service_support import runtime_dir
    runtime = TaskRuntime(KernelStore(runtime_dir(config)), port,
                          config=deepcopy(config), package=package,
                          policy=PackagePolicy(extension), release_reader=bound_release)
    runtime.reconcile_submission_rejection()
    runtime.reconcile_cancel_intent()
    # Restore execution receipts, not physical actions. Only ports with this capability opt in.
    if runtime.record.get("execution_backend") in {"desk", "reception_real_sim_manipulation",
                                                  "reception_ros_sim_manipulation", "reception_sim_navigation_real"}:
        restore = getattr(port, "restore_receipts", None)
        if callable(restore):
            restore(runtime.record)
    return runtime


def create_service(config, *, model=None, port_factory=None, inputs=None,
                   desk_planner=None, reflection=None):
    from brain.service import BrainService
    from brain.kernel.planner import Planner
    from brain.packages.prompts import MASTER_PLANNING_PLANNING
    from brain.planning import PlanningService
    from brain.learning.experiences import Experiences
    from brain.adapters.planning_inputs import PlanningInputs
    from brain.adapters.ports import build_port
    from brain.reasoning import TaskReasoner
    from brain.extensions import Extensions
    from shared.paths import workspace_root

    config = deepcopy(config)
    if model is None:
        from brain.adapters.model import ModelClient
        model = ModelClient(config)
    planner = Planner(model, MASTER_PLANNING_PLANNING,
                      attempts=int((config.get("model") or {}).get("model_retry_planning", 0)) + 1)
    experiences = Experiences(workspace_root() / "data/memory", planner,
                             (config.get("experience") or {}).get("exploration_rate", .8))
    transports = []
    import threading
    transport_lock = threading.Lock()

    def transport():
        with transport_lock:
            if not transports:
                from brain.adapters.slaver import SlaverTransport
                transports.append(SlaverTransport(config))
            return transports[0]

    def make_port(backend):
        return build_port(config, backend, agent=transport() if backend.startswith("slaver:") else None,
                          body_control=getattr(service, 'body_control', None))

    planning = PlanningService(config, planner, inputs or PlanningInputs(config, transport=transport),
                               experiences, desk_planner=desk_planner)
    service = BrainService(config, planning, port_factory or make_port, reflection=reflection,
                           reasoner=TaskReasoner(model, config), extensions=Extensions.load(config))
    service.experiences = experiences
    service.transports = transports
    return service
