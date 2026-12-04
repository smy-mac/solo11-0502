# 立体车库托盘存取与交车账

本项目在 SQLite 中记录合成训练车库的保管、门位、搬运承诺、实到和检修。全部指令、回执、型号、额定值及试验均为离线模拟记录。适用于 Python 3.11+，依赖 Python 标准库。

```sh
python3 -B -m carpark --help
python3 -B -m carpark --db /tmp/carpark-training.sqlite init
python3 -B -m carpark --db /tmp/carpark-training.sqlite demo
python3 -B -m carpark --db /tmp/carpark-training.sqlite pallet show
python3 -B -m carpark --db /tmp/carpark-training.sqlite audit --at 18
python3 -B -m carpark --db /tmp/carpark-training.sqlite audit --history
python3 -B -m unittest
python3 -B -m unittest tests.test_weighing -v
```

`tests/test_weighing.py` 用临时 SQLite 账演练过磅批次与停稳判档：共用批次下 B 的重档证据如何经批次修正量决定 A 的 N 档发令、不同批次为何挡住 A、T→U 边限重 2400 为何即使重档合格也拒发、具备人工选档能力的 M 的默认处置与轻档观察两条路径及重档到限工单裁定、冲突证据回退，以及 JSON 命令入口全流程。

首次 `demo` 模拟取车、无清场拒绝、移走挡路托盘、错车拒领与正式实交。对同一演示账重跑返回原裁定，提交序号保持不变。`init` 安装并保留模式版本 1。`pallet`、`bay` 和 `machine` 各接受 `show --at <提交序号>`，也各接受 `import-fixture normal` 和 `import-fixture failure`。每个夹具从各自新初始化的账开始。托盘夹具分别登记界内和超额载荷，交接夹具检查开门、退出见证、重开和互锁，机构夹具检查空载计次、自验拒绝及空载证据的复役范围。

## 请求与响应

各个写命令接收一个 UTF-8 JSON 文件路径。以下示例可在初始化后用 `bay open-session /tmp/session.json` 执行。

```json
{
  "id": "duty-01",
  "actor": "duty",
  "time": 1,
  "expected": {"bay:H": 0, "session:S": 0},
  "data": {
    "session": "S", "kind": "retrieve", "vehicle": "VA",
    "board": "A", "requester": "owner", "attendant": "duty"
  }
}
```

```json
{"data":{"session":"S"},"reason":"OK","seq":1,"status":"accepted","versions":{"bay:H":1,"session:S":1}}
```

本厂景使用调用方提供的整数业务时刻。事实重放按 `seq` 排序。`expected` 的键来自查询输出，值为对象版本，`0` 表示对象当前缺席。事务在执行领域判断前核对提供的版本。`load` 必须给出车与板版本，`issue` 另须提供计划修订与段号，`arrive` 须提供发令时机器及部件代次，`recover` 须提供定位版本。同 ID 和规范化请求返回原裁定。同实交或运动回执再传也返回原裁定，回执内容变更则拒绝。

| 字段 | 含义与单位 |
|---|---|
| `id`, `actor`, `time`, `expected`, `data` | 命令 ID、操作者、业务时刻、版本表、命令数据。时刻为非负整数，以训练账统一时标计 |
| `size`, `capacity`, `limit` | `[长,宽,高,质量]`，前三项毫米、末项千克，均为正整数，上限含等号。托盘 `capacity` 末项为车辆净重 |
| `combined` | 装车后长宽取车板较大值，高度和质量相加。空板使用自身规格。方向固定 |
| `source`, `revision`, `opening` | 合成数据来源与规格修订。期初车板 `opening` 为布尔值，交接间 `opening` 为人员门实开序号 |
| `position`, `unknown`, `last_trusted`, `coverage` | 实位或在途记录。未知板的实位为 `null`，车辆查询为 `unknown`，候选覆盖保留阻塞。车库外显示 `outside` |
| `generation`, `components`, `qualification` | 机器代次、部件代次映射、机器资格版本。部件另有维修 `revision` |
| `cycles`, `lifetime`, `threshold`, `history` | 部件按 `方向\|等级` 的当期循环、累计循环、限制阈值及复位档案 |
| `plan`, `revision`, `segment`, `cursor`, `active` | 计划 ID、计划修订、从 1 起的段号、已完成普通段数、当前指令 |
| `instruction`, `receipt`, `evidence`, `seq` | 发令的命令 ID、独立业务回执 ID、依据命令 ID、提交序号 |
| `fault`, `order`, `trial`, `round`, `location_version` | 故障、检修工单、独立试验、同轮定位证据组、定位版本 |

### 公开命令数据

下表列出的字段写入 `data`。斜线连接同类命令，括号表示可选字段。

| 入口 | 数据 |
|---|---|
| `pallet configure` | `source, nodes, edges, (recovery)`。节点按 ID 提供 `limit, kind, level, (machine)`。边提供 `id, src, dst, machine, direction, limit, (carrier)`。恢复边另有 `original`，边内位置写作 `inside:<边ID>` |
| `pallet register` | `source, revision, (vehicle), (board), (opening)`。`vehicle` 包含 `id,size`，`board` 包含 `id,position,size,capacity,(vehicle)` |
| `pallet load` | `session, vehicle, board, receipt` |
| `pallet weigh` | `batch, items, corrections, (source)`。`items` 为 `[{vehicle,reading}]`，`reading` 是该车净重读数（kg）；`corrections` 是该批次尚有可能的整数零点修正量列表（如 `[-1,1]`）。实际净重为读数加修正量，同批共用一个修正量，不同批独立 |
| `pallet route` / `reserve` | `kind, vehicle, target, session, config_version`。`reserve` 另需 `plan`，可附上 `route` 返回的 `steps` 复验；响应 `data.gates` 给出每段的重量/档位裁定投影 |
| `pallet grade-evidence`（`machine grade-evidence` 同入口） | `observation, machine, board, batch, plan, segment, direction, grade, generation, components, source, (evidence 作 observation 别名),(revision)`。登记停稳时本机按原最小够用规则落入的**带载档**；只采纳与当前车板绑定、过磅批次、机构代次和本次待发段全部核对一致的独立观察 |
| `pallet readiness` | `plan`。逐段返回 `gate`：候选组合重量、各候选对应的自动档、唯一档/覆盖档、资格探测、限制问题与所需观察 |
| `pallet issue` / `resume` / `cancel` | `issue` 用 `plan,revision,segment`，可选 `grade` 显式人工指定带载档（仅机构 `manual_grade` 开启时，且须承受全部剩余可能重量）；`resume` 用 `plan,revision`，`cancel` 用 `plan`。指令记录 `grade` 与 `grade_source`（`registered`/`auto`/`covering`/`manual`）及 `weight_batch`,`weight_candidates` |
| `pallet arrive` | `instruction,segment,generation,components,board,src,dst,direction,receipt` |
| `pallet recover` | `fault,edge,location_version` |
| `bay open-session` | `session,kind,vehicle,board,requester,attendant`。`kind` 为 `store` 或 `retrieve` |
| `bay door` | `session,side,state,(purpose)`。`side` 为 `inner` 或 `outer`，取车外门开启时 `purpose` 为 `prepare` 或 `collect` |
| `bay exit` / `witness` | `session,opening`，见证另引用 `exit_id` |
| `bay incident` | `session,side,state,observation`。复核另给 `verify:true,inner,outer`，`inner` 与 `outer` 为当前可信门位 |
| `bay release` / `collect` / `close-session` | 均需 `session`。`collect` 另给 `vehicle,board,recipient,receipt`。实交后可关锁外门再结会话。存车实到完成且两门关锁后可结会话 |
| `machine register` | `machine,model,components,directions,grades,(weighing),(manual_grade)`。`components` 为部件名到循环阈值的映射。`grades` 项含 `id,loaded,max_mass`。`weighing:true` 启用待核过磅单与停稳判档受理；`manual_grade:true`（隐含 `weighing`）允许 `issue` 显式指定覆盖全部剩余可能重量的带载档 |
| `machine start-test` / `complete-test` | 发起用 `machine,test,direction,grade`，完成用 `test,receipt` |
| `machine fault` | `machine,fault,direction,grade,generation,components,description` |
| `machine work-order` / `repair` | 工单用 `order,machine,direction,grade,(fault)`，维修用 `order,component,replacement,report,(reset)` |
| `machine trial` / `reinstate` | 试验用 `order,trial,direction,grade,passed,method,report`，方法为 `bench` 或 `isolated`。复役用 `order,trial` |
| `machine locate` | `fault,instruction,round,candidate,source`。显式重开一轮用 `restart:true`，省略候选与来源 |

### 状态与裁定

| 对象 | 状态或顺序 |
|---|---|
| 门 | `locked ↔ closed ↔ open`。异常观测冲突可登记 `unknown`，独立当前门位复核后恢复可信。外门重开使旧退出、清场和未发授权失效 |
| 会话 | `active → collected → closed`，存车会话从 `active` 直接结案。实交才解除车与板绑定 |
| 计划 | `ready` 可按顺序发令，`frozen` 等待从实位续算，`completed` 已完成，`cancelled` 已停止未来发令。已发段的保护继续有效 |
| 指令 | `issued → arrived`，或 `issued → sealed → recovered`。受控恢复使用新指令和新回执 |
| 故障 | `pending → repair → trial_pending → recovery_ready → recovering → closed`。无在途中断的故障可在复役后直接结清 |
| 保管 | `outside` 尚未上板，`stored` 由绑定托盘承担保管，`departed` 已实际交车。空板仍保留实位 |

| `status` 与 CLI 退出码 | 常见 `reason` |
|---|---|
| `accepted`，0 | `OK`。查询或审计返回提交序号与实体，核对使用 `ok` |
| `rejected`，2 | `PALLET_CAPACITY`, `NODE_LIMIT`, `UNREACHABLE`, `SCALE_UNSUPPORTED`, `POSITION_BLOCKED`, `RESOURCE_COMMITTED`, `COMMITMENT_LOST`, `CLEARANCE_REQUIRED`, `CLEARANCE_CHANGED`, `DOOR_INTERLOCK`, `BAY_ISOLATED`, `COLLECTION_MISMATCH`, `SEGMENT_ORDER`, `RECEIPT_MISMATCH`, `STALE_GENERATION`, `STALE_VERSION`, `STALE_TIME`, `SELF_INSPECTION`, `TRIAL_SCOPE`, `CYCLE_THRESHOLD`, `RECOVERY_EVIDENCE`, `COMMAND_ID_CONFLICT`, `RECEIPT_CONFLICT`,
`INVALID_BATCH`, `INVALID_WEIGHING`, `INVALID_CORRECTION`, `BATCH_EXISTS`, `BATCH_VEHICLE_CONFLICT`,
`VEHICLE_NOT_FOUND`, `WEIGHING_DISABLED`, `INVALID_EVIDENCE`, `EVIDENCE_EXISTS`, `EVIDENCE_BINDING`,
`EVIDENCE_INCOMPATIBLE`, `GRADE_UNCERTAIN`, `MANUAL_GRADE_DISABLED`, `GRADE_NOT_COVERING` |
| `input_error`，3 | `REQUEST_FILE`, `INVALID_ENVELOPE`, `INVALID_DATA` |
| `retry`，4 | `LOCK_BUSY`，整次请求可原样重试 |
| `error` 或审计差异，5 | `STORAGE_ERROR`, `FIXTURE_CONFLICT`，或 `differences` 中逐对象实际值、重放值及来源序号 |

`UNREACHABLE` 的明细给出具体 `OCCUPIED`、`UNKNOWN_COVERAGE`、`COMMITTED`、`SESSION_BOARD`、`EDGE_LIMIT` 或 `NODE_LIMIT` 及资源。搜路最多支持 9 个节点、7 块板。按板 ID、边 ID 推进并去重。样例的路线是 `B: U→Q`、`A: T→U→L→H`。机构代次、资格、占位与门授权在发令时复验。

## 过磅批次与停稳判档

`pallet weigh` 登记过磅单：具名批次、每辆车的净重读数，以及该批次尚有可能的整数零点修正量候选集合。实际净重 = 读数 + 修正量；同一批次的所有车辆共用同一个修正量，不同批次相互独立。托盘自重（车板 `size` 末项）与其余尺寸始终取登记值，只有质量分量按候选修正量展开为一组可能的组合重量。没有过磅单的旧车仍按登记重量走原来的定值适配，旧计划、旧回执与旧演示不受影响。

对 `machine register` 时带 `weighing:true` 的机构，可在段发令前登记 `pallet grade-evidence`（或 `machine grade-evidence`）。证据内容是该板停稳时在本机按**原来的最小够用规则**（在 `loaded` 档中取 `max_mass` 最小、再按档 ID）落入的带载档。受理前逐项核对：证据观察 ID 与来源、当前车板绑定（板上在绑车辆必须属于所报批次）、批次存在、机构代次 `generation/components` 与当前一致、计划处于 `ready` 且无在途指令、`segment` 正是当前待发段、段的板/机/方向一致、计划仍持有该段资源、板停在段源位且无未知覆盖、机构空闲、所报档位是本机带载档。随后用每个候选修正量计算预测档位，只保留预测等于所见档位的修正量；若交集为空，以 `EVIDENCE_INCOMPATIBLE` 退回整份证据且不写任何实体，先前成立的证据、批次收敛结果和已确认实到全部保留。收敛结果写在 `batch:<批次>` 上，对同批其他车辆的后续段同样生效。证据只是凭证：它不清场、不发令、不产生指令，也不能替代实到；发令后的档位以当次指令为准，事后证据不会改账或改计次。

预留（`reserve`/`resume`）仍按既有同时占位搜路保住路线全部资源，但不再要求每个后段当场取得机械资格：重量/档位尚不确定的段只在响应 `data.gates` 与 `pallet readiness` 中给出裁定投影。真正 `issue` 时：

1. 该段当前**所有**候选组合重量都必须通过车板承载（车辆候选净重 ≤ 托盘 `capacity` 末项）、边限重（`edge.limit` 末项）和目的库位限重（节点 `limit` 末项），否则分别以 `PALLET_CAPACITY`、`EDGE_LIMIT`、`NODE_LIMIT` 拒绝；
2. 无过磅单或机构未启用受理时，沿用 `machine.classify` 的登记重量最小够用档；
3. 有过磅单且各候选对应的自动档唯一（证据已收敛，或档带本身覆盖全部候选）时，指令落在该档，`grade_source=auto`，并照常做故障/试验/循环阈值/机构占用等 `machine.qualify`；
4. 候选对应多个档且机构只支持自动判档（`manual_grade` 缺省为 false）时，以 `GRADE_UNCERTAIN` 拒绝，`detail.needed` 给出还需哪一份 `grade-evidence` 及其绑定字段；值班员可用 `pallet readiness` 查到具体哪一段不能发；
5. 机构配置 `manual_grade:true` 时，值班员可在 `issue` 数据中显式给 `grade`，所选档必须能承受全部剩余可能重量，否则 `GRADE_NOT_COVERING`；该次记 `grade_source=manual`，只改变实际运行与计次档位，不收敛批次；
6. **默认处置（已定政策，不另做开关）**：对具备人工选档能力的机构，未显式给档且自动档不唯一时，`issue` 默认选择承受全部剩余可能重量的最小带载档（`grade_source=covering`）立即发令；`reserve` 响应与 `readiness` 的 `decision` 同时公开 `can_issue_now:true`、`default_grade` 以及“先登记停稳轻/重档观察再走唯一低档”的替代路径。只支持自动判档的机构默认仍是 `await-evidence`。

演练参数即 `tests/test_weighing.py`：读数 1800、空板 600，候选修正 `{-1,+1}` 对应组合重量 `{2399,2401}`；M、N 的轻档上限 2400、重档上限 2401。共用批次账中 B 的重档证据把批次收敛到 +1，于是 N 的 A 段重档获准；不同批次账中 A 的批次仍有两种修正，N 无人工选档，A 在自身判档到来前留在 T；T→U 边限重改为 2400 后，A 的 2401 候选在边限处被拦。人工 M 的另一账中预置轻档余两次、重档余一次：默认走重档后重档循环到限、工单可受理且批次仍有两候选；先登记真实轻档观察则批次收敛到 −1、轻档完成，重档到限工单以 `WORK_ORDER_NOT_DUE` 拒绝。

## 账务与交班

`pallet.py` 管适配和保管，`weighing.py` 管过磅批次、修正量候选、判档证据与发令重量闸门，`routing.py` 按同时占位搜索，`bay.py` 管人员与门位，`machine.py` 管部件、试验及停机，`dispatch.py` 把承诺、指令和实到放进同一账务流程。`store.py` 保留命令和变更事实，使用 SQLite 唯一实占、唯一载车绑定、排他承诺及外键。审计按接受事实重建实体及占用索引，拒绝写入历史且没有实体变更。可在测试中在落位写入后、循环写入前注入存储失败，重新打开账文件核对事务回滚。

取车交班先准备外门、记录退出及独立清场，关闭并锁好外门。前几段维持内门锁闭，跨 H 的段落前打开内门。托盘到 H 后关锁内门，核准交付，记录外门本次实开及独立实交。停机交班保存故障段的最后可信落位，未知区域继续占用。检修工单、定位证据和匹配方向及等级的试验齐备后才能签发受控恢复。重新开门交班冻结未发段，新清场后以 `resume` 从实位续算，已到 Q 的 B 保持在 Q。

后续边界包括多交接间取车排队、跨搬运单元接驳、多改造时窗库位切换、按历次载荷谱折算疲劳、临时替代托盘与转板、长期滞留车辆保管移交、离线班组终端证据汇合、按取车期限优化重排。
