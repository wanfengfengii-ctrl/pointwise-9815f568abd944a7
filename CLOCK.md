# 限拍续办

馆台和触板台沿用各自的 SQLite 库。原请求及场报格式见 README.md。续拍仍属于原场次，沿用该场的节目和板位。

## 请求字段

| 请求 | 参数与可观察结果 |
| --- | --- |
| `POST /clock` | 用 `session_id`、`extra_ticks` 和 `request_id` 申请。`extra_ticks` 是 1 至 3 的整数，从馆台当前已开的最后一拍之后起算。每个未闭场次可受理一次。 |
| `POST /clock` | 用 `authorization_id` 和新的 `request_id` 确认准备完成。成功响应提供可交触板台的授权件。 |
| `GET /clock` | 用 `session_id` 或 `authorization_id` 中的一项查当前进度。查询不改变进度。 |
| `POST /field-clock` | 传 `authorization`、`action` 和 `request_id`。`action` 可为 `install`、`open` 或 `stop`。`open` 另传 `tick` 指定下一拍，另外两项省略 `tick`。成功返回该动作的首执。 |
| `POST /clock-sync` | 传 `authorization_id`、`stop_receipt` 和 `request_id`。`stop_receipt` 是触板台停表首执的完整响应。核回成功返回 `authorization_id`、`session_id` 和实际终点 `last_tick`。 |

`/clock` 的结果含 `authorization_id`、`session_id`、授权前已开终点 `base_tick`、`limit_tick`、`phase`、`policy` 和 `authorization`。`authorization_id` 是文本。`limit_tick` 是可续开的最大拍号。`phase` 为 `preparing`、`ready`、`synced` 或 `void`，分别表示准备中、已获续拍资格、停表已核回或申请失格。`policy` 公开本馆采用的口径，`on_request` 表示受理即须等停表，`on_confirmation` 表示准备完成前可收场。`authorization` 有可交现场的件时是一个原样转交的 JSON 对象，其余情况为 `null`。按照 `on_request` 受理的申请须能在未装妥时办理零进度停表。

现场首执含 `authorization_id`、`session_id`、`action` 和 `request_id`。顺开及停表首执还含 `last_tick`。全未使用时，停表终点就是 `base_tick`。已获资格且装妥的授权才能在现场开新拍，最多开到 `limit_tick`。停表后迟到的首次安装或开拍不能恢复续开资格，先前已开拍仍可通过 `/touch` 和 `/seal` 首办及复领。现场续拍开放、收触、封拍和停表在馆台库不可读时仍可办理。

## 收场和交件

申请准备期按 `/clock` 公布的统一口径办理。收场若先成立，本场的在途申请永久失格。所选口径要求仍等停表时，或者续拍资格已成立但现场边界尚未核回时，`/close` 返回 202 和 `authorization_id`，即使资格确认曾失答。续拍待核时本场 `/tick` 也返回 202。停表核实后该场不再开放新拍，原 `/close` 返回按实际终点冻结的 `last_tick`。其他场次照常。

已签出的现场续拍交件若在核回边界前送到 `/receive`，返回 202，可重投同一正文。核回后走原实收和裁定规则。已实际开过的空拍仍须核结，未开的授权拍不进入欠件或场报。`/report` 沿用原格式，列出正式闭场范围内的结果与原出处。

新增办理成功返回 200。同场同受理台的新增成功请求以原号同参重投，返回相同首执，即使该单后来结清。成功号改参、串件、失格或开拍越序越界返回 409。未知引用返回 404，字段无效返回 400。202 响应提供 `error` 和有关的 `authorization_id`，以便按号查询或重投。原接口的请求号和原件按原约定复领。

## 现场样例

用 `examples/gallery.json` 开场，馆台先开第 1 拍并申请可续开两拍。触板台装妥后与馆台断联，仅开第 2 拍。L 在第 2 拍有一次按压，R 在该拍封空。现场在第 2 拍停表。若馆台在核回停表前收到 L 的原交件，结果应待核。复通后，补齐所需原交件，第 2 拍地图组的场报条目为 `ridge`，出处是这次 L 原按压。场报止于 2，第 3 拍没有欠件。若现场还开了第 3 拍但无人触摸，场报止于 3，第 3 拍在所需封件未到时待结，证据齐备后记静默。若装妥后未续开便停表，终点仍为 1。

## 运行

`.pointwise-runtime.json` 登记 API 模式 `start` 和 `/health` 探活。启动参数由 `POINTWISE_HOST` 和 `POINTWISE_PORT` 提供，服务只监听 `127.0.0.1`。`verify` 核对原回归与本次业务，`demo` 通过实际请求展示结果。`tests/support.py` 提供原 HTTP 客户端、丢失成功答复和同库重开工具。`clock_fixture.py` 提供临时测试库的馆台不可读夹具，直接运行时核对原回执和正式场报。
