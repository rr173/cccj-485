# 公益宠物寄养配餐后端

纯 Python 标准库 + SQLite 的 HTTP 后端。中心配餐室（central kitchen）与两家家庭照护站
（care stations）作为**三个彼此独立的进程**运行，各自使用独立的 SQLite 文件，通过 HTTP
交换文件式数据。

系统只接收兽医/照护者给定的数值（每日营养范围、过敏禁用清单、食材营养向量），
**不做医疗判断，也不给出医疗建议**。它只回答“在给定数值下，哪些整数份组合可以排、
哪些排不开、为什么排不开”。

## 快速开始

```bash
# 中心配餐室
python3 -m petmeal central --db data/central.db --port 8700 \
        --token change-me                  # X-Central-Token 鉴权（可选）

# 两家独立的家庭照护站（各自进程、各自数据库）
python3 -m petmeal station --db data/home_a.db --station-id home_a --port 8701 \
        --token station-secret             # X-Station-Id / X-Station-Token
python3 -m petmeal station --db data/home_b.db --station-id home_b --port 8702 \
        --token station-secret

# 独立进程端到端演示（自动拉起以上三个进程并演练全部场景）
python3 demo.py

# 测试（标准库 unittest，无需安装任何依赖）
python3 -m unittest tests.test_petmeal -v
```

要求：Python 3.10+（开发环境为 3.11）。无第三方依赖。

## 设计要点

### 1. 按“日”精确排餐，再切成整数份餐包

中心按**一整天**的整数份分配求解：枚举每个批次的整数份数，使当日四类营养
（kcal / protein / fat / calcium）与总份数都落在兽医登记范围内。因为同一天各餐共用
同一批库存，日级可行解可以无损地切分到各餐，每餐至少 1 份。因此该搜索对它回答的问题
（“是否存在日级整数份可行解”）是**精确**的。

- 枚举采用 DFS + 后缀上界剪枝；一旦找到可行解即停止，**不会**在找到可行解后仍声称
  “排不开”。
- 完整枚举证明不可行时，输出结构化**不可排约束**：`no_eligible_batch`、
  `portion_range_unreachable`、`nutrient_range_unreachable`（含每种营养素可达区间），
  或 `joint_constraints_unreachable`。
- 搜索有节点预算；若预算耗尽仍未找到解，标记 `search_budget_exhausted` 与
  `search_truncated`，明确说明**“不可行未获证明”**，绝不伪装成约束证明。

### 2. 批次、营养向量与库存

- 每个食材批次有 `available_portions`（可用份数）与四维营养向量。
- 发餐包时**原子地扣减**批次库存；扣减后库存即“尚未发出的份数”，不另设预约账本，
  因此不存在账本与库存对不上的情况。
- 已发出的包绝不回收再用：撤销（revoke）只对**尚未发出**的包退库；
  已派送（dispatched / in-transit）的包即使撤销也**不**退库，因为库存已经离开配餐室。
- 同一宠物同一天不得重复发餐（第二次建单会被拒绝，避免双份供应）。

### 3. 供应目录、别名与追溯缺口

- 别名（`alias_term → substance_name`）只来自独立供应目录的观测（JSON 或 CSV 导入）；
  系统**不根据商品名推断成分**。
- 目录以**不可变版本**冻结（`cv_000001`…），每个餐包记录其被排时所依据的版本并内嵌
  “安全快照”。纠正只新增版本，不重写历史版本。
- **追溯缺口（trace gap）**：某标签存在无法追溯的成分时，相关批次不得用于有相关禁忌
  的宠物。策略 `strict`（默认）：任何有登记过敏的宠物都不能用带缺口的批次；
  `related`：仅当缺口可能与登记过敏相关时才拦截。完全未知的商品名在任何策略下都拦截。
- 别名一致性：同一别名映射到不同物质时，导入会被拒绝并列出冲突词条。

### 4. 交班：已喂 / 未喂（未知）

- 餐位以 `(station, day, meal, pet_id)` 为键：同一照护站常有多只宠物共用早/晚餐名，
  宠物也是餐位身份的一部分，因此不同宠物的同名单不会被“已喂”覆盖成“未知”。
- 餐位状态只有三种终态：`fed`（已喂，含部分喂食）、`refused`（已拒食，记为已知零）、
  `unknown`（无记录）。
- **未知绝不当零**：只要没有喂食记录，该餐就按**完整计划值**计入当日“已承诺”营养；
  这在中心补排与站点离线账本中使用同一规则。
- 站点交班接口逐餐区分 `fed` / `unknown`，并给出未知餐的“按完整计划值承诺”说明。
- 中心接收站点交班时，`unknown` 不会覆盖已存在的 fed/refused 记录；矛盾上报会被拒绝。

### 5. 离线补记、部分喂食与幂等重传

- 站点可完全断网：导入中心导出的交换文件（含每个餐包的排餐时安全快照），本地记录喂食。
- **部分喂食按实绩**：吃了一半的餐包只把一半营养计入当日上界账本（`local_precheck`），
  不是全份，也不是零。
- **同一顿重传保持原记录**：`event_key` 幂等。同一个 key 再次提交一律返回原始记录
  （即使报文内容不同，也会返回原记录并标记 `payload_mismatch`）；同一个餐位用**新 key**
  想改写结果会被 409 拒绝。中心侧同样以原始记录为准。
- 站点出站队列区分 `pending` / `synced` / `rejected`；被中心拒绝（冲突/校验失败）的记录
  不再盲目重试，而是保留给人工核对。

### 6. 离线补排请求，而不是站点自己发替代包

站点不释放餐包，也绝不从已发出的包“再排”。离线 `POST /api/v1/plan` 只给出：
已知实绩、按完整计划值承诺的未知餐、剩余上限（headroom），以及是否可以向中心请求补排。
当未知餐占用后连最小一份都放不下时，站点**拒绝**请求替代包，并输出
`unknown_meal_excludes_replacement`；若已知+未知已超出上限，则输出 `daily_max_exceeded`。

### 7. 目录更新：定位受影响配餐，并区分三种处置

目录更新把某标签识别为含禁用成分后，`POST /api/v1/impacts` 按**新版本**重放所有餐包的
安全快照与食品名解析，定位受影响餐包并分三桶：

| 桶 | 含义 | 显示与处置 |
| --- | --- | --- |
| `fed` | 已喂 / 已拒食 | 显示**原实绩**（`display: recorded_actual`），状态 `historical_record_only`，不重写历史 |
| `in_transit` | 已派送未确认 | `held_withhold` 拦截，禁止再按 fed 记录（需 `force` + 备注） |
| `unissued` | 尚未发出 | `reschedule_required`，显式撤销（退库）后才可重新排程 |

处置通过 `POST /api/v1/impacts/{run_id}/apply` **显式提交**，系统不做静默替换：
`hold`（拦截在途）、`revoke`（撤销未发）、`reoffer`（基于“已承诺值”找安全替代包，
永远不会把未知餐当零、也不会突破当日上限）。已喂餐包不允许被 hold/revoke/reoffer。

### 8. 可追溯

`GET /api/v1/traceability?label_id=…`（或 `alias` / `batch_id`）给出：该标签在所有目录
版本中的条目、使用过它的餐包（含其被排时的目录版本、状态、撤销原因、替代关系）以及
每个餐包上的已知喂食记录。旧目录与已知喂食均可追溯，不因纠正而改写。

## HTTP 接口摘要

统一：`Content-Type: application/json`；错误为
`{"error", "message", "details"}`，状态码 400/404/409/422/500。`GET /healthz` 免鉴权。
中心写请求带 `X-Central-Token`；站点请求带 `X-Station-Id`（必须与本进程一致）与
`X-Station-Token`。

### 中心配餐室

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/v1/info` | 概览、当前目录版本、派送高水位 |
| GET/POST | `/api/v1/stations` | 照护站 |
| PATCH | `/api/v1/stations/{id}` | 设置 online/offline/unknown |
| GET | `/api/v1/stations/{id}/interchange` | 导出离线交换文件（含安全快照） |
| GET/POST | `/api/v1/pets` | 宠物 |
| GET/PATCH | `/api/v1/pets/{id}` | 宠物详情/更新 |
| PUT | `/api/v1/pets/{id}/allergens` | 登记过敏禁用清单 |
| PUT | `/api/v1/pets/{id}/requirement` | 登记兽医每日范围（含份数、餐数） |
| GET/POST | `/api/v1/batches` | 食材批次（份数 + 营养向量） |
| GET | `/api/v1/catalog` | 当前目录版本 |
| GET | `/api/v1/catalog/labels` | 标签列表（含缺口原因） |
| GET | `/api/v1/catalog/labels/{id}` | 标签观测与当前版本映射 |
| POST | `/api/v1/catalog/labels/{id}/gap` | 设置/清除追溯缺口（冻结为新版本） |
| POST/GET | `/api/v1/catalog/imports` | 导入供应目录观测（JSON / CSV / CSV base64） |
| POST | `/api/v1/catalog/imports/publish` | 定稿为不可变版本 |
| POST | `/api/v1/catalog/withdraw` | 撤销某别名 |
| GET/POST | `/api/v1/catalog/versions` | 列出/冻结版本 |
| GET | `/api/v1/catalog/versions/{id}` | 某版本内容 |
| POST | `/api/v1/menus/preview` | 预览当日排餐（含不可排约束） |
| POST | `/api/v1/menus` | 建立排餐版本（可 `auto_release`） |
| GET | `/api/v1/menus`、`/menus/{id}` | 排餐版本、条目、约束、餐包 |
| POST | `/api/v1/menus/{id}/release` | 释放（扣库存、冻结安全快照，幂等） |
| GET | `/api/v1/packages`、`/packages/{id}` | 餐包（支持过滤；含快照与喂食记录） |
| POST | `/api/v1/packages/{id}/replacement-preview` | 补排预览（未知按满额承诺） |
| POST/GET | `/api/v1/dispatches` | 派送（幂等）；派送事件含高水位 |
| POST | `/api/v1/feed-events` | 记录喂食（幂等、部分喂食按实绩） |
| GET | `/api/v1/stations/{id}/handover` | 中心视角交班（已喂/未知） |
| POST | `/api/v1/stations/{id}/report` | 接收站点交班与离线记录 |
| POST | `/api/v1/exchanges` | 接收站点交换文件（幂等） |
| POST | `/api/v1/impacts` | 目录纠正影响分析（三桶） |
| GET | `/api/v1/impacts`、`/impacts/{id}` | 影响运行与动作 |
| POST | `/api/v1/impacts/{id}/apply` | 显式应用 hold/revoke/reoffer |
| GET | `/api/v1/traceability` | 标签/批次追溯 |

### 家庭照护站

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/v1/info` | 站点状态、队列、离线版本 |
| POST | `/api/v1/interchange/import` | 导入中心交换文件（校验 digest） |
| GET | `/api/v1/packages`、`/packages/{id}` | 本站餐包与餐位状态 |
| POST | `/api/v1/packages/{id}/deliver` | 实体签收（在途→已送达） |
| GET | `/api/v1/meals` | 本地喂食记录 |
| POST | `/api/v1/feedings`（或 `/feedings/{day}/{meal}`） | 记录喂食（幂等、部分实绩） |
| GET | `/api/v1/handover` | 交班：fed / refused / unknown |
| GET | `/api/v1/pets`、`/pets/{id}/ledger` | 当日账本（实绩 + 未知满额承诺 + 余量） |
| POST | `/api/v1/plan` | 离线补排评估/请求（不自行发餐包） |
| POST | `/api/v1/precheck` | 基于快照的离线过敏预检 |
| GET | `/api/v1/outbox` | 出站队列与拒绝原因 |
| POST | `/api/v1/sync` | 幂等推送喂食与交班到中心 |

## 数据模型（SQLite）

三套彼此独立的数据库：中心（`CENTRAL_SCHEMA`）与站点（`STATION_SCHEMA`）。
均显式开启 `PRAGMA foreign_keys=ON`，写操作使用 `BEGIN IMMEDIATE` 事务。

中心主要表：`station`、`pet`、`substance`、`pet_allergen`、`feeding_requirement`、
`ingredient_batch`、`product_label`、`catalog_observation`、`catalog_version`、
`catalog_version_entry`、`catalog_version_gap`、`supply_gap`、`menu_version`、
`menu_version_item`、`menu_constraint`、`package`、`package_consumption`、
`feed_event`、`station_meal_observation`、`dispatch_event`、`exchange`、
`catalog_import`、`release_receipt`、`impact_run`、`impact_item`、`impact_action`。

站点主要表：`local_pet`、`local_allergen`、`local_requirement`、`local_package`、
`local_package_batch`、`local_package_allergen`、`local_meal`、`local_outbox`、
`local_precheck`、`local_alert`、`local_exchange`。

站点不读写中心的数据库文件；两边唯一的耦合是 HTTP 交换的 JSON 文件与其 digest。

## 演示场景（`demo.py`）

`demo.py` 依次拉起中心 + `home_a` + `home_b` 三个 OS 进程，并逐步打印 API 交换：

0. 三个独立进程/数据库就绪
1. 建立两家照护站；导入供应目录别名，定稿为不可变版本 `cv_000001`
2. 建立带营养向量和库存的批次；给 DuckCan 设追溯缺口（冻结为新版本）；登记宠物、
   过敏清单、兽医每日范围
3. 日级预览：过敏批次与缺口批次被排除；生成 4 份日计划并释放、派送（库存原子扣减）
4. `home_a` 离线：导入交换文件、签收；整份喂食 + 同 key 重传保持原记录 + 新 key 被拒；
   2026-12-01 晚餐部分喂食按实绩；当日账本显示未知餐按满额承诺；离线补排请求（或拒绝）
5. 交班区分 fed/unknown；出站队列为零重号重传、幂等推送中心；中心得到已知/未知计数
6. 目录纠正：SalmonCan 被识别为含 `beef`（共享包装线），冻结 `cv_000003`；
   影响分析给出 fed=原实绩、in_transit=拦截、unissued=重排；补排预览仍把未知餐按满额
7. 显式应用：撤销未发餐包并退库；拦截在途餐包（并验证不能再记为 fed）；重新排程并扣库存
8. 追溯：标签跨各版本、旧餐包使用的旧目录版本、已知喂食记录全部可追溯

每次运行可用 `--workdir` 指定数据库目录；演示为确定性、可重复执行。

## 测试

`python3 -m unittest tests.test_petmeal -v` 覆盖：整数份/日范围/剪枝与不可行证明与预算
截断、别名边界匹配、缺口策略、目录版本不可变与冲突拒绝、计划排除过敏与缺口、
不可排约束、释放扣库存与防重复发餐、部分喂食实绩、未知餐补排不得越上限、
站点导入/离线账本/交班、交接矛盾防护、幂等重传、目录纠正三桶与显式处置、
撤销退库规则、HTTP 鉴权/错误码。共 41 项。
