# 重剪配音排轨 · FastAPI

影片重剪后，把还能用的口述影像录音按**源时刻**排回新片，最大化复用条数；
确认的搭配随镜头移动；确认项放不下时保留确认、列出冲突并暂停出单。

- 接口文档：`/docs`（Swagger，可直接试移镜头、解除冲突）
- 存储：SQLite（默认容器内 `/data/tracking.db`，compose 用命名卷持久化）
- 启动：`docker compose up --build`，打开 <http://localhost:8000/docs>

## 规则

| 规则 | 实现 |
| --- | --- |
| 录音按源时刻入镜 | 镜头 `[src_in, src_out)` 与新片 `[film_in, film_in+dur)` 一一对应；录音源区间 `[src_start, src_start+duration)` 必须**完整落在**同一素材某镜头的源区间内，落点 = `film_in + (src_start - src_in)` |
| 镜头内播完 | 源区间完整入镜即保证片中区间不越出镜头 |
| 避开台词 | 与台词区间 `[start, end)` 半开区间不重叠 |
| 避开其他录音 | 已确认 + 新排的片中区间两两不重叠 |
| 同素材多次剪入 | 一条录音的每个候选镜位只在其中一个镜头使用 |
| 每条录音至多用一次 | 决策变量 = 每条录音至多选中一个候选镜位 |
| **复用条数最多** | 精确子集 DP（Pareto 前沿 `(结束时刻, 总开始时刻)`）：最多 12 条录音 → 至多 2¹² 状态，最优且不会退化；等条数时取开始时间更早的方案 |
| 确认随镜头移动 | 确认只存“录音 → 镜头”的配对，不改存片中时刻；每次读取都按当前剪辑重算落点 |
| 确认放不下 | 计划 `status=paused`：保留全部确认（不自动撤销），`conflicts` 列出 `shot_missing / material_mismatch / out_of_shot_range / dialogue_overlap / confirmed_overlap`，`placements` 为空，不产生新排轨 |
| 镜头不叠时 | 改片中点/恢复镜头时，镜头片中区间不得与其他镜头重叠（409），否则“落在镜头内”会有歧义 |
| 录入上限 | 镜头 ≤ 24，录音 ≤ 12（超出 422） |

时间单位全部为毫秒；区间一律半开 `[start, end)`，首尾相接不算冲突。

## 接口一览

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| POST | `/tracks` | 录入镜头 / 台词 / 旧录音，返回首次排轨 |
| GET | `/tracks` · `/tracks/{id}` · `/tracks/{id}/plan` | 读取排轨、当前结果 |
| DELETE | `/tracks/{id}` | 删除排轨及确认 |
| PATCH | `/tracks/{id}/shots/{shot_id}` | **移镜头**（镜头号/素材/源入出点/片中起点） |
| DELETE | `/tracks/{id}/shots/{shot_id}` | 剪掉镜头（软删除，确认保留 → paused） |
| POST | `/tracks/{id}/shots/{shot_id}/restore` | 把剪掉的镜头放回（确认随之恢复生效） |
| POST | `/tracks/{id}/lines` · DELETE `.../lines/{line_id}` | 增删台词（**删台词解除冲突**） |
| POST | `/tracks/{id}/recordings/{rid}/confirm` | 确认录音与镜头的搭配（放不下返回 409 与原因） |
| DELETE | `/tracks/{id}/recordings/{rid}/confirmation` | 撤销确认 |

`plan` 返回：`placed_count`、`placements[]`（`film_start_ms/film_end_ms`、镜头、是否确认）、
`unplaced[]`（`reason`: `no_matching_shot` / `blocked_by_dialogue` / `blocked_by_confirmed` /
`no_free_slot`）、`conflicts[]`、`status`。

## 本地运行

```bash
python3 -m pip install -r requirements.txt
DB_PATH=data/tracking.db uvicorn app.main:app --reload
pytest -q
```

示例数据见 `examples/sample_track.json`，可直接粘进 `/docs` 的 `POST /tracks`。
