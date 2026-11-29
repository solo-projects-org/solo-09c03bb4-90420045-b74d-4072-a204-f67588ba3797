# 模式降水供数服务

把**每月固定 30 天**的模式降水，转成**按公历读取的整数毫米日量**，供下游模型取用。

- 提交：分批上送「模式日号 + 非负整数毫米雨量」，SQLite 按（年, 月, 修订号）存档；
- 换算：按公历日界在月内的位置对**累计雨量**做线性插值，再量化为整毫米日量；
- 查询：按日期范围取日量与所用修订，默认取各月最高的**完整修订**，缺报月份标明，
  完整旧版可凭修订号复取。

## 换算规则与精度保证

模式月 30 天，公历月 D 天（28/29/30/31）。公历第 d 个日界（d=0 为月初）在月内的
位置为 d/D，对应模式时刻 t = 30·d/D；累计雨量曲线在模式日界之间折线插值。
输出日量 = 相邻日界插值累计的**四舍五入之差**，因此：

- 任一公历日界，输出日量累计值与插值相差 **≤ 0.5 毫米**；
- **月末总量与原档严格相等**（原档总量为整数，月末舍入无误差）；
- 输出日量非负；日量只取决于该月存档，与查询范围无关——**短范围查询与同版整月
  切片一致**。

全程用 `Fraction` 精确有理数运算，无浮点误差。实现见 `app/interp.py`。

## 存档与一致性规则

- 同一（年, 月, 修订号）可**分批补齐**到 30 天，各修订相互独立；
- **同版同日异值 → 整批退回**（HTTP 409，单事务原子回滚），已存档数据照常供数；
- 同版同日同值 → 幂等接受，重复提交不产生变化；
- 一次范围查询在**单个读事务**内完成，看到的是同一已提交状态；
- 默认查询取各月**最高的完整修订**（报满 30 天）；只有未补齐修订或完全无记录的
  月份按**缺报**标明，日量输出 `null`。

## 启动

### Docker Compose（推荐）

```bash
docker compose up --build -d
curl http://127.0.0.1:8000/healthz   # {"status":"ok"}
```

SQLite 库落在命名卷 `rain-data`（容器内 `/data/rain.db`，WAL 模式）。
环境变量：`RAIN_DB_PATH`（库文件路径）、`RAIN_MAX_RANGE_DAYS`（单次查询范围上限，
默认 3662 天）。

### 本地开发

```bash
pip install -r requirements-dev.txt
RAIN_DB_PATH=./data/rain.db uvicorn app.main:app --port 8000
python -m pytest tests/ -q     # 26 个用例
```

交互式接口文档：`http://127.0.0.1:8000/docs`。

## 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/v1/months/{year}/{month}/batches` | 提交一批记录 `{revision, records:[{day, rain_mm}]}` |
| GET  | `/api/v1/daily?start&end[&revision]` | 按日期范围取日量与所用修订 |
| GET  | `/api/v1/months/{year}/{month}` | 查看该月各修订存档情况 |
| GET  | `/healthz` | 健康检查 |

`scripts/demo.sh [base_url]` 会按下面顺序完整跑一遍（可直接用于自测）。

## API 示例：补齐前后取数

**1) 第一批：2026-03 修订 1 报模式日 1–20（未补齐）**

```bash
curl -X POST http://127.0.0.1:8000/api/v1/months/2026/3/batches \
  -H 'Content-Type: application/json' \
  -d '{"revision":1,"records":[{"day":1,"rain_mm":7}, ..., {"day":20,"rain_mm":2}]}'
```
```json
{"year":2026,"month":3,"revision":1,"inserted":20,"already_present":0,
 "days_reported":20,"complete":false,"missing_days":[21,22,23,24,25,26,27,28,29,30]}
```

**2) 补齐前取数 → 缺报标明，日量为 null**

```bash
curl 'http://127.0.0.1:8000/api/v1/daily?start=2026-03-01&end=2026-03-31'
```
```json
{"days":[{"date":"2026-03-01","rain_mm":null}, "..."],
 "months":[{"year":2026,"month":3,"status":"missing","revision":null,
            "days_reported":20,"month_total_mm":null,
            "detail":"该月无完整修订（均未补齐 30 天）"}]}
```

**3) 第二批：补报模式日 21–30 → 补齐**

```json
{"inserted":10,"already_present":0,"days_reported":30,"complete":true,"missing_days":[]}
```

**4) 补齐后取数 → 用修订 1 供数，月总量等于原档（334mm）**

```json
{"days":[{"date":"2026-03-01","rain_mm":7},{"date":"2026-03-02","rain_mm":13}, "..."],
 "months":[{"year":2026,"month":3,"status":"ok","revision":1,
            "days_reported":30,"month_total_mm":334}]}
```

**5) 同版同日异值 → 409 整批退回，原供数照常**

```bash
curl -X POST http://127.0.0.1:8000/api/v1/months/2026/3/batches \
  -H 'Content-Type: application/json' \
  -d '{"revision":1,"records":[{"day":5,"rain_mm":999},{"day":12,"rain_mm":1}]}'
```
```json
HTTP 409
{"detail":{"error":"conflicting_values",
  "message":"与已存档同版同日的值不一致，整批退回，原供数照常",
  "conflicts":[{"day":5,"stored_rain_mm":12,"submitted_rain_mm":999},
               {"day":12,"stored_rain_mm":15,"submitted_rain_mm":1}]}}
```

**6) 修订 2 整月另报后，默认取数自动改用最高的完整修订**

```bash
curl 'http://127.0.0.1:8000/api/v1/daily?start=2026-03-01&end=2026-03-31'
# months[0].revision == 2
```

**7) 凭修订号复取完整旧版**

```bash
curl 'http://127.0.0.1:8000/api/v1/daily?start=2026-03-01&end=2026-03-31&revision=1'
# months[0].revision == 1，日量为旧版原档换算结果
```

**8) 短范围与整月切片一致 / 查看存档情况**

```bash
curl 'http://127.0.0.1:8000/api/v1/daily?start=2026-03-10&end=2026-03-20'
curl 'http://127.0.0.1:8000/api/v1/months/2026/3'
```

## 已验证的情形（`tests/`，26 个用例全部通过）

- 插值性质：28/29/30/31 天公历月、随机与单点暴雨型雨量下，逐日界误差 ≤0.5mm、
  月末总量等于原档、日量非负；30 天公历月输出与原档逐日相同；
- 补齐前后取数：未补齐 → 缺报 + null；补齐 → 正常供数；
- 整批退回：批内同日异值、与存档同版同日异值均 409，且批内新天也不入库（原子性），
  退回后原值幂等重报仍接受；
- 修订：默认取最高完整修订、未补齐修订不顶替完整旧版、旧版凭号复取、
  指定未补齐/不存在修订的标明；
- 范围一致性：短范围 == 整月切片，跨月范围 == 各月整月切片拼接；
- 入参校验：日号越界、负值/非整数雨量、非法修订号/月份、起止倒置、超范围上限；
- 另对运行中服务做了独立核验：2026-03 实报数据 31 个日界最大偏差 0.4194mm，
  月末总量与原档一致。

## 剩余工作

- 本环境无 Docker，`Dockerfile` / `docker-compose.yml` 未实际构建运行，建议在 CI
  构建并跑一遍 `scripts/demo.sh` 冒烟；
- 鉴权与限流未做（当前面向内网单点供数）；批量提交目前限定单批单月单修订，
  如需跨月批量可再加聚合接口；
- 高并发写仅经单实例验证（SQLite WAL + 单事务），多实例部署需评估写竞争或换库。
