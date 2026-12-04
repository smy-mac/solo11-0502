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
```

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
| `pallet configure-isolation` | `source, personnel, zones, edges, tests`。`personnel` 为人员侧区域（通常 H）。边给出 `id, src, dst, (gate)`，无 `gate` 的边始终连通。试车按 `test, machine, direction, grade, zone, hold_open` 声明活动区域与全程须保持打开的隔离门 |
| `pallet register` | `source, revision, (vehicle), (board), (opening)`。`vehicle` 包含 `id,size`，`board` 包含 `id,position,size,capacity,(vehicle)` |
| `pallet load` | `session, vehicle, board, receipt` |
| `pallet route` / `reserve` | `kind, vehicle, target, session, config_version`。`reserve` 另需 `plan`，可附上 `route` 返回的 `steps` 复验 |
| `pallet issue` / `resume` / `cancel` | `issue` 用 `plan,revision,segment`，`resume` 用 `plan,revision`，`cancel` 用 `plan` |
| `pallet arrive` | `instruction,segment,generation,components,board,src,dst,direction,receipt` |
| `pallet recover` | `fault,edge,location_version` |
| `bay open-session` | `session,kind,vehicle,board,requester,attendant`。`kind` 为 `store` 或 `retrieve` |
| `bay door` | `session,side,state,(purpose)`。`side` 为 `inner` 或 `outer`，取车外门开启时 `purpose` 为 `prepare` 或 `collect` |
| `bay gate` | `session,gate,state,(confirm)`。`state` 为 `locked` 或 `open`，登记独立确认的隔离门实位。外门开启期间打开门时，`confirm` 给出其余承载隔离的锁门在本次开门轮次的当前确认回执 |
| `bay exit` / `witness` | `session,opening`，见证另引用 `exit_id` |
| `bay incident` | `session,side,state,observation`。复核另给 `verify:true,inner,outer`，`inner` 与 `outer` 为当前可信门位 |
| `bay release` / `collect` / `close-session` | 均需 `session`。`release` 可附 `test` 择定本轮开门准入的试车。`collect` 另给 `vehicle,board,recipient,receipt`。实交后可关锁外门再结会话。存车实到完成且两门关锁后可结会话 |
| `machine register` | `machine,model,components,directions,grades`。`components` 为部件名到循环阈值的映射。`grades` 项含 `id,loaded,max_mass` |
| `machine start-test` / `complete-test` | 发起用 `machine,test,direction,grade,(confirm)`，完成用 `test,receipt`。配置隔离的账中，未登记的试车或连通人员侧的试车在发起时拒绝 |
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
| `rejected`，2 | `PALLET_CAPACITY`, `NODE_LIMIT`, `UNREACHABLE`, `SCALE_UNSUPPORTED`, `POSITION_BLOCKED`, `RESOURCE_COMMITTED`, `COMMITMENT_LOST`, `CLEARANCE_REQUIRED`, `CLEARANCE_CHANGED`, `DOOR_INTERLOCK`, `BAY_ISOLATED`, `COLLECTION_MISMATCH`, `SEGMENT_ORDER`, `RECEIPT_MISMATCH`, `STALE_GENERATION`, `STALE_VERSION`, `STALE_TIME`, `SELF_INSPECTION`, `TRIAL_SCOPE`, `CYCLE_THRESHOLD`, `RECOVERY_EVIDENCE`, `COMMAND_ID_CONFLICT`, `RECEIPT_CONFLICT`, `INVALID_ISOLATION`, `TEST_NOT_CONFIGURED`, `TEST_SCOPE_MISMATCH`, `TEST_NOT_ADMITTED`, `TEST_ALREADY_RUN`, `ISOLATION_LOST`, `GATE_ALREADY_AT_POSITION`, `GATE_HELD_OPEN`, `GATE_CONFIRMATION_REQUIRED`, `STALE_GATE_CONFIRMATION` |
| `input_error`，3 | `REQUEST_FILE`, `INVALID_ENVELOPE`, `INVALID_DATA` |
| `retry`，4 | `LOCK_BUSY`，整次请求可原样重试 |
| `error` 或审计差异，5 | `STORAGE_ERROR`, `FIXTURE_CONFLICT`，或 `differences` 中逐对象实际值、重放值及来源序号 |

`UNREACHABLE` 的明细给出具体 `OCCUPIED`、`UNKNOWN_COVERAGE`、`COMMITTED`、`SESSION_BOARD`、`EDGE_LIMIT` 或 `NODE_LIMIT` 及资源。搜路最多支持 9 个节点、7 块板。按板 ID、边 ID 推进并去重。样例的路线是 `B: U→Q`、`A: T→U→L→H`。机构代次、资格、占位与门授权在发令时复验。

## 账务与交班

`pallet.py` 管适配和保管，`routing.py` 按同时占位搜索，`bay.py` 管人员与门位，`machine.py` 管部件、试验及停机，`dispatch.py` 把承诺、指令和实到放进同一账务流程。`store.py` 保留命令和变更事实，使用 SQLite 唯一实占、唯一载车绑定、排他承诺及外键。审计按接受事实重建实体及占用索引，拒绝写入历史且没有实体变更。可在测试中在落位写入后、循环写入前注入存储失败，重新打开账文件核对事务回滚。

取车交班先准备外门、记录退出及独立清场，关闭并锁好外门。前几段维持内门锁闭，跨 H 的段落前打开内门。托盘到 H 后关锁内门，核准交付，记录外门本次实开及独立实交。停机交班保存故障段的最后可信落位，未知区域继续占用。检修工单、定位证据和匹配方向及等级的试验齐备后才能签发受控恢复。重新开门交班冻结未发段，新清场后以 `resume` 从实位续算，已到 Q 的 B 保持在 Q。

## 按实际隔离放行

未配置 `config:isolation` 的旧账沿用原流程：开外门、核准交付和结会话都以全部机构停稳为条件。配置隔离后，`isolation.py` 用区域无向图判定人员侧（`personnel`，通常 H）与试车活动区域是否仍被隔断。边上的具名门只有在**已确认锁定、且不被运行试车要求全程保持打开**时才切断通路；从未确认实位的门按不可信处理（视为连通，故障安全）。没有登记在配置里的试车不能证明可与交车并行，`start-test` 直接拒绝。

`bay gate` 登记门的独立实位确认（`locked`/`open`），每次确认带开门轮次 `opening` 与门位版本，历史留痕。外门开启期间要打开一道门时，其余仍承载隔离的锁门必须给出**本次开门轮次、当前版本**的锁定确认；轮次或版本过期的确认不能替代当前确认（`STALE_GATE_CONFIRMATION`）。只按换接后的目标门位做一次连通检查会放过两门皆开的中间态，因此每一步门位变更都以当前实位单独验收。

本实现接入值班流程的办法是**择定试车的准放制**：值班员在外门仍锁闭时用 `bay release --test <试车>` 选定本轮开门要放的一场试车，系统核验其要求保持打开的门即使全部打开，人员侧仍与各活动区域隔断，并把准放凭证绑定到本次开门轮次。外门实开与 `collect` 核销都重新核对当前实位隔离；准放后轮次过期或实位变化使隔离失效时，即使凭证原样保留也拒绝开门，车仍在 H、仍与原板绑定。外门开启后只有被准放的试车能 `start-test`，另一场此时以 `TEST_NOT_ADMITTED` 拒绝，账面看不到其实体或活动指针。在途托盘指令与故障恢复指令对开门的限制不变。

以串联 H—J—K（门 a 在 H—J、门 b 在 J—K）为例：两门确认锁定、K 上有不要求开任何门的空载试车 Z 运行时，车辆实到 H 即可开外门交接，无须停 Z。待做的 X（全程开 a）、Y（全程开 b）同处 K 且分用不同机构时，择定 X 即保留 a 的开位、由 b 隔离，实际可开 a 并启动 X；Y 在本轮以未准放拒绝。外门保持开启时可换接隔离：先确认 b 锁定，再关闭 a、凭 a 的当前锁定确认打开 b，两步各自独立验收，中途任一门的确认缺失或过期都会被拒。

后续边界包括多交接间取车排队、跨搬运单元接驳、多改造时窗库位切换、按历次载荷谱折算疲劳、临时替代托盘与转板、长期滞留车辆保管移交、离线班组终端证据汇合、按取车期限优化重排。
