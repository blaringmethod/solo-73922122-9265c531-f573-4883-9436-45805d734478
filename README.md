# 瓷器盖身配套 + 装箱核对服务

FastAPI + SQLite 的后端服务，包含两段衔接的业务：

1. **盖身配套**（基线能力，`app/matching.py`、`app/store.py`、`app/main.py`）：
   候选盖身对建批 → 自动开试合单 → 逐对上报实测 pass/fail → 领单后按实测最大
   匹配重新配套 → 产出平台交付单（`deliveries` / `delivered_pairs`）。
2. **装箱核对**（本次新增，`app/packing.py`、`app/packing_api.py`）：
   仓管按交付清单装箱时，盖和器身可能扫进不同箱、同一件可能被扫进两箱。
   本模块按 **交付单号 + 箱号** 接收本箱实扫的盖号/器身号，做版本化核对与封箱把关。

启动后打开 **http://localhost:8000/docs** 即可在 Swagger UI 中按分组
「装箱核对 packing」逐个接口演示；根路径 `/` 自动跳转 `/docs`，`/health` 为健康检查。

---

## 一、用 Docker Compose 启动（推荐）

```bash
# 在仓库根目录（本文件所在目录）
docker compose up --build
```

服务启动后：

- Swagger 演示：http://localhost:8000/docs
- 健康检查：http://localhost:8000/health → `{"status":"ok"}`
- 数据库文件在命名卷 `porcelain-packing-data` 内的 `/data/packing.db`
  （`DB_PATH=/data/packing.db`），容器重建后各箱记录保留。

停止：

```bash
docker compose down          # 停止并删除容器（保留数据卷）
docker compose down -v       # 同时删除数据卷，清空所有交付单/箱记录
```

> 本沙箱环境内没有 Docker 运行时（无 docker CLI / 无 /var/run/docker.sock），
> 因此镜像构建与 `docker compose up` 未在本机实际执行；应用已用同一套依赖版本
> （见 `requirements.txt`）通过 uvicorn 实跑 + 35 项脚本断言 + 85 项 pytest 验证，
> 详见 `DELIVERY_REPORT.md`。

## 二、本地直接运行（无 Docker 时）

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements-dev.txt

# 跑全部测试
pytest -q

# 启动服务（数据库路径可用 DB_PATH 指定）
DB_PATH=./data/packing.db uvicorn app.main:app --host 0.0.0.0 --port 8000
```

另开一个终端跑脚本化演示（自动覆盖分箱错扫、别箱重扫、纠正、封箱保护）：

```bash
python scripts/demo_packing.py http://127.0.0.1:8000
```

---

## 三、装箱核对 API 速览

所有接口前缀 `/packing`，请求/响应均为 JSON，字段名与基线接口风格一致
（snake_case），OpenAPI 中带中文说明。

### 1. 登记交付清单（交付单号 + 原配件对）

`POST /packing/deliveries`

```json
{
  "delivery_no": "DEL-2026-1202-01",
  "note": "12 月首批交付",
  "pairs": [
    {"lid_id": "LID-1", "body_id": "BODY-1"},
    {"lid_id": "LID-2", "body_id": "BODY-2"}
  ]
}
```

`pairs` 即交付清单上的**原配件关系**：`LID-1` 的原配器身是 `BODY-1`。
同一盖号/器身号在一张清单里只能出现一次，否则 422 `manifest_duplicate_item`；
交付单号重复返回 409 `delivery_exists`。

> 也可以把配套流程产出的平台交付单直接导入为装箱清单：
> `POST /packing/deliveries/from-platform/{delivery_id}`（请求体可省略）。
> 平台交付单 ID 来自 `POST /batches` → 试合上报 → `POST /trial-orders/{id}/claim`
> 返回的 `delivery.delivery_id`（集成测试 `test_import_platform_delivery_and_pack_it`
> 演示了完整链路）。

### 2. 提交 / 整份重扫某箱实扫记录

`PUT /packing/deliveries/{delivery_no}/boxes/{box_no}/scan`
（`POST .../scan` 同语义别名；另有单端点别名 `POST /packing/scan`，
单号/箱号放在请求体）

```json
{ "lids": ["LID-1", "LID-2"], "bodies": ["BODY-1"] }
```

规则：

- **只收交付清单上的件号**：出现清单外编号时整份请求 422 `unknown_items`
  （`unknown_lids` / `unknown_bodies`），**不会**覆盖该箱上一版记录；
- 敞口箱再次提交 = **整份替换**，`version` 加 1，旧版本行保留为审计快照；
- 同箱同件重复提交只计一次（响应 `scan.duplicate_entries_ignored` 给出忽略条数）；
- 敞口箱之间扫到同一件**允许并照实登记**（撞号）；
- 提交件若已封入别的箱 → 409 `item_sealed_in_other_box`，指明 `sealed_box_no`；
- 对已封箱重扫 → 409 `box_sealed`。

响应体就是该箱的完整核对报告（结构见下）。

### 3. 查箱：扫描版本 + 缺件位置 + 别箱重复

`GET /packing/deliveries/{delivery_no}/boxes/{box_no}`

关键字段：

```json
{
  "delivery_no": "DEL-2026-1202-01",
  "box_no": "BOX-A",
  "status": "open",
  "version": 1,
  "scan": { "lids": ["LID-1", "LID-2"], "bodies": [], "lid_count": 2, "body_count": 0 },
  "check": {
    "complete_sets": 0,
    "complete_pairs": [],
    "missing_partners": [
      {
        "owner": {"item_type": "lid", "item_id": "LID-1"},
        "missing_item": {"item_type": "body", "item_id": "BODY-1"},
        "partner_scanned_anywhere": true,
        "partner_scanned_in_boxes": [
          {"box_no": "BOX-B", "status": "open", "version": 1}
        ]
      }
    ],
    "duplicated_items": [
      {
        "item": {"item_type": "lid", "item_id": "LID-1"},
        "boxes": [ {"box_no": "BOX-A", "...": "..."}, {"box_no": "BOX-B", "...": "..."} ],
        "other_boxes": ["BOX-B"]
      }
    ],
    "blocking_reasons": [ {"code": "partner_separated", "message": "...", "details": {}} ],
    "sealable": false
  },
  "packing_list": null
}
```

- `version` 是本箱当前扫描版本，**封箱时必须原样带回**；
- `missing_partners`：本箱已扫件的原配件不在本箱时，列出缺的是什么件、
  它在哪些别箱扫到（或“尚未在任何箱扫描”）；
- `duplicated_items`：本箱哪些件同时在别箱有当前扫描记录；
- 另有 `GET .../collisions` 返回整单全部跨箱撞号登记，
  `GET .../boxes` 返回各箱概况，`GET /packing/deliveries` 返回交付单列表。

### 4. 带版本封箱（入账）

`POST /packing/deliveries/{delivery_no}/boxes/{box_no}/seal`

```json
{ "version": 1 }
```

放行条件（全部满足）：

1. `version` 与服务端当前版本一致，否则 409 `version_mismatch`
   （响应给 `expected_version` 和最新箱报告，需重新查箱）；
2. 箱内至少有一套完整原配件（`complete_sets ≥ 1`），空箱 → `box_empty`；
3. 件件都和**原配件**同箱：每个已扫盖的原配器身也在本箱、反之亦然，
   否则原因码 `partner_separated`；
4. 本箱每件在别箱都没有当前扫描记录，否则原因码 `cross_box_duplicate`。

核对失败返回 **422 `seal_rejected`**：`detail.reasons` 列出全部原因
（稳定 `code` + 中文 `message` + 结构化 `details`），`detail.box` 是当前箱报告；
服务端不做任何写入，**各箱记录原样保留**，可继续重扫纠正后再封。

成功返回 200，箱状态变为 `sealed`，`sealed_version`/`sealed_at` 落账，
并带回封箱快照 `packing_list`（盖号、器身号、成套配对、`kit_count`）。

### 5. 已封箱实装清单与封箱后保护

- `GET /packing/deliveries/{delivery_no}/boxes/{box_no}/packing-list`：
  已封箱的实装清单（封箱版本快照）；敞口箱查询返回 409 `box_not_sealed`。
- 重扫已封箱 → 409 `box_sealed`。
- 把已封件扫进任何别箱 → 409 `item_sealed_in_other_box`（整份提交被拒，旧记录不变）。
- 对已封箱再次封箱 → 409 `box_already_sealed`。

### 错误码一览（`detail.code`）

| HTTP | code | 含义 |
| --- | --- | --- |
| 404 | `delivery_not_found` / `box_not_found` / `platform_delivery_not_found` | 单号/箱号/平台交付单不存在 |
| 409 | `delivery_exists` | 交付单号重复 |
| 422 | `manifest_duplicate_item` / `invalid_manifest_pair` / `empty_manifest` | 清单本身非法 |
| 422 | `unknown_items` | 扫描含清单外件号（整份拒收） |
| 409 | `box_sealed` / `box_already_sealed` / `box_not_sealed` | 封箱状态相关 |
| 409 | `item_sealed_in_other_box` | 已封件被录入别箱 |
| 409 | `version_mismatch` | 封箱版本不是当前版本 |
| 422 | `seal_rejected` | 核对未通过，`reasons` 给出全部原因 |

---

## 四、数据与并发

- 所有表在同一个 SQLite 文件中（`packing_*` 与基线 `batches/deliveries/...` 共存），
  见 `app/packing.py` 的 `SCHEMA`。
- 每次被接受的扫描版本都写入 `packing_scan_items(..., version, ...)`；
  `packing_boxes.version` 指向当前版本。查箱/撞号只 JOIN 当前版本行，
  旧版本与封箱快照天然可审计、可复原。
- 每个 Store 进程内一把 `RLock` + `BEGIN IMMEDIATE`，SQLite `busy_timeout=30s`；
  Dockerfile 以单 uvicorn worker 运行，写操作不会交错。

## 五、测试

```bash
pip install -r requirements-dev.txt
pytest -q
```

- `tests/test_matching.py`：配套最大匹配核心（含 60 组随机图对拍暴力解）；
  其中 `test_matching_uses_each_endpoint_once` 原基线断言在只有 2 个器身的图上
  要求 3 匹配，数学上不可能（算法正确返回 2），已补上第三条边 `("l3","b3")`
  使夹具与测试意图一致。
- `tests/test_packing.py`：21 个端到端用例，覆盖清单登记/校验、原子拒收、
  去重、整份替换与版本递增、缺件定位、跨箱撞号、两类指定封箱失败场景、
  失败后记录保留、版本不一致、成功封箱、实装清单、三类封箱后拒绝、
  纠正恢复，以及从配套流程平台交付单导入清单的完整链路。

## 六、目录

```
app/
  main.py          FastAPI 应用、生命周期、基线配套路由
  matching.py      盖身二分图最大匹配（Kuhn/BFS 增广）
  store.py         基线 SQLite 持久化与配套工作流
  packing.py       装箱核对领域逻辑 + PackingStore（版本/核对/封箱规则）
  packing_api.py   /packing 路由与请求模型
tests/
  test_matching.py 匹配核心测试
  test_packing.py  装箱核对端到端测试（21 例）
scripts/
  demo_packing.py   against a running server 的 35 项断言演示
Dockerfile  docker-compose.yml  requirements.txt / requirements-dev.txt
```
