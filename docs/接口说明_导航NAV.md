# 接口说明：导航 NAV

2026-11-13网页9882的冰箱位置目标改为按地图分辨率绘制真实NAV 28cm圆，读取原导航backend/profile阈值；不再以固定像素圈冒充位置范围。同时显示Harness独立中心的5cm圆（2026-11-13后续调整）、目标朝向及±5°紫色圆弧。图层下拉可选择开门或关门Harness目标，仅切换/frame.png?harness=open_fridge或close_fridge的缓存图片，不改变导航目标、当前操控任务或任何放行。红圆NAV／绿圆Harness／紫色朝向均保留各自真实中心，不自动合并。

Harness显示值是VLA原fridge_harness.json及scene_policy.DEFAULTS导出的只读派生快照，NX保存于dream/configs/navigation/harness_display_snapshot.json；该文件不参与执行判定，不能作为第二份可调阈值。后续修改VLA目标或容差时，用VLA环境运行python -m g1_fridge_alignment_harness.export_map_overlay <输出文件>，再同步该派生文件。地图不匹配／快照缺失仅显示图层不可用，不影响控制。源码已同步NX，未重启9882或导航／VLA，运行实例需后续正常加载。验证见[10cm圆与地图](多端联调_操控与抓取.md#harness-radius-map-20261113)。

天机／灵猴 S100 参照本合同的完整交接见[天机导航](接口说明_天机导航.md)：大脑独立原子适配及离线工具已实现，保留坐标与命令格式；天机侧兼容、双方联调和多机器人流程仍待完成。

跨端日志专项见大脑维护的[实施约定](多端联调_大脑日志与跨端诊断.md#alignment-table)与[NAV 交付映射](多端联调_大脑日志与跨端诊断.md#nav-delivery)。2026-11-02 NAV 侧报告源码日志增强及 185 项隔离测试通过；发布完整性清单和正式一键入口已更新核验；未执行 brain-navigation-start，正式服务由用户手动启动。应用证据见[主文档](多端联调_大脑日志与跨端诊断.md#deployment-20261102)，诊断不新增导航准入要求。

> **2026-10-28 独立 NAV 接入：** 已只读核对 NX 的 brain-navigation-start：启动独立 Planner，保留原 NAV Bearer 与目标／查询／取消接口。配套大脑 source_gate 模式见[接收源开关](接口说明_机器人统一网关.md#sonic-接收源开关source_gate)；无需旧联合 prepare 或 control_authorization，携带旧授权将被 NAV 拒绝。本页后续联合控制与早期路线限制按各自日期追溯，不能作为独立入口的额外前置。

G1_2 正式 NAV 的 `/v1/navigation/alignment-snapshot` 从板载硬件身份确定 `robot_serial`。G1_2 启动时如果无法读取硬件序列号，或显式 `--control-robot-serial` 与板载序列号不同，NAV HTTP 拒绝启动。该修复需 NAV HTTP 加载后生效，板端验证见[G1_2 精调身份](多端联调_导航与定位.md#g2-alignment-nav-serial-20261125)。

初版日期：2026-08-27  
远端现场记录基线：2026-09-20；大脑调用规则核对：2026-10-29；五点朝向修正：2026-10-13
契约版本：`fq/reception-lan/v1`，底层导航接口基线 `dream/g1-agent-*/v1`  
适用范围：向大脑提供世界、关系图和安全导航；原四段合同与新版五点对接定义分列；不自动触发 VLA，不占用本轮 RealSense。

> 本文维护导航对外合同。本次仅核准大脑调用与核验规则，不代表远端实现已全量核实。部署地址按当前 `config/networks.yaml` 与生效配置解析；下文旧网段属于历史现场示例，不作为当前连接地址。

<a id="sonic-writer-rollout"></a>

## SONIC 发送线程修复的一键启动（2026-11-02）

本轮改动已安装到原入口。用户关机／换电后重新开机，在新终端中仍只需执行：

```bash
cd /home/dev/g1_navigation_migration_20260930
./g1_nx_control.sh brain-navigation-start
```

入口默认 `SONIC_WRITER_FIFO_PRIORITY=2`，无需手工添加环境变量或先运行 activate。原启动锁内先校验固定新版 release、源码及二进制哈希，再对齐 selected 路径、NAV pin 和发布清单；随后由新子进程重新读取版本进入原预检／现场 `READY` 确认，保留单发布者、LowState、定位与保护门禁。完整启动入口的 234 项隔离测试和 80 项发布完整性检查通过，测试未启动真实控制器。

冷启动仅在当前 boot_id 与原实例不同、且没有任何旧 SONIC／NAV 实例时，将内核重启作为旧进程已退出的依据；这不代表物理站稳。相同 boot 下仍需原停止链回执，不能仅凭进程消失放行；旧实例仍运行、版本漂移或证据缺失时明确拒绝，不强杀、不并行启动。已对齐的新版本重复启动不重复发布，现有会话／实例复用仍按原入口检查。

2026-11-02 换电后，Brain 已在新 boot `295f555f-9b9a-49d6-97f4-db5373a36ad3` 完成本次软件激活；selected 为 `/home/dev/sonic/releases/g1-writer-recovery-20261102-17a4093a/gear_sonic_deploy`，二进制 SHA256=`17a4093a95c2bdc11958ffaa6fc62f90961cf32ffdec146570c0cb34e5fb285c`，NAV pin 匹配，新 SSH 会话实时限额为 0/2。20:50 只读复核无 SONIC 进程，原 `brain-navigation-preflight` 全部通过；没有执行真实 start 或机器人动作，实际频率待启动后复验。证据见[调度与恢复记录](多端联调_导航与定位.md#nav-thermal-recovery)。

维护场景仍保留 `brain-navigation-activate`，不是日常冷启动的额外步骤。同一次开机需人工换版时，应先依次核验原 `brain-navigation-stop` 和 `bash dream/tools/g1_fixed_map_relocalize_navigation_workflow.sh shutdown-sonic` 的结果，再维护激活、运行原 start；任一步失败均不能继续，不绕过原所有权或停止回执。stop／status 不依赖新的 RT 参数。legacy／0 显式覆盖只供维护，native exec 前会取消该变量；正常入口默认导出 2，仅提升 writer，不提升整个进程或绑核。

激活复用原维护工具和启动锁，不采用旧 unified 前置、不新增执行循环。可处理异常会恢复原值；断电或强杀不保证软链／pin／清单三个路径同时提交，中间不一致由版本门禁拒绝，需要依据已保存快照恢复。旧阶段的人工四步方案已由上述一键入口取代，历史交付保留在 NAV `runtime/nav_standalone_activation_20261102/`；最终冷启动验证位于 `runtime/nav_oneclick_coldboot_20261102/`。

## 大脑统一授权对接（2026-10-23，接口离线串联通过）

> 历史 relay 阶段。以下至“大脑调用规则”保留当时合同与离线验证，不是当前独立 NAV 的接入要求。

本轮共同需求统一见[relay 控制权对接说明](多端联调_大脑任务与恢复.md#relay-history)，请与操控侧审阅同一份正文。此前详细控制协议草案已撤回；本轮优先复用现有导航业务与事实查询接口，仅补齐大脑组织交接所缺的执行能力。

两端映射反馈已汇入[最小对接表](多端联调_大脑任务与恢复.md#relay-history-收敛后的最小对接表)：NAV 随派发关联大脑授权，不重复 acquire；新增让出、准备及原交接请求查询的薄入口。接口代码已实现，现场运行入口尚未切换。

NAV 负责撤出全局授权裁决接线，保留导航、定位与本地准入；对大脑提供让出输出、准备导航及其实际回执。现有 cancel 不直接等于输出已经失效，导航不代 relay 签发端口释放证明。具体最小入口和字段由导航侧对照代码提出，与大脑确认后在此维护。独立导航入口保留，文档修改不切换现场链路。

大脑已读取最新真机交付代码并在本机隔离副本验证 client、交接接口、goals／resume、当前事实接口和持物约束传递。修复后的三端实际 HTTP 已完成完整 Runtime 离线串联；本端真实观测、实际输出、模式和保持驱动仍待完成。范围与证据见[三端实码对接记录](多端联调_大脑任务与恢复.md#brain-three-peer-offline)。

下文继续记录现有合同和带日期的历史基线；新联合模式以共同对接表为准，离线通过不表示现场已启用。

<a id="大脑调用规则2026-10-09"></a>

## 大脑调用规则（2026-10-29，独立 NAV）

- 大脑按步骤显式提交、查询和核验导航，不依靠导航自行编排后续接待。仅导航变体从所选 Skill 派生路线；当前 v2 为五点，不包含操控和 NAV／VLA 交接。
- `task_id` 标识整轮流程，`command_id` 标识一次导航尝试。查询原命令不产生重试；人工继续在核对原动作后可用新命令 ID 重发同一目标。原命令已成功时进入核验，不盲目重发。
- 大脑暂停流程时，可通过 `/v1/navigation/cancel` 请求结束当前导航命令；执行中跳过也先走停止流程。source_gate 下的 `/api/task_cancel` 先结束大脑编排，再由既有工作器请求原 NAV 取消并记录网关全关；本地取消返回不等待物理停止，两个结果分别保存。
- 大脑认定导航通过，要求回执身份及完成时间有效，且 `state=succeeded`、`result.success=true`、`result.reached=true`、`result.navigation_stopped=true`。HTTP 202、`navigating` 或接口健康不等于到达成功。
- 原始错误与中文解释一起保存；区分提交被拒、执行失败和结果未知。不能仅凭 HTTP 500 判断请求未执行，也不能把 `retryable=false` 翻译成永远不可人工重试。
- 普通交接、可选控制器凭证与人工跳过的处理，统一见[大脑接口第 8.3 节](接口说明_大脑%20Brain.md#83-控制交接与人工跳过)。这里描述大脑行为，不替导航确认跳过后的接受策略。

2026-10-09 回执中观察到 `retry_requires_new_command_id`、`failure_scope`、`next_command_allowed` 及重试命令的 `recovery_of_command_id`。大脑保留原始回执；这些远端字段的完整约束及安全域恢复许可仍需两端核实，不能宣称大脑已逐字段实现所有恢复语义。当天证据见[多端联调记录](多端联调_大脑任务与恢复.md#e-b3)。

### 新办公室 ROS 仿真接入（2026-10-10）

2026-10-12 本地桥接补充 `simulation.navigation_only=true` 和所配置 Skill 的 `navigation_legs` 声明，供当前大脑做模式、路线准入比对；实验入口可用 `--config` 复用项目模型配置、用 `--skill-file` 选择新版五点 Skill，仍隔离运行账本和执行环境。原 8001 对新版路线的接受能力必须另行核对，不能仅凭桥接声明认定已支持。新版五点在隔离副本修正规划路径采样后完成一轮全流程，原到达规则不变；保留此前两轮失败、录像修复及收尾朝向漂移，详见[真实 ROS 复验记录](多端联调_导航与定位.md#e-n3)。该修正尚未部署到现场导航。

`simulation/backends/ros_navigation/` 将现有大脑的“开始接待（仅导航）”接到独立仿真中的
原 8001 → 原 9882 → ROS g1pilot → SONIC → MuJoCo。只在执行入口映射登记的办公室目标坐标，
保留任务、命令、段序、运动模式、最终朝向要求及原始回执，不改本文件的真机固定坐标合同。

该实验复用 `reception_simple` 仿真路由，健康标识为 `scene=office_ros_8001`，
独立 Brain 使用隔离账本和显式仿真配置；通过 SSH 转发 UNIX socket 访问无网络的容器。
VLA 健康只标识同一仿真实例并声明 `manipulation_supported=false`，动作接口返回 501。
此执行器支持仅导航联调，不等于 O6 完整抓放执行器，也不能用它验证完整接待。
用法见[执行器说明](../simulation/backends/ros_navigation/README.md)，实际成功与失败见
[当日联调](多端联调_导航与定位.md#e-n1)。

## 1. DREAM侧职责

2026-11-13本地Planner掉拍恢复修复：150ms仍指适配器连续两次生成Planner输入的时间间隔，超过后沿原ExecutionTimingRecovery输出mode0 IDLE请求；10秒累计次数仅作诊断，不再因第4次单独失败，也不再因恢复持续1秒就让正常输入通路ready=false。恢复继续使用原5份递增反馈／0.1秒稳定窗口，并复用上一轮已记录的匹配原生IDLE参考；未匹配时保持IDLE，不另外读取一遍或引入新阈值。真实输入过期、源／原生身份变化、本体保护和取消仍按原通路处理。status.ready表示输入通路就绪，不表示身体已停止或当前motion_permitted=true；Web的真实状态年龄／当前Arm等要求不改。

同一navigation来源内失败／取消后重新Arm，适配器仅在软件急停由true转false的新边沿恢复既有IDLE准备态：清掉上一目标速度／时间，等待新目标首指令；重复false使能心跳不清除正在执行的目标，上一goal身份的迟到输入仍丢弃，不自动重放。控制循环日志复用已有AsyncTimingTrace组件有界排队、异步序列化写盘，原planner_inputs.jsonl路径及保留方式不变，新增loop_timing分段耗时和diagnostic_delivery丢失／错误统计只供诊断，不参与运动许可。源码已写回、离线回归完成，未重启／发动作；范围及既有测试失败见[修复复验](多端联调_导航与定位.md#nav-control-recovery-fixed-20261113)。

DREAM侧负责：

- 在所配置的导航主机 `:8001` 提供 HTTP 服务；
- 提供健康、总状态、世界入口和关系图；
- 接收大脑显式提交的 map 目标；业务路线由大脑绑定的 Skill 决定，当前 v2 包含五点；
- 保留 9882人工审核、定位、规划、Arm、Gateway、Token和碰撞安全链；
- HTTP 202后按 `command_id` 保存事务并提供状态查询；
- 返回真实 `succeeded/failed/cancelled` 终态；
- 对错误合同、坐标系、目标格式和动作模式拒绝执行；独立目标模式不强制旧四段顺序；
- 保留命令结果，供大脑按原 `command_id` 核验；direct-v1 VLA 不再强制回查 NAV。

这里的 9882、Gateway／Token 是 NAV 内部定位／适配器执行链，与独立接收源网关的许可不是同一概念。独立模式不要求旧 prepare／grant／allow_execute，执行条件仍由 NAV 自己检查。

DREAM侧不负责：

- 不决定何时抓取或放置；
- 不调用 VLA；
- 不在到达 table2 后发布会自动启动 VLA 的 `/nav_done`；
- 不执行固定队列自动续航；
- 不允许 Agent绕过9882、Gateway、Token和碰撞门；
- 本轮不直接打开 RealSense，RealSense 由 VLA 唯一打开。

## 2. 局域网和服务配置

```yaml
server:
  host: "0.0.0.0"
  port: 8001
  contract_version: "fq/reception-lan/v1"

agent_mode:
  enabled: true
  auto_queue_enabled: false
  publish_nav_done_for_vla: false
  camera_driver_enabled: false
  retain_command_result_sec: 3600
```

防火墙放行 TCP 8001。大脑和 VLA 主机都需要能访问 8001：

- 大脑读世界、提交导航、轮询终态；
- 旧操控合同曾要求 VLA 查询导航凭证；当前 direct-v1 由大脑核验导航结果，VLA 不强制依赖该查询。

## 3. 统一字段和HTTP规范

### 3.1 标识和幂等

- `task_id`：整条接待任务唯一；
- `command_id`：每段导航唯一；
- 同一 `command_id`、相同请求体重复 POST：返回原事务，不重复导航；
- 同一 `command_id`、不同请求体：HTTP 409 `COMMAND_ID_CONFLICT`；
- 同一时间只执行一个导航命令。2026-10-29 核对的独立目标实现允许新目标先取消旧目标、确认停止后替换；不能把早期一律 `NAVIGATION_BUSY` 的约定套到该版本。大脑仍按顺序派发，查询未知时不换 ID 抢占。

### 3.2 时间

- 所有 JSON 时间为 ISO 8601 带时区格式；
- 每个命令至少保存 `accepted_at`、`started_at`、`completed_at`；
- `completed_at` 只有终态时才有值。

### 3.3 HTTP语义

- POST返回 HTTP 202 只表示 DREAM 已接收事务；
- 大脑必须轮询命令接口；
- `state=succeeded && result.success=true` 表示下游自报成功；大脑还核验 `reached`、`navigation_stopped`、身份与完成时间，详见上文；
- HTTP断线、等待审核或 `motion_ready=false` 都不能被当成成功。

### 3.4 统一错误格式

```json
{
  "success": false,
  "error": {
    "code": "NAVIGATION_BUSY",
    "message": "已有导航命令正在执行",
    "retryable": false,
    "details": {
      "active_command_id": "nav-table2-001"
    }
  }
}
```

## 4. 必须实现的接口

| 方法 | 路径 | 调用方 | 用途 |
|---|---|---|---|
| GET | `/health` | 大脑 | HTTP健康 |
| GET | `/v1/status` | 大脑 | 世界、安全和活动命令状态 |
| GET | `/v1/world` | 大脑 | 世界资源入口 |
| GET | `/total_scene_graph_latest.json` | 大脑 | 关系图 |
| GET | `/map.yaml` | 大脑可选 | 地图元数据 |
| GET | `/map.pgm` | 大脑可选 | 占据图 |
| POST | `/v1/navigation/goals` | 大脑 | 提交导航 |
| GET | `/v1/commands/{command_id}` | 大脑、VLA只读 | 查询导航事务 |
| POST | `/v1/navigation/cancel` | 大脑 | 取消当前导航 |

本轮不要求大脑或VLA调用 DREAM `/v1/camera/*` 和 `/v1/inspection`。

## 5. 健康、状态和世界接口

### 5.1 `GET /health`

HTTP 200：

```json
{
  "contract_version": "fq/reception-lan/v1",
  "service": "dream-agent-http",
  "status": "ok",
  "interface_online": true,
  "time": "2026-08-27T14:20:00.000+08:00"
}
```

HTTP健康不表示当前允许运动。

### 5.2 `GET /v1/status`

HTTP 200示例：

```json
{
  "contract_version": "fq/reception-lan/v1",
  "interface_online": true,
  "world_state_available": true,
  "motion_ready": false,
  "motion_blockers": ["WAITING_OPERATOR_APPROVAL"],
  "localization_initialized": true,
  "localization_approved": false,
  "gateway_ready": false,
  "token_ready": false,
  "active_command_id": "nav-table2-001",
  "active_command_state": "waiting_operator_approval",
  "agent_mode": {
    "enabled": true,
    "auto_queue_enabled": false,
    "publish_nav_done_for_vla": false
  },
  "camera": {
    "driver_enabled": false,
    "external_owner": "vla"
  }
}
```

等待人工审核期间 `motion_ready=false` 是正常运行状态，不应返回HTTP服务错误。

旧共享动作端口合同曾建议以下状态；当前来源以接收源网关 GET 为准，不要求独立 NAV 实现此旧端口状态：

```json
{
  "motion_ready": false,
  "motion_blockers": ["VLA_ACTION_PORT_OWNED"]
}
```

### 5.3 `GET /v1/world`

```json
{
  "contract_version": "fq/reception-lan/v1",
  "frame_id": "map",
  "map_yaml_url": "/map.yaml",
  "map_image_url": "/map.pgm",
  "relation_graph_url": "/total_scene_graph_latest.json",
  "door_object_id": "door_1",
  "updated_at": "2026-08-27T14:19:55.000+08:00"
}
```

<a id="teaching-pose-snapshot"></a>
### 5.3.1 示教当前位姿只读快照（9882，2026-11-18）

G1 示教复用 NX 已有定位审核服务 `GET /status.json?motor_details=0`，端口由 `config/networks.yaml` 的 `roles.nav.review_port` 解析（当前 9882）。此路径与 8001 `/v1/status`／`/v1/world` 不同，后两者不是本次起始位姿来源。NX 实现为 `/home/dev/g1_navigation_migration_20260930/dream/tools/g1_hybrid_localization_web_view.py` 的 `snapshot()` 与 GET handler；导航 Agent 自身也通过 `web_status()` 读取该快照。示教客户端位于 [navigation_pose.py](../src/brain/adapters/navigation_pose.py)，仅新增大脑侧薄封装，没有修改 NX 或增加传感器订阅。

| 原字段 | 含义／采集条件 |
| --- | --- |
| `accepted_pose` | `[x, y, yaw]`，三项有限数；单位米、米、弧度，使用现有定位输出，不另加朝向偏移 |
| `accepted_pose_frame_id`、`accepted_pose_basis` | 必须为 `map`、`navigation_localization_body`；保留原 `accepted_pose_body_reference`，不冒称相机光心或 `base_link` |
| `status.initialized`、`status.failed_gates`、`source_timing_fresh` | 必须为 `true`、空列表、`true`；只读定位有效性与 Arm／Approve／运动许可分开 |
| `accepted_pose_age_sec`、`status_receipt_age_sec`、`source_timing_consumer_age_sec` | 各自非负，加本次 HTTP 耗时后不超过 0.5 秒 |
| `accepted_pose_source_time_ns`、`source_timing` | 保留真实源时间；用 odom 源年龄、消费者年龄、位姿相对 odom 的滞后及 HTTP 耗时核对源年龄不超过 1 秒，同时检查源时间与大脑时钟（未来容差 50 毫秒） |
| `map_sha256`、`localization_epoch` | 地图身份与定位代次，必须存在，随快照保存 |

该端点当前未提供机器人序列号；大脑绑定配置指定的 NX URL，保留地图、定位代次与源 topic，不凭空补造序列号。相机若返回机器人／服务身份则原样保存。缺字段、过期或 HTTP 不可达明确失败，不回退到目标点、旧命令 `final_xyt` 或零坐标。客户端只读，不发导航目标、不初始化定位、不调用 Arm／Approve。

2026-11-18 方案核对时，从工作站只读 GET 实际收到 `accepted_pose=[0.11069490144689435, 0.29440158050477266, -2.8837122895928493]`，`frame_id=map`、初始化为真、质量失败列表为空、`source_timing_fresh=true`，接收年龄约 0.052 秒。它只证明当次原接口读取可用；随后同日的示教客户端与真实相机已在隔离实例完成闭环，结果及正式部署边界见[示教记录](多端联调_开始示教.md#teaching-production-merge)；该证据不代表网页／真实麦克风已经验证。

### 5.4 `GET /total_scene_graph_latest.json`

关系图至少能让大脑确认以下对象存在：

```json
{
  "frame_id": "map",
  "objects": [
    {"id": "table_2", "type": "table"},
    {"id": "door_1", "type": "door"},
    {"id": "table_1", "type": "table"}
  ],
  "updated_at": "2026-08-27T14:19:55.000+08:00"
}
```

对象ID必须与导航请求中的 `target_id` 完全一致。

## 6. 原 v1 四段导航合同

**历史固定路线／旧协议模拟范围。** 以下坐标与顺序保留原合同，不作为当前独立 NAV 的准入白名单；当前业务使用第 6.1 节 Skill。

坐标系固定 `map`，位置单位米，yaw单位弧度。

| 顺序 | 阶段 | target_id | route_phase | leg_index | goal_xyt | motion_mode |
|---:|---|---|---|---:|---|---|
| 1 | table2 | `table_2` | 空 | 1 | `[0.9903405869861586, 1.3761315438191244, -0.39236607751253016]` | `forward_path` |
| 2 | relay2 | `door_1` | `door_approach` | 2 | `[3.733075988421528, 6.215369909530748, 2.718279944258407]` | `forward_path` |
| 3 | relay3 | `door_1` | `door_lateral_exit` | 3 | `[4.185939449618811, 7.560143924693016, 2.7689146673931306]` | `lateral_path_aligned` |
| 4 | table1 | `table_1` | `table1_approach` | 4 | `[3.0873798986272165, 8.279995338440145, 1.175238157458919]` | `forward_path` |

门段合同：

```text
relay2 → relay3
path_heading_deg = 71.3886338891
body_yaw_deg = 158.6471242735
sideways_alignment_error_deg = 2.7415096157
motion_mode = lateral_path_aligned
```

DREAM、本地审核配置和现场运行配置必须统一成上述新 relay2/relay3，不能继续使用旧坐标。

正常成功流程的顺序约定：

```text
table2 succeeded
→ VLA 抓取并由大脑按当前证据策略确认
→ relay2 succeeded
→ relay3 succeeded
→ table1 succeeded
```

DREAM只需要对自身可见的导航顺序执行安全校验；不能因为 table2 succeeded 自动提交 relay2或触发VLA。

完整接待中，抓取须通过当前大脑的物体效果核验；`hand_state_only` 不作为抓取成功依据。仅导航变体不包含抓取，不能套用“先抓取再提交 relay2”的前置条件。

人工跳过后，大脑保留原失败命令并提交后续步骤，不伪造前段成功。2026-10-09 现场期望导航支持跳过失败前段，但当轮仍返回 `INVALID_LEG_ORDER`。远端段序策略与部署版本待单独核实，不把正常顺序图当作已经验证的跳过合同。

### 6.1 五点接待定义（2026-10-12）

大脑新增 `reception.single_can` SOP v2，完整坐标与步骤以
[新版 Skill YAML](../src/brain/packages/definitions/reception_single_can_v2.yaml) 为唯一维护源。
位置由用户在 2026-10-12 提供，五点朝向按 2026-10-13 现场数据修正；用户明确确认 relay3 保留横移，其余点正常导航，操控不变。
本次是同一五点流程的标定修正，沿用 SOP v2，以定义内容摘要区分修正前后。
新任务读取修正定义；已创建任务继续使用原快照，不能靠“继续”切换朝向。
现场点名 relay_2/relay_3 在请求中仍使用下表的门段 target_id 与 route_phase 组合，点名不直接替代协议字段。
首段拒绝与修正后验证范围见[2026-10-13 联调记录](多端联调_导航与定位.md#e-n4)。
请求格式仍为 `fq/reception-lan/v1`，不代表原导航服务自动支持新版路线。

| 点位 | target_id | route_phase | leg_index | motion_mode |
| --- | --- | --- | ---: | --- |
| table2 | `table_2` | 空 | 1 | `forward_path` |
| relay1 | `relay_1` | `relay1_approach` | 2 | `forward_path` |
| relay2 | `door_1` | `door_approach` | 3 | `forward_path` |
| relay3 | `door_1` | `door_lateral_exit` | 4 | `lateral_path_aligned` |
| table1 | `table_1` | `table1_approach` | 5 | `forward_path` |

relay2/relay3 延续旧门段语义；relay1 的目标与路段名称是本地对接定义。
2026-10-13 10:50 的导航实例仍按旧第二段校验并拒绝 relay1；导航侧随后更新，
11:12 运行接口公布 `agent_navigation_contract.route_revision=five-leg-20261013`，
五段目标、阶段、模式与大脑一致，坐标差异均小于 1e-6（小数精度差异）。
11:13 新任务的 relay1 已被接受并派发，随后因定位质量保护失败；这不等于完整五段通过。
详见[当轮拒绝与后续对齐记录](多端联调_导航与定位.md#e-n4-s7)。
以上为 2026-10-13 固定路线接线要求：导航端需同步登记五段的坐标、目标、阶段与段序，及对应地图和现场审核。
不得把旧四段白名单放宽为任意点来冒充已对齐，也不得直接把新坐标当作旧仿真场景坐标。
大脑已支持文件化路线编译；旧协议模拟仍限四段。新版 SIMPLE O6 `office_v2` 适配器已扩展五段，
在任务派发前按健康响应比对精确路线；未升级的 SIMPLE 或路线不一致时拒绝。仿真采用独立场景坐标映射，
不等于真机地图与点位标定。真实接入结果见
[当天记录](多端联调_大脑任务与恢复.md#e-b4-s5)。

## 7. 提交导航接口

### 7.1 `POST /v1/navigation/goals`

结构示例沿用 v1 历史坐标，不能直接当作当前现场目标执行；实际值从任务绑定的 Skill 读取。独立模式不发送 `control_authorization`。

通用请求 Schema：

```json
{
  "contract_version": "fq/reception-lan/v1",
  "command_id": "nav-table2-001",
  "task_id": "reception-20260827-001",
  "target_id": "table_2",
  "route_phase": "",
  "leg_index": 1,
  "frame_id": "map",
  "goal_xyt": [0.9903405869861586, 1.3761315438191244, -0.39236607751253016],
  "motion_mode": "forward_path",
  "require_final_orientation": true
}
```

字段约束：

| 字段 | 必填 | 规则 |
|---|---|---|
| `contract_version` | 是 | `fq/reception-lan/v1` |
| `command_id` | 是 | 每段唯一 |
| `task_id` | 是 | 同一业务流程相同 |
| `target_id` | 否 | 独立 NAV 缺省 `map_goal`；大脑仍发送 Skill 中的目标 ID |
| `route_phase` | 否 | 缺省空；大脑按绑定的业务路段发送 |
| `leg_index` | 否 | 提供时为正整数；当前大脑五点使用 1—5 |
| `frame_id` | 是 | 仅 `map` |
| `goal_xyt` | 是 | 三个有限数，单位米／米／弧度；独立 NAV 不强制匹配旧参考坐标 |
| `motion_mode` | 否 | 默认 `forward_path`，也支持 `lateral_path_aligned`；大脑显式传值 |
| `require_final_orientation` | 否 | 布尔值，默认 true；横移模式必须 true。G1_2 真机接待 v5 在 `door_approach`（第 3 段）和 `table1_approach`（第 5 段）发送 false，使用 `position_only` 的位置与现有停稳判据。 |

接收成功返回 HTTP 202：

```json
{
  "contract_version": "fq/reception-lan/v1",
  "accepted": true,
  "task_id": "reception-20260827-001",
  "command_id": "nav-table2-001",
  "target_id": "table_2",
  "state": "accepted",
  "status_url": "/v1/commands/nav-table2-001",
  "accepted_at": "2026-08-27T14:22:00.000+08:00"
}
```

### 7.2 接收时校验

2026-10-29 只读核对独立服务 `g1_agent_navigation_service.py::_submit_navigation`：检查合同、任务／命令身份、map 坐标、有限三元目标、运动模式、最终朝向及可选正整数段序；同 ID 请求核对语义一致性。不要求大脑 prepare，不接收旧 `control_authorization`（返回 `BRAIN_CONTROL_DISABLED`）。新目标替换当前导航仍须完成原目标取消／停止处理。

旧固定路线合同曾要求 relay2 成功后才接 relay3、relay3 成功后才接 table1，并检查共享动作端口占用；这些属于第 6 节历史接线，不能用于拒绝当前独立目标。业务顺序仍由大脑执行，独立目标能力不表示大脑允许模型任意改路线。

安全门未就绪不一定拒绝HTTP请求；可以接收事务后进入 `waiting_operator_approval` 或 `waiting_safety_ready`。

## 8. 导航状态查询

### 8.1 `GET /v1/commands/{command_id}`

状态枚举：

```text
accepted
→ waiting_operator_approval
→ planning
→ arming
→ waiting_safety_ready
→ navigating
→ succeeded / failed / cancelled
```

运行中示例：

```json
{
  "contract_version": "fq/reception-lan/v1",
  "task_id": "reception-20260827-001",
  "command_id": "nav-table2-001",
  "target_id": "table_2",
  "route_phase": "",
  "leg_index": 1,
  "state": "navigating",
  "accepted_at": "2026-08-27T14:22:00.000+08:00",
  "started_at": "2026-08-27T14:23:05.000+08:00",
  "completed_at": null,
  "result": null,
  "progress": {
    "message": "导航执行中"
  }
}
```

成功终态示例：

```json
{
  "contract_version": "fq/reception-lan/v1",
  "task_id": "reception-20260827-001",
  "command_id": "nav-table2-001",
  "target_id": "table_2",
  "route_phase": "",
  "leg_index": 1,
  "state": "succeeded",
  "accepted_at": "2026-08-27T14:22:00.000+08:00",
  "started_at": "2026-08-27T14:23:05.000+08:00",
  "completed_at": "2026-08-27T14:24:10.000+08:00",
  "result": {
    "success": true,
    "reached": true,
    "final_xyt": [0.995, 1.401, -0.320],
    "navigation_stopped": true,
    "message": "目标已到达"
  }
}
```

失败终态示例：

```json
{
  "contract_version": "fq/reception-lan/v1",
  "task_id": "reception-20260827-001",
  "command_id": "nav-table2-001",
  "target_id": "table_2",
  "state": "failed",
  "completed_at": "2026-08-27T14:24:10.000+08:00",
  "result": {
    "success": false,
    "reached": false,
    "navigation_stopped": true,
    "message": "路径执行失败"
  },
  "error": {
    "code": "NAVIGATION_EXECUTION_FAILED",
    "message": "未到达目标",
    "retryable": false,
    "details": {}
  }
}
```

命令终态至少保留一小时，保证大脑和VLA可以查询同一导航凭证。

### 8.2 整轮诊断小摘要

整轮证据增量在原命令 GET 中可选增加 `diagnostic_summary`（`fq/peer-diagnostic-summary/v1`、peer=nav、state_authority=false、最多 16 KiB），不改变原业务字段或请求。GET 只读取预生成缓存，不扫描、归档或采集；pending／unknown 与已封存但 partial 分开。原命令事件、消费者时序和停止证据变更的自动后台归档及版本／验证依据见[主文档整轮工程](多端联调_大脑日志与跨端诊断.md#rosbag-report-service)。采集回调统计不修改既有时效阈值；归档标识不成为动作授权。

## 9. 导航命令取消接口

**2026-11-02 日志专项核对的语义补充：** NAV 维护方说明，`navigation_stopped` 只表达其导航停止保证范围，不能推导全身／双手均停稳或控制资源全部释放。`started_at` 是进入导航执行状态的时间，不证明身体已经运动；`completed_at` 是首次终态记录时间，后续停止证据仍可能在相同 state／error 下更新。命令持久化以当前输出目录为范围：同目录重启可恢复历史，新会话换目录后当前 API 不保证还能查旧命令。文档中的至少一小时及源码的 3600 秒声明不能代替实际最低保存保证；本轮没有新增 TTL 清理。事件历史、最新回执与当前服务可查询范围必须分别解释。来源与源码版本见上述交付映射；生产实例未重新核验。

### `POST /v1/navigation/cancel`

请求：

```json
{
  "task_id": "reception-20260827-001",
  "command_id": "nav-table2-001",
  "reason": "operator_cancelled"
}
```

合同约定返回 HTTP 202 表示受理导航命令取消，不表示大脑整轮任务取消，也不单独证明物理停止。

当前大脑暂停／执行中跳过调用此接口后查询原命令，以实际 `navigation_stopped` 等回执核对停止；原命令可能已完成，不能要求所有情况都改写为 `cancelled`。停止尚未确认时保留原证据。source_gate 下网页“取消任务”也会经后台请求本接口，并单独记录选源全关；历史取消未确认不永久阻断新任务，当前执行条件仍由执行端判断。

当前独立实现的普通取消保留已审核定位会话，不因取消自动重播初始化；当前样本是否可用仍按实时质量和时效检查处理，不能仅凭 `localization_approved=true` 认为可以执行，也不自动批准新的定位基准。

<a id="nav-session-approval-20261111"></a>

### 首次批准与实时定位有效性（2026-11-11）

首次初始化仍须 Approve；同一定位会话中，score／inlier_ratio／coverage等质量波动或输入过期只使当前数据不可用，保留原localization_approved和localization_epoch，不再因此重复要求Approve。NAV沿原停止／新鲜观测／重规划恢复流程处理；Harness拿到ready=false、retryable=true时沿原等待分支恢复，数据有效后重新取得一致的新定位再精调。没有自动调用批准接口，也没有将旧坐标包装成新观测。

定位器从已初始化退回未初始化、新的requested_initial_pose或map_generation变化才视为定位基准变化：更新epoch、撤销旧批准并解除本次Arm／在途执行，需确认新的首次定位。Web进程重启本身也是新会话，原显式Lock和停止语义保留。地图、机器人、目标、坐标系和epoch不一致仍按原合同拒绝；未改实时质量、时效、原恢复等待和任务总预算阈值，长时间不恢复仍会按原流程结束任务。

本次改动仅在NX导航Web及关联指纹，需重启9882进程加载；大脑和VLA代码无须因本项更改重启。原问题、离线重放和运行边界见[会话批准恢复验证](多端联调_导航与定位.md#nav-session-approval-validation-20261111)。

<a id="nav-current-arrival-20261111"></a>
<a id="当前planner末端到达口径2026-11-11源码复核"></a>

## 当前Planner末端到达口径（2026-11-12源码更新）

2026-11-30，NX 的 Planner 启动覆盖将 `position_only_goal_tolerance`、`position_only_goal_trigger_tolerance` 均改为 0.28 m。接待流程中，中转点 2 和 1 号桌使用该档，冰箱点 `table_2` 继续使用 `precision_table2` 的 0.28 m。默认档和门口对齐档的两项均为 0.18 m。启动参数列表中后加载的 Planner 覆盖优先于 `navigation_sonic.launch.py` 默认值。现场重新启动包含 `nav2point` 的导航服务后，可用 `ros2 param get /nav2point_sonic position_only_goal_tolerance` 和 `ros2 param get /nav2point_sonic position_only_goal_trigger_tolerance` 确认两项均为 0.28。部署与离线对照见[位置档 28 cm 验证](多端联调_导航与定位.md#nav-position-only-28cm-20261130)。

2026-11-12按用户明确要求，仅将冰箱table_2对应precision_table2配置的捕获阈值precision_goal_trigger_tolerance和最终位置容差precision_goal_tolerance从0.18m改为0.28m。冰箱取消最终朝向后也使用该专属位置gate，不再被通用position_only的18cm覆盖；其他default／door_alignment／position_only配置仍为18cm，其他点不变。60cm提前停车和原生IDLE／实测稳定窗口确认保留，冰箱最终朝向仍由Harness调整。NX源码、原指纹及测试已写回，188项离线回归通过；本轮未重启NAV／设置运行参数／发动作，当前旧实例仍须按原正式入口加载匹配源码与启动覆盖才能使用28cm。修改及范围见[冰箱28cm验证](多端联调_导航与定位.md#nav-fridge-28cm-20261112)。

早间源码核查时NX没有运行NAV／9882／nav2point；同日14:45:01已通过正在运行的/nav2point_sonic参数服务只读复核，进程PID13993，当前continuous_planner_motion=true、planner_terminal_refinement_enabled=true。execution_backend.json选择planner；navigation_sonic.launch.py的参数列表后项planner_overrides覆盖前项Token默认值，以下门限已有本次运行参数证据，不能按nav2point声明的通用默认值解释当前入口。

当前Planner末端有一次提前停车：planner_initial_stop_distance_m=0.60、planner_stable_final_approach=false、unified_path_tracking=true；在目标直线距离及沿当前路径剩余长度均进入60cm内、且尚在所选捕获范围外时触发。停车确认后若已在所选最终容差内即可完成；否则继续沿原路线靠近再捕获停车。若已建立同原生实例的有效实测停车模型，预测停车也可能更早请求IDLE，因此60cm不是精确的物理停住位置。旧Token terminal_control_enabled=false，terminal_entry_distance=0.70不控制当前Planner路径；Planner类默认0.45m在unified模式下也不是该提前停车阈值。开冰箱Harness只在NAV完成并交接后接管，不会因其四向小步库已启用就自动关闭NAV末端。此前18cm运行依据保留在[末端生效核查](多端联调_导航与定位.md#nav-current-arrival-audit-20261111)。

2026-11-12修改前实时ROS参数与本轮日志确认旧18cm分工仍生效。普通末段track路径的Planner适配器最低名义速度为0.20；本轮完成前20秒，0.013—0.095m/s的小平移请求被转换为0.20名义输入，不能当成同比例身体低速。随后用户选择仅把冰箱两门限改为28cm，未移除60cm停车／未改其他点或速度映射；该源码更新尚待现场加载，不能把离线结果当真机通过。原测量见[冰箱低速与交接核查](多端联调_导航与定位.md#nav-fridge-low-speed-handoff-20261112)。

位置误差按map下当前机体定位与目标XY的平面欧氏距离计算。2026-11-11用户明确确认后，Planner对precision、default、door_alignment和position_only的捕获阈值与最终位置容差统一改为0.18m（此前分别为0.08m／0.10m）。捕获用于请求停车，最终测量仍须在18cm内，并经过原生参考及实测停止观察。原GoalArrivalGate要求final>=trigger，本次同步修改两项，未绕过该约束。Planner稳定窗取max(1秒、位置dwell、朝向dwell)，当前为至少1秒，不把发送零速度当停稳证明。14:45运行参数已确认四类位置门限均为18cm；原修改验证与备份见[导航末端核查](多端联调_导航与定位.md#nav-current-arrival-audit-20261111)。

2026-11-11随后按用户确认修改当前源码：冰箱table_2仍选precision_table2位置配置，但在原_plan_world_goal以reviewed_object_id／agent_target_id识别冰箱点，将该执行计划final_orientation_required=false、goal_mode=position_only。大脑原请求、goal_xyt及命令身份不改；下发Pose不携带最终朝向，NAV位置达标并停稳后不做最终转向，Web普通完成回报也不再要求该点角度通过。保留60cm一次提前停车、后续沿原路径靠近、18cm捕获／最终位置及原停稳确认；最后身体朝向交给开冰箱Harness。普通目标及relay2门前对齐仍按各自原请求要求朝向，名义容差15°（触发值8°）；原table_2的8°／5°参数保留为历史配置，不再用于新冰箱计划的最终朝向门槛。此次只写回NX源码，需重启9882导航Web进程加载后生成新计划，尚未真机复测；大脑、VLA及adapter均不因这项修改自动重启。验证见[冰箱位置交接](多端联调_导航与定位.md#nav-fridge-position-only-20261111)。

**其他仍要求最终朝向的计划继续使用planner_latch_yaw_on_entry=True。** 朝向纠偏过程中一旦原测量进入名义容差，即锁存yaw_entry并请求停车；之后当前位置在最终位置容差内（本次修改后18cm）且站稳，可以凭该历史朝向进入证据完成，不强制最终yaw仍在8°／15°内。nav2point发送TERMINAL_REACHED_YAW_ENTRY结构消息，Web验证原目标／goal_stamp／原采样／时间及当前位置／站稳后接受，并跳过普通Bool分支的最终yaw复查。因此名义角度容差不是当前实现对“最终停稳角度”的保证；该路径没有另一个明确的最终角度上限。不能把NAV成功直接解释为已经满足Harness实时±5°。

同日纯函数反例回放：同命令原yaw_entry为7°、门限8°，最终位置4cm且提供站稳事实、最终yaw为20°，实际valid_yaw_entry_completion返回True。这是合成输入下的合同分支验证，不是现场20°实测，也不是将配置改成20°。源码、启动参数合并及回放证据见[导航末端核查](多端联调_导航与定位.md#nav-current-arrival-audit-20261111)；本轮未修改逻辑或容差。

## 10. 推荐错误码

| 错误码 | 含义 |
|---|---|
| `INVALID_REQUEST` | 请求字段错误 |
| `UNSUPPORTED_CONTRACT_VERSION` | 契约版本不支持 |
| `COMMAND_ID_CONFLICT` | 同ID不同请求体 |
| `NAVIGATION_BUSY` | 已有活动导航 |
| `INVALID_FRAME_ID` | 非map坐标系 |
| `INVALID_GOAL_XYT` | 坐标非法或不匹配审核合同 |
| `INVALID_ROUTE_PHASE` | 路由阶段错误 |
| `INVALID_LEG_ORDER` | 门段/导航顺序错误 |
| `INVALID_MOTION_MODE` | 动作模式错误 |
| `VLA_ACTION_PORT_OWNED` | VLA仍占用动作通路 |
| `WAITING_OPERATOR_APPROVAL` | 等待9882人工审核，通常作为状态而非失败 |
| `SAFETY_NOT_READY` | Gateway/Token/定位等未就绪 |
| `NAVIGATION_EXECUTION_FAILED` | 导航执行失败 |
| `COMMAND_NOT_FOUND` | command_id不存在；不能据此推断先前动作未执行 |
| `BRAIN_CONTROL_DISABLED` | 独立入口收到旧联合授权字段 |
| `NAVIGATION_INPUT_INTERRUPTED` | 导航输入中断／时效检查失败，查看具体源与样本年龄 |
| `NATIVE_SAFETY_LATCHED` | SONIC 原生保护已锁存；历史实例包含 `PLANNER_TIMING_REFERENCE_ANCHOR_MISSED`，具体恢复方式以运行版本回包为准 |
| `NATIVE_SAFETY_STATE_UNAVAILABLE` | 当前 SONIC 安全状态不可核验，导航拒绝准入 |

上述两种 native 错误的受理前 HTTP 409 与执行中失败不能混同；大脑分类规则见[提交拒绝与不确定事务](接口说明_大脑%20Brain.md#92-提交拒绝与不确定事务)。

2026-11-02 NAV 源码修复增加原生观察字段 `thermal_handoff_ready_pending`：温度保护的预检 `AUTOMATIC_READY` 只表示等待原生恢复回执，不单独表示永久失格或恢复成功。`thermal_recovery` 在等待阶段对应原因 `NATIVE_RECOVERY_RECEIPT_REQUIRED_AFTER_READY`；真实交接／其他故障仍进入人工处理。只有同一原生实例和温度事件代次的明确 `COOLED_TO_STANDBY`，配合完整保持回执、无真实交接及其他故障，才能核对恢复，之后仍须重新准备并通过导航准入。此修复尚未部署，运行态仍以实际版本为准；复验与未通过范围见[冷却恢复核查](多端联调_导航与定位.md#nav-thermal-recovery)。

错误按运行版本解释；旧 `INVALID_LEG_ORDER`、`VLA_ACTION_PORT_OWNED` 不代表当前独立模式仍强制旧握手。真实原错误与逐次参数见[导航联调](多端联调_导航与定位.md)。

## 11. 与VLA动作端口对齐

当前 source_gate：大脑核验 NAV 结果后选通 VLA；操控结束后由大脑选回 NAV，NAV 自行恢复所需 Planner 模式。选源不是模式恢复，也不是停稳证明，完整真机交接尚未验收。当前合同见[接收源开关](接口说明_机器人统一网关.md#sonic-接收源开关source_gate)。

2026-11-10 NAV 源码移除旧 relay／TCP 5556 连接探测：目标受理和自动 Arm 等待不再要求该端口存在 ESTAB 会话，也不以连接缺失报告 `VLA_ACTION_PORT_OWNED`。目标受理后沿原流程恢复 Arm，执行前仍要求定位及批准、`navigation_armed`、Gateway 和 Token 就绪；电机健康、原生保护、命令身份和互斥规则保留。状态中的 `navigation_transport_ready` 改为实际 `gateway_ready && token_ready`，旧 `--navigation-relay-host` 参数仅保留启动兼容。此项已修改远端源码，运行实例是否已加载及测试范围见[接管修复记录](多端联调_导航与定位.md#nav-port-ownership-after-vla-20261110)。

同日后续源码补齐独立入口已有 `G1_SOURCE_GATE_ENABLED=1` 下的适配器生命周期。NAV 复用原生本地 source-status 读取器核对控制器、receiver、revision 和无待处理请求；选通 VLA／none 时停止全部 NAV 发包，保留原反馈／ROS 状态观察，状态 `body_source_gate` 标明当前阶段，ready 为 false。正常让权不因 STREAMED MOTION 模式事件退出，也不向 VLA 发送退出 HOLD。切回 navigation 后由原适配器执行有界 Planner IDLE 准备，沿原模式 ACK 和 ACK 后新反馈确认链重新就绪；重置策略及旧目标／速度缓存，等待新导航输入及原 Arm／软件停止门。Arm 本身仍是本地导航标志，不代替原生模式确认。

2026-11-11实机暴露幂等重入后补核：真正换模式可走新切换ACK；已在Planner／IDLE时，不强求新的切换日志或新generation。后一分支须有本次请求后的新原生START确认，并匹配同实例、当前active／ready的mode0参考和推进且新鲜的反馈；旧参考自身不能单独放行。该保留IDLE确认不伪造SWITCH事件或物理停止事实。真实准备超时保留只读状态、不自动重复START；失败闭锁在同receiver／revision下不会因一次source查询中断后恢复而解除。实际双向与原生语义审计见[复核记录](多端联调_导航与定位.md#nav-pair-audit-20261111)，完整真机往返仍待复验。

同日修复非formal路径的首帧循环等待：切源清旧速度后，原Planner准备及Arm等检查通过时，Token可报告ready=true、waiting_first_command=true、gate_reason=waiting-command，允许Agent先派发新目标。此时继续发布原IDLE，不借用旧速度，也不声明已经行走。收到新目标的首帧即结束等待并恢复原命令时效检查；运行中指令过期、错误输入及已有保护不改。没有新增等待超时、速度阈值或人工确认；formal路径保留原规则。此修复需重启导航adapter进程加载，仅重启大脑／网页或保留旧adapter的NAV HTTP重启不生效。[死锁复现与修复回归](多端联调_导航与定位.md#nav-first-command-deadlock-20261111)。

启动、正常发布和退出路径均核对选源；选源未知／pending、控制器或 receiver 身份改变时不输出，未知停止仍保持未知。相同 NAV 选源下未预期的原生模式抢占、真实保护、模式确认失败仍按故障处理，不自动循环重发 START。未启用该原入口开关的其他模式保持原行为；不新增大脑控制接口、任务循环或后台监督器。源码已写回 NX，但未启动适配器或进行真机往返；具体验证和备份见[同一修复记录](多端联调_导航与定位.md#nav-port-ownership-after-vla-20261110)。

**以下保留旧共享端口时序，仅供历史排障：**

```text
DREAM导航停止并返回succeeded
→ VLA验证导航凭证
→ VLA取得动作端口并执行
→ VLA停止策略
→ VLA返回navigation_port_ready=true
→ 大脑按当前证据策略确认；照片开关开启时额外完成图片判真
→ 大脑提交下一段DREAM导航
```

DREAM收到导航请求时，如果 VLA 仍占用动作通路，必须拒绝或保持安全等待，不能同时向动作入口发送控制。

## 12. DREAM侧完成判据

当前独立 NAV 的验收按[真机验收矩阵](多端联调_大脑导航操控真机.md#5-后续验收矩阵)。以下清单保留原 v1 四段合同的完成要求，不是当前五点／direct-v1 验收清单。

- 大脑、VLA可通过局域网访问8001只读接口；
- 大脑可以提交并轮询四段导航；
- 四段使用统一task_id和不同command_id；
- relay2/relay3采用本文新坐标；
- relay2未成功时不执行relay3，relay3未成功时不执行table1；
- HTTP 202不被当作到达；
- 终态包含真实 `result.success`、时间和导航停止状态；
- 到达table2不会自动触发VLA；
- 固定自动队列已关闭；
- 本轮DREAM不打开RealSense；
- VLA查询原导航command_id时能得到相同终态。


## 协议模拟与控制器凭证扩展（2026-09-28）

本节只适用于旧协议模拟与旧 BodyAdapter，source_gate 不使用该控制器凭证交接。

本项目新增两个独立的本机协议模拟进程，用正式单罐请求与查询接口验证共用大脑流程。默认成功是模拟场景结果，不是现场动作或传感器验收；弱证据不会被大脑提升为物体成功。使用方法与差异见[模拟真机接口说明](接口说明_模拟真机.md)。

本轮另增加可选状态字段 `control_receipt`，版本 `fq/control-receipt/v1`。NAV 在 `/v1/status` 中返回 `to_nav/navigation`。字段绑定 `task_id`、`source_command_id`、`kind`、`controller`、`active_command_id=null`、`confirmed=true` 和带时区的 `observed_at`。具体时效与来源要求见上述说明。

这是新增目标契约，尚未声称真机实现。2026-10-08 起大脑把它当作可选：服务无此字段时，在原命令已停止、两侧无活动命令且通路就绪的条件下放行，记为 `transport_ready_without_receipt`；返回了该字段的仍须核验通过。这只是联调放行规则，通路空闲仍不等于目标控制器已经接管，真机适配仍应从实际控制器生成该凭证。大脑具体判断统一见[大脑接口第 8.3 节](接口说明_大脑%20Brain.md#83-控制交接与人工跳过)。
