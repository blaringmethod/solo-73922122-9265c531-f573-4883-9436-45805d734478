# 交付报告：装箱核对 API（按交付单号 + 箱号）

日期：2026-12-02　分支：main（工作区改动，未提交）

## 1. 需求与实现对照

| 需求（原话要点） | 实现 | 验证 |
| --- | --- | --- |
| 按交付单号和箱号提交本箱实扫的盖号、器身号 | `PUT/POST /packing/deliveries/{delivery_no}/boxes/{box_no}/scan`，体 `{lids, bodies}`；另有 `POST /packing/scan` 单端点别名（单号/箱号在体） | pytest + 实跑 demo |
| 只收交付清单上的件号 | 登记交付单时以 `pairs[{lid_id,body_id}]` 建立清单与原配件关系；扫描时逐项校验，含清单外编号整份 422 `unknown_items`（`unknown_lids/unknown_bodies`），且**写库前拒绝**，不覆盖旧记录 | `test_scan_unknown_items_rejected_atomically_and_old_record_kept` + curl 实测 |
| 重扫替换敞口箱的整份记录 | 每次接受的扫描写入新版本行并 `version+1`，当前记录只取该箱最新版本；响应含 `version/previous_version/replaced`；已封箱重扫 409 `box_sealed` | `test_rescan_replaces_whole_open_box_record_and_bumps_version`、demo 场景纠正段 |
| 同箱同件只计一次 | 提交列表 strip+去重（保序），响应 `scan.duplicate_entries_ignored` 报告忽略条数 | `test_same_item_in_one_box_counts_once` |
| 敞口箱之间的撞号照实登记 | 敞口箱互扫同件允许；`GET .../boxes/{box}` 的 `check.duplicated_items` 与 `GET .../collisions` 如实列出全部出现箱及状态/版本 | `test_cross_open_box_collision_registered_and_listed`、demo 场景二 |
| 查箱返回扫描版本，指出缺什么件、在哪些别箱扫到 | `GET .../boxes/{box}` 返回顶层 `version`；`check.missing_partners[].missing_item` + `partner_scanned_in_boxes[{box_no,status,version}]`（未扫到则空数组、`partner_scanned_anywhere=false`） | `test_box_check_reports_missing_partner_and_other_box_location` |
| 列出本箱哪些件在别箱重复 | `check.duplicated_items[].item/boxes/other_boxes` | 同上 + 场景二输出 |
| 封箱带上核对过的本箱版本；版本对得上才入账 | `POST .../seal` 体 `{version}` 必填；与 `boxes.version` 不符 → 409 `version_mismatch`（给 `expected_version` 和最新箱报告）；缺字段 → 422 | `test_seal_requires_matching_version`、demo 陈旧版本断言 |
| 箱里至少有一套 | 空箱/无完整原配套 → 原因码 `box_empty` / `no_complete_set`，`sealable=false` | `test_empty_box_cannot_seal` |
| 件件都和原配件同箱 | 以清单声明的原配对判定：每个已扫件的 partner 必须同在本箱，否则逐条 `partner_separated`（含缺件位置） | 分箱错扫两箱封箱失败测试 |
| 在别箱没有扫描记录 | 每件在当前各箱版本中的位置全量比对，存在别箱记录即逐条 `cross_box_duplicate` | 别箱重扫封箱失败测试 |
| 失败指出原因并保留各箱记录 | 封箱失败 422 `seal_rejected`，`detail.reasons` 为全部原因（稳定 code+中文 message+结构化 details），`detail.box` 为当前报告；事务内只读判定、无 UPDATE；失败后 GET/列表确认记录与版本不变 | `test_split_box_mis_scan_seal_fails_and_records_preserved` |
| 封好的箱可查实装清单 | `GET .../packing-list` 返回封箱版本快照 `{lids,bodies,pairs,kit_count,sealed_at,version}`；GET 箱响应也含 `packing_list` | `test_correct_packing_seals_and_sealed_box_protections` |
| 拒绝重扫已封的箱 | 409 `box_sealed`（带 sealed_version） | 同上 + demo |
| 拒绝往别箱录入已封件 | 扫描提交前查 `status='sealed'` 当前版本行，命中 → 409 `item_sealed_in_other_box`，列出件号与 `sealed_box_no`；整份提交拒收、旧记录不变 | 同上（盖、器身各验一次）+ demo |
| Docker Compose 启动，从 /docs 演示 | 新增 `Dockerfile`、`docker-compose.yml`、`requirements.txt`、`.dockerignore`；根 `/` 307 → `/docs`；OpenAPI 含 11 个 `/packing` 路径与中文分组/说明 | `/docs` HTTP 200、`/openapi.json` 路由核对（本沙箱无 docker，未实际构建，见第 4 节） |

额外衔接：`POST /packing/deliveries/from-platform/{delivery_id}` 可把既有配套流程
（`/batches` → 试合上报 → `claim` 交付）产出的平台交付单及其盖身配对直接导入为
装箱清单；同一 SQLite 文件、同一套依赖。完整链路有集成测试覆盖。

## 2. 改动/新增文件

新增：

- `app/packing.py` — 装箱领域模型与 `PackingStore`：建单/清单校验、版本化扫描、
  跨箱位置索引、核对报告、封箱判定、封箱快照、全部错误码（`PackingError`）。
- `app/packing_api.py` — `/packing` APIRouter、Pydantic 模型、错误→HTTP 映射、
  资源路由与 `/packing/scan`、`/packing/seal` 别名。
- `tests/test_packing.py` — 21 个端到端测试（FastAPI TestClient + 临时 SQLite）。
- `scripts/demo_packing.py` — 对运行中服务的 35 项断言演示脚本
  （分箱错扫 → 别箱重扫 → 纠正重扫 → 封箱 → 封箱保护）。
- `Dockerfile`、`docker-compose.yml`、`.dockerignore`、`requirements.txt`、
  `requirements-dev.txt`、`.gitignore`、`README.md`、`docs/selftest-demo.txt`
  （实测演示完整输出）、本报告。

修改：

- `app/main.py` — 生命周期中同时启动 `Store` 与 `PackingStore`（共用 `DB_PATH`
  同一库文件），`include_router(packing_router)`；标题/描述更新为两段业务；版本 1.1.0。
- `tests/test_matching.py` — 修复基线中一条**数学上不成立**的断言
  （`test_matching_uses_each_endpoint_once` 的图只有 b1、b2 两个器身，却断言
  大小为 3 的匹配；算法正确返回 2，且 60 组随机图暴力对拍全过）。补上第三条边
  `("l3","b3")` 后夹具与测试意图（三个盖各用一次、三个器身各用一次）一致。
  匹配核心 `app/matching.py`、`app/store.py` 业务逻辑未改动。

## 3. 实测结果（本环境真实执行）

环境：Python 3.11.2，venv 安装 `fastapi==0.165.0 / uvicorn==0.55.0 /
pydantic==2.14.4 / pytest==9.2.0 / httpx==0.29.0`（与 `requirements.txt` 锁定一致）。

### 3.1 自动化测试

```
$ pytest -q
85 passed, 1 warning in 2.58s
```

- `tests/test_matching.py`：64 passed（含 60 组随机图与暴力解对拍；修复后原失败用例通过）。
- `tests/test_packing.py`：21 passed，其中直接对题面两个自测场景的用例：
  - `test_split_box_mis_scan_seal_fails_and_records_preserved`（分箱错扫：
    BOX-A 只扫 L1/L2、BOX-B 只扫 B1，两箱封箱均 422 且含 `partner_separated`，
    失败后两箱仍 open v1、记录完整）；
  - `test_cross_box_rescan_blocks_seal`（别箱重扫：BOX-A 成套 L1+B1、BOX-B 扫 L1，
    封 A 返回 422 且 `cross_box_duplicate` 指明 BOX-B；封 B 同时报缺原配+撞号）；
  - 另有纠正恢复 `test_recovery_flow_fix_collision_then_seal`、
    封箱后三类拒绝、版本陈旧、原子拒收、平台交付单导入全链路等。

### 3.2 真实 HTTP 服务 + 脚本演示

以 `DB_PATH=/tmp/packing-ship/ship.db uvicorn app.main:app --port 8002`
启动**最终交付代码**（与 Docker CMD 同构；此前还在 8000/8001 端口跑过同逻辑版本），
运行 `python scripts/demo_packing.py http://127.0.0.1:8002`：

```
demo exit=0
[PASS] 计数：35
[FAIL]：0
```

完整转录（最终代码运行）见 `docs/selftest-demo.txt`
（交付单号 `PACK-DEMO-20261202210158`，6 套原配件、A~E 五箱全部封箱）。
最终服务上 `GET /docs` → 200，OpenAPI 中请求体带可直接试用的 example。关键实测片段：

- 场景一：`PUT scan BOX-A {lids:[LID-1,LID-2]}` → 200 v1，缺件报告
  `[('BODY-1', []), ('BODY-2', [])]`；`POST seal BOX-A {version:1}` → **422**，
  原因码仅 `partner_separated`；BOX-B 同样 422；失败后 GET BOX-A 仍 `open v1`。
- 场景二：BOX-C 成套（complete_sets=1）、BOX-D 重复扫 LID-3；
  GET BOX-C 的 `duplicated_items=[(LID-3, ['BOX-D'])]`；
  `GET /collisions` 登记 `LID-3 -> [BOX-C, BOX-D]`；封 C → **422**
  原因 `cross_box_duplicate`；封 D → 422 含 `partner_separated + cross_box_duplicate`。
- 纠正：A/B/D 整份重扫（版本升到 v2）替换为正确成套；
  A 带 v2、B 带 v2、C 带原 v1、D 带 v2 封箱均 200；BOX-E 两成套，
  用 version=99 封箱 → **409 version_mismatch**，用 v1 → 200。
- 保护：重扫 BOX-A → **409 box_sealed**；BOX-F 扫已封 `LID-1` →
  **409 item_sealed_in_other_box**（`sealed_box_no=BOX-A`）；扫已封 `BODY-3` →
  指向 BOX-C；`GET .../BOX-E/packing-list` → 200，`kit_count=2`；
  最终 `/collisions` 为 0，A/B/C/D/E 五箱全部 sealed。

### 3.3 curl 原始响应抽查

- `GET /docs` → 200，标题「瓷器盖身配套与装箱核对服务 - Swagger UI」；
  `GET /openapi.json` 含 11 个 `/packing` 路径；`GET /` → 307 → `/docs`。
- 新交付单 `CURL-FAIL-01`（两对）下 BOX-X 扫 `[G1,G2]` 空器身，封箱返回：

```json
{"detail":{"code":"seal_rejected","message":"封箱核对未通过：本箱盖号 G1 的原配件 器身号 S1 不在本箱（尚未在任何箱扫描）；本箱盖号 G2 的原配件 器身号 S2 不在本箱（尚未在任何箱扫描）",
 "reasons":[... 两条 partner_separated ...],
 "box":{"status":"open","version":1,"scan":{"lids":["G1","G2"],...}}}}
```

- 含清单外件的扫描 → 422 `unknown_items`，`unknown_lids=["NOPE"]`，旧版本不受影响。
- `python -m compileall app scripts` 通过；`docker-compose.yml` YAML 解析通过。

## 4. Docker Compose 状态（如实说明）

已交付可直接使用的 `Dockerfile`（`python:3.11-slim`，锁版本依赖，
`DB_PATH=/data/packing.db`，命名卷，健康检查，单 uvicorn worker）与
`docker-compose.yml`（端口 8000:8000、`packing-data` 卷、`/health` 健康检查、
`restart: unless-stopped`）。按题面要求的启动方式为：

```bash
docker compose up --build
# 然后浏览器打开 http://localhost:8000/docs
```

**本交付沙箱内没有 Docker 运行时**：无 `docker`/`docker compose` 二进制、
无 `/var/run/docker.sock`（当前自身运行在容器内但不具备容器管理能力），
沙箱还禁止向进程发信号，因此无法在本机实际 `docker compose build/up`。
替代验证：用与镜像相同的 Python 3.11 和 `requirements.txt` 锁定版本，
以 uvicorn 实跑最终代码并完成上述全部 HTTP/测试验证；Compose YAML 已做语法校验。
Docker 构建本身未执行是本次唯一未能在环境内闭环的步骤。

## 5. 未完成项 / 已知限制

1. **未在真实 Docker Compose 中构建运行**（环境缺 Docker）；文件按标准写法提供，
   需在有 Docker 的环境执行一次 `docker compose up --build` 做最终确认。
2. 未加鉴权/多用户与操作审计人字段（题面未要求；接口面向内网仓管演示）。
3. 交付单/箱号为业务字符串主键，未提供删除/归档接口；演示脚本用时间戳单号避免重复。
4. 跨交付单的同号件不做联动（件号按交付单作用域管理，符合“按交付单装箱”的语义）。
5. 基线仓库自带的 `tests/test_matching.py` 有一条错误断言，已最小修正并在本报告说明；
   未改动配套工作流业务代码。
6. 后台本地 uvicorn 演示进程（127.0.0.1:8000/8001/8002）受沙箱信号限制未能由我停止，
   仅存在于本次沙箱会话内，不影响交付文件与 Docker 部署。

## 6. 建议的 /docs 演示路径（给验收者）

1. `docker compose up --build`，打开 http://localhost:8000/docs；
2. 分组「装箱核对 packing」→ `POST /packing/deliveries` 登记 3~6 对清单；
3. `PUT .../boxes/BOX-A/scan` 只扫盖、`PUT .../boxes/BOX-B/scan` 只扫原配身；
4. `GET .../boxes/BOX-A` 看 `missing_partners` 的别箱位置；
5. `POST .../BOX-A/seal` `{"version":1}` 看 422 全部原因、记录仍在；
6. 再用 `BOX-C/BOX-D` 制造同件两箱，看 `duplicated_items`/`/collisions` 与封箱拦截；
7. 整份重扫纠正 → 用查箱返回的最新 `version` 封箱 → `GET .../packing-list`；
8. 尝试重扫已封箱、往新箱扫已封件，观察 409 拒绝；
9. 或直接 `python scripts/demo_packing.py` 一键复现 35 项断言。
