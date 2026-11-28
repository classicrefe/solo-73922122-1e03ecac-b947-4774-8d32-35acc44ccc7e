# 展馆自助办事文案 API

馆员维护一套多语种办事流程文案，自助机按「机型 + 目标语种」取整套文案。
新旧机型能给终端填的参数不同，因此**是否可服务要按机型、按页、按占位符判定**，
而不是看某个语种有没有文案。

## 规则

- **一套文案（release）** 包含：有序页面 `pages`、目标语种 → 候补语种顺序
  `fallback_order`、页面 → 语种 → 文案 `copy`，以及备注 `note`。
- **机型申报（model）** 包含：`required_languages`（须支持的语种）和
  `page_params`（每页保证能提供的命名参数）。页面未列出即表示该页不提供参数。
- **选语**：对机型的目标语种，先试目标语种，再按 `fallback_order` 依次试候补。
  某个语种只有在
  1. `pages` 中**每一页**都有该语种文案，且
  2. 该语种在**该页**文案里的所有 `{占位符}` 都在机型该页的 `page_params` 中

  时才合格；采用第一个合格语种，**整套流程只用这一种语种**，不逐页混排。
  占位符只支持简单命名参数 `{name}`；`{0}`、`{a.b}`、`{x:>10}`、`{x!r}` 会被拒绝。
- **启用机型**：用当前生效版校验全部 `required_languages`。有不合格语种则
  返回 409 并列出机型与不能服务的语种（含每个候补的失败原因），**不启用**。
- **发布新文案**：用新文案校验**所有已启用机型**的全部语种。任一机型某语种
  无法服务则 409，指出机型与语种，**旧版继续生效**。
- **退回**：可把任一历史已发布版本重新设为生效版，同样对当前已启用机型做整批
  校验，避免退回把机型弄成无文案可用。
- **固定页链接**：馆员把办事页链接印成二维码，换版后继续用这批牌子。链接在
  领取时记住**当时的生效版与页名**；扫码时终端带机型与目标语种，沿用整套文案
  的选语规则，返回**当前生效版**上的对应页、页序、文案与实际语种——页的去向
  和文案始终取自同一个生效版。
- **发布链与页去向**：每次发布把新版接在当时生效版之后（`parent_id`），并记录
  旧页 → 新页的去向 `page_map`。馆员可随发布提交旧页去向（指定新页或停用）并
  附**所据版号**：所据版号与生效版不符、或填了不存在的页，就拒绝发布，草稿与
  生效版照留。未指定去向的旧页有同名页就沿用，找不到就停用。
- **停用粘性**：沿同一发布链被停用的链接，即使后来出现同名页也保持停用。
- **退回与另发新版**：退回不改发布链；退回后按目标版自己的发布链找页，再发新版
  就从该版接续。链接的起始版本若不在当前生效版的发布链上，扫码提示无对应页。
  旧库中没有发布链记录的版本各作独立起点（自动迁移，`parent_id` 为空）。
- **并发**：启用与发布都在一个 SQLite `BEGIN IMMEDIATE` 事务内完成
  「读取现役机型 → 校验 → 写入」，并有进程内锁；因此不会出现“校验时没冲突、
  提交后冲突”的窗口。数据库中的部分唯一索引保证最多一个 `active` 发布版。

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| PUT | `/api/models/{key}` | 申报/修改机型；修改已启用机型会按现役版重校验 |
| GET | `/api/models`、`/api/models/{key}` | 查看机型 |
| POST | `/api/models/{key}/enable` | 启用（失败返回 409 与语种明细） |
| POST | `/api/models/{key}/disable` | 停用 |
| DELETE | `/api/models/{key}` | 删除未启用机型 |
| POST | `/api/releases` | 提交草稿，响应附带能力预览 |
| PUT | `/api/releases/{id}` | 修改草稿（已发布版本不可改） |
| POST | `/api/releases/preview` | 不落库试算一套文案能服务哪些机型/语种 |
| POST | `/api/releases/{id}/publish` | 发布；body 可选，附所据版号与旧页去向 |
| POST | `/api/releases/{id}/rollback` | 退回到某个已发布版本 |
| GET | `/api/releases`、`/active`、`/{id}` | 查看发布版（含 `parent_id`、`page_map`） |
| GET | `/api/kiosk/{key}/copy?language=fr` | 终端取整套文案与实际语种 |
| POST | `/api/links` | 给生效版的某页领取固定链接（返回扫码路径） |
| GET | `/api/links`、`/api/links/{id}` | 查看链接及其当前链上状态 |
| GET | `/api/links/{id}/resolve?model=&language=` | 扫码解析：返回对应页与实际语种 |

发布时的可选 body：

```json
{
  "base_release_id": 2,
  "page_destinations": {
    "visit": {"destination": "exhibit"},
    "tickets": {"destination": null}
  }
}
```

`destination` 为新发布版中的页 key；`null` 表示停用该旧页。未列出的旧页按
「同名沿用、找不到停用」自动处理。仅当提交 `page_destinations` 时才要求
`base_release_id`，且它必须等于当前生效版。

扫码响应示例：

```json
{
  "link_id": 1,
  "model": "kiosk-2024",
  "release": 3,
  "origin_release_id": 2,
  "origin_page": "visit",
  "page": "exhibit",
  "page_index": 3,
  "text": "今日展览，请按现场指引前往。",
  "requested_language": "fr",
  "language": "en",
  "fallback_used": true
}
```

链接停用（`retired`）或起始版本不在当前发布链上（`not_on_chain`）时返回 409，
并在 `reason` 字段给出原因。

终端整套文案响应示例：

```json
{
  "model": "kiosk-2024",
  "release": 1,
  "requested_language": "fr",
  "language": "en",
  "fallback_used": true,
  "pages": [
    {"page": "welcome", "index": 1, "text": "Welcome, {visitor_name}! ..."}
  ]
}
```

文案中的 `{...}` 原样返回；取值参数由终端按机型能力填入。

## 启动

```bash
docker compose up --build
# 打开 http://localhost:8000/docs
```

数据存于 Compose 卷 `copy-data` 的 `/data/copy.db`。本机不带 Docker 时的等价运行：

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python run.py        # COPY_DB_PATH 可覆盖数据库路径
```

## 从 `/docs` 演示

在 `/docs` 里可逐步点：

1. `PUT /api/models/kiosk-2024`、`PUT /api/models/kiosk-2019`（老机型 visit 页无 `floor`）。
2. `POST /api/releases` 提交 v1，看 `preview` 里老机型因 `{floor}` 不可服务。
3. `POST /api/releases/1/publish`，再 `POST /api/models/kiosk-2024/enable`。
4. `POST /api/models/kiosk-2019/enable` → 409，列出 `zh`、`en` 不能服务，保持停用。
5. `GET /api/kiosk/kiosk-2024/copy?language=fr` → `language: en`，整套英文。
6. 提交改稿 v2（示例里给 visit 页加 `{gallery}`）→ `publish` 返回 409，
   指出 `kiosk-2024: zh, en, fr`；`GET /api/releases/active` 仍是 v1。
7. `PUT /api/releases/2` 修好草稿（同时去掉 zh/en 的 `{floor}`）并 `publish`；
   此时 `POST /api/models/kiosk-2019/enable` 成功，老机型可服务。
8. `POST /api/releases/1/rollback` 退回到 v1 → 409，因为 v1 的 zh/en 需要
   `{floor}`，会让已启用的老机型无文案；v2 继续生效，终端仍可取文案。
   先停用老机型再退回则会成功 —— 说明退回同样受整批校验保护。

固定页链接（换版不换牌子）在 `/docs` 接着点（脚本 `demo/seed.py` 的 17–34 步）：

9. `POST /api/links` 给生效版的 `visit` 页领链接，记下 `id` 与 `url_path`
   （可直接编码成二维码）。
10. `GET /api/links/{id}/resolve?model=kiosk-2024&language=fr` → 返回 `visit` 页，
    选语规则与整套文案一致（fr 回退 en）。
11. 提交把 `visit` 改名为 `exhibit` 的草稿，发布时带
    `base_release_id` + `page_destinations: {visit: {destination: exhibit}}`；
    所据版号填错或填不存在的页都会 409，草稿与生效版照留。
12. 再扫同一链接 → 自动跳到新版 `exhibit` 页，链接本身没变。
13. 发布撤下展览页的版本（不提交去向）→ 旧链接 409 `retired`；再发布一个
    同名 `exhibit` 重现的版本，链接仍是 `retired`（停用粘性）。
14. 退回到改名前的版本，扫码按目标版自己的发布链找回原页；再发新版并从退回
    目标接续，链接跟到新页。在被退回侧支上领的链接则返回 409 `not_on_chain`。

也可以直接跑脚本（需要空库）：

```bash
python demo/seed.py http://127.0.0.1:8000
```

## 测试

```bash
pip install -r requirements-dev.txt
python -m pytest -q
```

并发用例在 `tests/test_concurrency.py`：每个线程/进程使用**独立的 Store 与
SQLite 连接**，靠 `BEGIN IMMEDIATE` 互斥（与多副本部署等价），争抢启用、
发布、退回，断言每个已启用机型的每个语种在结束时都能取到文案，且恰好一个
生效版。含多进程（`forkserver`）用例。

固定链接用例在 `tests/test_links.py`（HTTP 全链路）与 `tests/test_links_chain.py`
（发布链纯逻辑）：覆盖改名/停用/同名沿用、所据版号与页面校验拒绝、停用粘性、
多跳改名、退回后按目标版链找页、退回后另发新版接续、侧支链接 `not_on_chain`，
以及旧库无发布链记录时各版本作为独立起点的自动迁移。

## 设计取舍

- 语种使用规范化的 BCP-47 风格小写标签（`zh`、`zh-hant`、`en`），不做同义词合并；
  需要繁简互通时在 `fallback_order` 里显式声明即可，行为可预测。
- 文案只存模板，占位符在取文案时原样返回，由终端填入它申报过的参数；
  服务端不编造参数值。
- 未启用的机型不能取文案；只要在 `required_languages` 里的语种才允许请求。
- 已发布版本不可改，只能新建草稿或退回，保证历史版本可追溯。
- 固定链接只存「起始版本 + 页名」，不缓存页面内容；每次扫码都从当前生效版
  取文案，因此去向与文案永远来自同一个生效版，不会出现指向旧文案的链接。
- 发布链通过 `releases.parent_id` 表达，退回不重写父指针，所以“退回后另发新版”
  自然接在退回目标之后；侧支上领取的链接在链切换后可确定性地判定为
  `not_on_chain`，而不是猜测同名页。
- 页去向在发布时一次性物化为 `page_map`，历史发布版即不可变，重放链遍历不需要
  额外的规则推断；停用以 `null` 落库，遍历时一旦命中即终止，保证停用粘性。
