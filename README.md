# 收藏视频工具箱 · 本地收藏管理

[![smoke](https://github.com/assist1st/favtool-video-lib/actions/workflows/smoke.yml/badge.svg)](https://github.com/assist1st/favtool-video-lib/actions/workflows/smoke.yml)

![筛选界面：类目 × 月份 × 收藏顺序，卡片式列表](./docs/img/favtool-demo.png)

**把我自己 1794 条收藏、1156 个作者，做成一个能筛选、能归档、能导出的本地工具。**

起因很具体：收藏夹只进不出，越攒越吃灰。想找一条三年前存的东西，只能一直往下滑；滑到最后放弃，等于那条视频从来没存过。

---

## 做了什么

- 登录后分页抓取**本人账号**的收藏，按平台真实收藏顺序落 `fav_seq`
- 分类：技能学习 / 影视解说 / 生活消费 / 情绪共鸣 + 未分类（规则分类器，窄类优先）
- 筛选：类目 × 月份（入库 `first_seen` / 发布 `create_time` 双口径）× 正倒序，纯前端组合过滤
- 本地归档：只标本地 `archived`，不碰平台的收藏状态
- 批量导出：CSV 链接表 / Markdown 清单，两种格式，字段固定

## 架构

```
launcher.py          → 起本地服务 + 打开浏览器
app/main.py          → FastAPI 路由（items / stats / authors / export / archive）
app/db.py            → SQLite：建表、迁移、查询、分类打标
app/runner.py        → 采集编排：起浏览器、登录态检查、状态回写、存活检测
app/collector/base.py → 适配器契约（四个方法 + 七个约定属性，核心逻辑不感知平台差异）
app/classify.py      → 规则分类器
app/covers.py        → 封面按需下载与缓存
app/web/             → 前端（单页，无构建）
```

```mermaid
flowchart LR
    L["launcher.py<br/>本地服务 / 采集入口"] --> R["runner.py<br/>采集编排：登录态、状态回写"]
    R --> C["collector/base.py<br/>适配器契约（平台适配器不公开）"]
    C --> D[("SQLite<br/>db.py")]
    S["demo_seed.py<br/>40 条示例数据"] --> D
    D --> M["FastAPI<br/>main.py"]
    M --> W["app/web<br/>单页前端（无构建）"]
```

采集层提供适配器接口。当前主库、前端打开和两种链接导出仍使用抖音字段或地址，接入其他平台还需调整这些位置。

## 三个真正花时间的地方

### 一 · 增量判定

每次全扫 3 分钟不可接受。改成「已知 id 集合」对比：每批数据只要有一条不在库内就继续滚；**连续 8 批全是老条目，判定已追平，提前结束**。无变化时 24 秒收工（其中 14 秒是启动浏览器）。

代价是「消失检测」降级：完整扫到底且没撞上限时，才在状态栏提示「另有 N 条本次未出现」。

### 二 · 1794 条的渲染切分

不分页时切视图会明显卡顿。改成 **100 条/页** + 点选只切该卡样式、不重建整页 + 归档视图改为一次取 `archive=every` 后前端过滤（切换不再发请求）。

### 三 · 用归档代替取消收藏

取消收藏不可逆，一次误触就是永久丢失。改成只在本地标 `archived`，三视图（未归档 / 已归档 / 全部）随时可切，撤销零成本。

## 实测（2026-11-22，库内 1794 条）

| 指标 | 数值 |
|---|---|
| 首屏渲染 | 1.7 s |
| 切视图 | 2–8 ms |
| 点选 | 1.0 ms |
| 排序 | 6–8 ms |
| 类目筛选 | 7–8 ms |
| 月份筛选 | 6–12 ms |
| 无变化增量 | 24 s（含启动浏览器 14 s） |
| 单次完整扫描 | 约 3 分钟 / 1779 条 |
| 打包体积 | 62 MB 单文件 exe |

## 边界（重要）

- **只处理本人账号的收藏**，不碰他人数据
- **平台适配器不随本仓库分发**：`app/collector/douyin.py` 不在仓库里。原因是平台接口解析属合规灰区，且对读者没有展示价值。`collector/base.py` 保留了完整契约，自己接一个适配器即可运行
- **不含任何真实收藏数据、作者信息、账号态**：`data/` 不入库
- **不做取消收藏**：不可逆操作不在这个工具里

## 运行

**两条路径，demo 模式不需要平台适配器就能跑起来看界面。**

```bash
pip install -r requirements.txt

# 1) 只看界面 / 跑通筛选、归档、导出：demo 模式
python launcher.py --demo
# 内置 40 条虚构示例（四类目、六个月、含 3 条已归档），
# 独立数据库 data/demo.db，端口 8788，不联网、不碰任何真实收藏

# 2) 接自己的账号：需要自己实现一个适配器
python launcher.py            # 起服务
python launcher.py --collect  # 抓取本人收藏
```

`--demo` 走的还是同一套 `db` / `main` / `web`，只是换了一份示例数据与端口——所以它演示的就是真实界面，不是另做的假页面。

采集路径需要 `app/collector/douyin.py`（未分发）；只读代码、看表结构、跑分类器、跑 demo 都不需要。

## 测试

```bash
python -m unittest discover -s tests -v     # 标准库测试，当前共 96 项
```

CI（`.github/workflows/smoke.yml`）执行编译检查和 unittest 测试发现，不安装 FastAPI / Playwright——适配器不在仓库里，装全依赖既慢也没意义。

## 目录

```
launcher.py
app/                核心代码
docs/               三篇设计说明
README.md
LICENSE             代码 MIT
```

## 许可

代码采用 MIT 许可，文档采用 CC BY-NC-ND 4.0 许可。

按 [合成材料清单](examples/round3_synthetic/manifest.json) 的声明，[三篇原创合成讲稿](examples/round3_synthetic/subtitles/) 采用 CC0 1.0。该声明仅指清单列出的三份 TXT，不覆盖其他夹具、生成文章、历史快照或用户导入的材料。

---

首发于 github.com/assist1st/favtool-video-lib · 2026-11

## 单条文稿导入（本地开发版）

Python 3.11+，在项目根目录运行。前两条命令只需标准库。CSV 行号从数据行 1 开始。未提供正文会写入 missing_transcript。请确认字幕或视频与链接对应。

    python -m app.transcript --csv links.csv --row 1
    python -m app.transcript --csv links.csv --row 1 --text captions.vtt --kind auto
    python -m app.transcript --url "https://www.youtube.com/watch?v=abcdefghijk" --video clip.mp4 --model "models/small" --ffmpeg ffmpeg

支持 UTF-8 SRT、VTT、普通 TXT、[起秒-止秒] TXT。kind 取 author、auto、asr、unknown。视频路径适用于本地中文短片，需要 FFmpeg、本地模型目录及 faster-whisper 和 numpy，音频在内存中处理。可用 --prompt 指定转写提示。无自动下载、在线模型或自动摘要。实跑使用 Python 3.13、faster-whisper 1.2.1、CTranslate2 4.9.0、NumPy 2.5.5。

结果位于 data/transcripts/平台/视频ID/，保留输入链接、规范链接、原稿、类型及段落。相同输入复用记录，补稿和修改生成独立版本，旧缺稿记录保留。原始链接可能含私有参数，请勿上传。文本不做自动纠错。遇到错稿请核对来源，再生成新版本。该命令独立于主库和网页。

    python -m unittest discover -s tests


## 第 2 轮：抖音本机选行取稿与核对（本地离线）

仅抖音本机离线流程，不联网、不上传、不调用付费服务。离线转写时 `faster-whisper` 强制 `local_files_only=True`。

### 重要边界：来源匹配 ≠ 商业权限

程序把两类结论分开保存，界面并列展示：

- **来源核对（`source_verified` / `source_status`）**：只证明技术归属（CSV 链接 ID 一致、报告中按 ID 唯一匹配到 `status=200` 且 `ctype=video/mp4` 的记录且字节数相等、文件名与 ID 一致、FFmpeg 实测媒体时长与 CSV 标注时长在容差内、SHA-256 未与他条/历史登记冲突）。**首次计算的 SHA-256 只证明之后是否改变，不能证明来源或许可。** 报告中的路径头/URL 不写入产物。
- **内容使用依据（`usage_basis`）**：`own`（自有原创）/ `licensed`（已许可，需填凭证说明）/ `unverified`（默认）。`commercial_rights_verified` 恒为 `false`。未核实材料禁止进入公众演示和云处理，仅限本机个人核对；使用依据存疑时可用 `--metadata-only` 仅核对元数据。
- 手工指定 `--video` 文件名 ID 与 CSV 不一致且无清单/人工确认时，返回 `source_pending_manual`（标为**待核对**），不进已核验结果。

### 第 2 轮返修规则（文本信任、隔离与展示一致性；含二次返修边界强化）

1. **字幕归属铁律（二次返修强化：MP4 报告不证明字幕文本）**：
   - MP4 下载报告只用于媒体关联，字幕文件名（`<ID>.srt/.txt`）只用于选择候选文件。任何独立字幕文本（无论 `.srt` 还是 `.txt`、文件名是否为 `<ID>`）**只有两条核验路径**：① 可信清单 `manifest.text_sha256` 与该字幕解码后文本 SHA-256 精确一致；② 显式人工确认 `--confirm-source`（记录确认哈希与说明）。
   - 仅有正确 MP4 下载报告 + 正确 `<ID>.txt/.srt` 文件名（无清单无确认）→ **待核对**（`source_verified=false`、`status=pending_source_check`、保留文本预览 `has_text=true`，隔离写入 `store/pending/`），不覆盖 `current.json`、不进已核验合稿，且 `refresh_presentation` / `attach_note` 拒绝给旧式弱依据（仅文件名+MP4报告）历史字幕版本升级或刷成已核验。
   - 清单 `text_sha256` 不匹配：不静默降级为已核验，而是进入待核对隔离（`ok=False, source_verified=false, has_text=true`，结果 `error.code="subtitle_manifest_hash_mismatch"`，保留文本预览供人工核对）；旧缓存若仅有 `corroborated_by_filename_id_and_report_record` 等弱依据，不会被当作已核验字幕缓存沿用，也不会在后续无清单运行时被升级。
   - 显式指定的文本文件缺失、解码/格式错误、文件名数字 ID 不符仍直接报错（`subtitle_file_missing` / `subtitle_invalid` / `subtitle_id_mismatch`），绝不静默换用其他字幕；无清单且未确认时同一 ID 多份不同字幕报 `subtitle_conflict`（有 `text_sha256` 清单时能唯一匹配某份候选内容则以该份为准）。
   - **可信清单加载约定**：显式 `--manifest`（配置 `manifest_path`）优先；未指定时若 CSV 文件同目录下存在 `manifest.json` 则自动作为可信清单加载（可用配置 `auto_manifest: false` 关闭）。**信任提示**：自动加载的同目录 `manifest.json` 只有在你信任该目录内容时才可作为可信清单；哈希匹配只证明文件与该清单一致，不等于来源真实、版权归属或已获授权；处理陌生来源目录时请显式指定 `--manifest` 或关闭自动加载（`auto_manifest: false`）。清单以内容哈希绑定平台 ID，故 `examples/synthetic/manifest.json` 在自动加载下也能让真实匹配的合成字幕核验通过，而让改名错绑文本（内容哈希不符）判为待核对。显式指定的 `--manifest` 文件不存在时报 `manifest_file_missing`（`ok=False`）。
2. **手工媒体一致核验**：`--video` 手工视频与自动发现 `<ID>.mp4` 使用同一媒体核验标准（`verify_source_binding`）：字节与报告记录一致 + 文件名 ID 一致 + 时长容差内，或 `manifest` 媒体哈希精确匹配，或显式 `--confirm-source`（文件名 ID 不符时需附非空 `confirm_note`）。无报告无清单佐证的手工同名/近时长视频：`metadata_only` 返回 `ok=true, status=metadata_only, source_verified=false, media_source_verified=false`；普通入口返回待核对且**不启动 ASR**。
3. **原稿完整性统一校验与不可变展示（二次返修强化）**：
   - 每个已核验版本目录在 `transcript.json` 之外独立保存 `integrity.json`（记录 `version_id`、平台与 ID、`raw_sha256` 和分段规范化 SHA-256）。字幕版本除核对 `raw` 哈希外，还用正式解析器重新解析 `raw` 并逐段比对段号、`text`、`start`、`end`；ASR 版本核对分段重排格式文本与 `raw` 完全一致，并核对独立 `integrity.json`；同时核对 `platform`、`platform_item_id`、`version_id` 身份字段——绝不只信 `transcript.json` 内部自报的 `raw_sha256`。
   - **四个入口统一先校验再处理**：缓存复用（`run_one` 命中缓存）、`Store.attach_note` 附加摘要、`Store.refresh_presentation` / `--refresh-presentation` 刷新展示，均执行同一校验。缓存命中发现不一致时：若 `raw` 未变且仅分段被改动，从当前已核验可信输入（磁盘原字幕解析结果）原子重建干净 `transcript.json` 与 `integrity.json` 后再渲染，并在 `attempts.jsonl` 写入 `integrity_repair` 异常记录；若 `raw` 本身被改（与独立 sidecar 或当前源字幕不符）则**拒用并报 `transcript_integrity_mismatch`**（`ok=False, source_verified=false`），不渲染错误目录、不静默追加转写。`attach_note` 与 `refresh_presentation` 在写入任何文件前发现不一致直接抛出 FlowError 拒绝（不覆盖原 HTML / `current.json`），并记录 `integrity_anomaly`。
   - 正常展示切换（`usage_basis`、`usage_note`/`licensed`、`visual_dependent`、`visual_note`）仍只改 `presentation.json`、`current.json` 与 `reader.html`，不改 `transcript.json` 与 `raw_sha256`；摘要只保留同版本自己的 `note.json`。
4. **媒体指纹复核覆盖所有入口（二次返修强化）**：`run_one` 缓存命中及 `Store.refresh_presentation` / `attach_note` 挂接视频前，都会重新计算候选文件的完整 SHA-256 与字节数，必须与原稿 `provenance.media` 中已核验的媒体指纹完全一致才挂 `<video>` 播放器：
   - 覆盖来源包括显式传入路径、`presentation.json` 旧路径、原稿 `media.path` 以及 `media_dirs` 下的 `<ID>.mp4`。
   - 若**显式传入** `resolved_video_path` 但该路径指纹不匹配 → 直接移除播放器（不悄悄换成其他文件）；若未显式传参（`resolved_video_path` 参数缺省 `_UNSET`）→ 依次在旧展示路径、原稿路径和 `media_dirs` 中寻找指纹匹配的文件，匹配则挂接（支持移动后找回），全部不符或文件缺失则清除播放器、置 `resolved_video_path=None`。
   - 移除播放器时页面在「本机视频核对」上方显示红色提示框（`#mediaDetachedNotice`，说明文件缺失/被替换或指纹不符），文字原稿与摘要照常可读，`transcript.json` 不变。
5. **画面依赖与证据充分性**：`未知` **不再默认证据充分**（`evidence_sufficient_default` 仅对 `否` 返回 True）；`是`/`部分`/`未知` 均在阅读页显示含「证据不足」与 `visual_note` 的提示，返回结果与页面展示一致。
6. **模型内容哈希指纹**：`model_fingerprint` 每次实算模型目录全部文件（`model.bin` 权重、`tokenizer.json`、词表、`config.json` 等）的完整文件 SHA-256 后聚合哈希（不做 mtime 缓存备忘），同字节长度内容替换必改变指纹并使 `cache_key` 失效重转写，旧版本保留；同模型未改动时重复运行仍命中缓存 `asr_calls_this_run=0`。
7. **可信清单（`--manifest`）格式**：见 `examples/synthetic/manifest.json`。`text_sha256` 映射平台 ID → 字幕按 UTF-8 解码后原文的 SHA-256（或放 `items.<ID>.text_sha256`）；媒体哈希放 `items.<ID>.media_sha256`（兼容扁平 `<ID>` 键——**扁平键仅用于媒体，绝不作字幕文本哈希**）。清单哈希不匹配直接报错 `*_manifest_hash_mismatch`。
8. **测试与重放**：`python -m unittest discover -s tests -v` 共 **74 项**（含第 1、2 轮原有测试 + 上一轮返修 14 项 + 二次返修新增 `tests/test_round2b_fix.py` 12 项纯标准库用例；为执行「MP4报告不证明字幕归属」新规则，原 7 处误用文件名+报告作字幕正例的夹具改为显式附可信 `text_sha256` 清单，其中 1 处断言方向按新规则由通过改为拒绝，详见交付说明），CI 流程 `.github/workflows/smoke.yml` 逐字节未变。`python scripts/replay_example.py --out <目录>` 额外演示非 ID 字幕「待核对隔离 → 合成清单升级」。

### 一次配置 + 选行运行

```bash
python -m app.local_flow --init-config my-config.json
# 编辑 my-config.json：填入 media_dirs（媒体目录）、report_path（下载报告）、model_dir（本地模型目录）、
# ffmpeg（可执行文件路径，或本机装了 imageio_ffmpeg 时自动兜底）、out_dir（版本库目录）。相对路径相对配置文件所在目录解析。
python -m app.local_flow --config my-config.json --csv links.csv --row 1
# 或按 ID 选择（重排行序后仍按 ID 匹配）：
python -m app.local_flow --config my-config.json --csv links.csv --id 12345678901
```

用户只需选 CSV 和数据行（或 ID），无需手填分享链接、视频路径和输出文件名。若需接入旧 `.venv` 的 `faster_whisper`/`numpy` 依赖，可在运行前设置环境变量 `PYTHONPATH` 指向对应 `Lib/site-packages`（路径由本地环境决定，代码不写死）。

### 取稿、版本与缓存规则

- **字幕优先**：显式 `--text` 或自动查找字幕目录下 `<平台ID>.srt/.vtt/.txt`（优先顺序 SRT→VTT→TXT，但**同一 ID 多份内容不同的候选字幕直接报 `subtitle_conflict` 阻断，不再静默挑选**）。支持作者原稿 `author`、平台自动字幕 `auto`、未知 `unknown`（用 `--kind` 指定；不会凭空猜作者稿）。纯 TXT 无时间戳时段落 `start=null`，阅读页只显示「段落 N」不伪造时间点。显式坏字幕/缺文件/ID 不符直接报错且绝不回退其他字幕；自动发现的非冲突坏字幕记入 `rejected_subtitles`。`media_file_missing` 不阻断已满足文本信任的字幕出稿（不附视频播放器）；若同名视频存在但与核验记录冲突（`media_bytes_mismatch` 等），视频被隔离，绝不把错片画面配给字幕。
- **离线转写**：无可用字幕时用 FFmpeg 抽 16 kHz 单声道 PCM 再转 float32 送 faster-whisper，避开 PyAV 兼容报错；默认 `initial_prompt=None`（不继承上一条求职提示词）。
- **缓存与版本**：先算 `cache_key`（平台 ID、媒体 SHA-256、字幕 SHA-256、`kind`、模型指纹、转写参数、`PIPELINE_VERSION`）查缓存再决定是否转写。相同任务复用版本且 `asr_calls_this_run=0`；原料或参数变化生成新版本，旧版本目录与 `transcript.json` 永不覆盖。`current.json` 原子更新，仅成功版本（`ready` 或真实 `no_speech`）进入版本库；失败写入 `attempts.jsonl` 与 `runs/*.json`，保留旧有效版本并给出可区分错误码与恢复步骤。
- 无音轨（`no_audio_track`）与解码后无有效语音（`status="no_speech"`）分开；`no_speech` 可缓存避免无效重跑，但**无稿不生成摘要**。

### 结构化摘要笔记与阅读页

阅读页 `reader.html` 为纯静态零外部请求页面：显示来源、稿件性质、全文、时间点/段落号与核对状态；点击时间点或摘要引用跳转本机视频并暂停（偏差控制在 1 秒内），视频移动后文字仍可读，重算哈希匹配后自动指向新位置（也可本地重新选视频文件）；所有外部文本经 HTML 转义且 JS 不拼接 `innerHTML`。

摘要通过 `--note note.json` 附加到**指定版本**（`transcript_version_id` 必须完全一致），包含：

- `viewpoints`（观点，每条必须带非空 `citations`）、`evidence`（证据，含 `claim` 与 `segment_id`，可标 `evidence_sufficient:false` 表示画面证据不足）、`limitations`（限定）、`review_points`（回看位置）。
- `author`、`method`、`auto_generated`（布尔）、`human_involved`（布尔）、`human_note`：如实区分人工撰写与自动生成，模板不内置任何样片文案。
- 引用可带 `quote`：程序强制校验它是所引段落（或 `segment_id..end_segment_id` 区间）原文子串，`start` 若填写须与段落起点一致；`verification.spot_checks` 记录开头/中间/结尾抽查与独立「校注」（页面与机器原文分开渲染）。

### 云端情景测算（纯计算，不上传）

```bash
python -m app.cost_model --audio-sec 1616.2 --input-tokens 30000 --output-tokens 5000
python -m app.cost_model --batch batch.json
```

分列「现成稿（仅文本费用）」与「缺稿（云转写 + 文本费用）」，费率可用 `--asr-rate`、`--in-price`、`--out-price` 调整。不会上传任何数据。

### 纯标准库离线重放（干净目录无需模型/媒体/第三方包）

```bash
python -m compileall -q app launcher.py tests scripts
python -m unittest discover -s tests -v
python scripts/replay_example.py --out ./replay_out
```

Windows 中文系统若在纯命令行环境遇到基线旧测试用默认 GBK 读 UTF-8 文件的报错，可设置 `PYTHONUTF8=1`（等价 Linux CI 的 UTF-8 默认编码）；若遇沙箱默认临时目录 `os.replace` WinError 650，将进程内 `TEMP`/`TMP` 指到工作区可写目录；保留系统 `SystemRoot` 等环境变量（只需不挂第三方依赖的 `PYTHONPATH`）。

重放脚本只用 `examples/synthetic/` 下原创合成字幕与 CSV（ID 均为虚构合成值），真实执行字幕导入、TXT 无时间戳、缺素材分类报错、缓存命中与阅读页/摘要渲染，不伪造模拟转写稿。

## 第 3 轮：跨视频知识整合与 A/B/C 对照（本地离线）

- **新增通用模块** `app/synthesis.py`（纯标准库）：`build_synthesis_package(store, spec, out_dir, ab_bundle=None, require_current_version=None, allow_historical=False)` 从 `Store` 中 3 个（或 ≥2 个）已核验版本与独立主张/引文 JSON 生成跨视频整合阅读页 `index.html`、`C_跨视频整合.md`、`证据表.csv`、`synthesis_manifest.json` 及带来源返回条的各来源 `reader.html`；传入 `ab_bundle` 时同时生成 `A_逐条摘要.html`、`B_通用整合基线.html` 与三栏 `compare.html`。模板不内置任何样例主题文案。
- **自动化边界如实声明**：本模块负责来源/权利/完整性门槛检查、引文子串与伪时间校验、共识多源与独有归属强制约束、版本新鲜度（过期引用）校验、HTML/Markdown/CSV 与证据链接生成；**主张提炼与论述措辞来自外部传入的 spec（本轮由 AI 执行者阅读文本撰写），不是本模块本地自动做语义理解**。A/B 对照文案为冻结提示词下模型产出原样保存，`scripts/run_round3_demo.py` 重放时只做本地导入核验与排版生成，不会伪造“软件自动调模型”。
- **来源门槛**：待核对（无 `v` 版本号或 `source_verified=false`）、非 `ready`、无强文本依据、`usage_basis` 不在 `own`/`licensed`（可配置 `allowed_usage_bases`）、内容/分段与独立 `integrity.json` 不一致、同一平台 ID 重复、或去空白后正文完全相同的伪装多源，一律拒绝进入合稿。旧式「文件名+MP4报告」弱依据记录同样拒绝。
- **引文与分类规则**：`quote` 必须为目标段落原文子串；`segment_id` 必须存在；`start=None` 的纯段落材料禁止附带任何 `start`/`time_label`（报 `untimed_segment_fake_time`）；有时间轴段落若给 `start` 必须与段首一致。`common` 至少两条不同来源（且正文非重复）；`real_divergence` 至少两个来源；`unique` 全部引用须来自 `unique_to`；`numeric_scope` 必须填数值/单位/口径/适用条件；`unanswered` 禁止附答案引文（citations 必须为空）；`editor_inference` 在页面单独框标「编辑推论（非原稿直接陈述）」。
- **证据追溯与往返**：合成页点击引用跳转到 `sources/<key>/reader.html?back=claim-<cid>#seg-N`，源页吸顶条「← 返回合稿文章」回到对应主张锚点；无 JS 时返回条静态链接退化为返回文章首页。`assert_citations_fresh(store, manifest)` 检查原稿被替换、`transcript.json` 被改动或当前有效版本已更新导致的过期引用（报 `stale_citation_source_version`）。
- **重放与测试**（纯标准库、零网络）：
  - `python scripts/run_round3_demo.py --out ./round3_demo_out` 生成主阅读页 `index.html`（C 跨视频整合）、`compare.html`（A/B/C 对照）、Markdown、CSV 与来源原稿核对页。
  - 仓库标准库测试共 96 项，含 7 项修订回归。演示使用原创合成短讲，不能据此推断真人效果。


## 第 3 轮定向返修（修订版 C v2、默认新鲜度门槛与综合检查）

- **默认拒绝旧稿构建**：`app.synthesis.build_synthesis_package` 在创建输出目录或写任何文件之前执行全部版本新鲜度、完整性、使用依据与引文校验。默认（`require_current_version=None`）要求引用版本为当前最新版本；即使旧调用方传 `require_current_version=False`，也不能在未显式声明历史模式时生成普通新稿。
- **显式历史模式**：仅当显式传 `allow_historical=True` 时允许绑定非当前版本；页面顶部与 Markdown 明确标红「历史版本快照（非当前最新版本）」、写明绑定旧版与构建时最新版本，**绝不自动把旧 `version_id` 换绑到新版本**。若绑定版本目录原稿哈希/完整性被破坏，历史模式同样拒绝。
- **引用匹配 vs 使用依据**：`assert_citations_fresh` 只证明引用与绑定版本原文/分段哈希一致（其返回明确标注 `usage_basis_checked=False`、`can_continue_use=None`）；内容权利由 `check_usage_clearance` 独立核查当前 `usage_basis`。一次性综合检查：
  - 代码入口：`evaluate_synthesis_snapshot(store, manifest, require_current=True)` 返回 `引用匹配核验_citation_freshness` 与 `使用依据核验_usage_clearance` 及综合结论 `can_continue_use`；
  - 命令行入口：`python scripts/check_synthesis.py --out <演示目录>`（可自动使用的退出码为 0，否则为 1）。静态导出为生成时快照，不承诺联网追踪权利变化或自动撤回已保存页面。
- **演示入口防自动换绑**：`python scripts/run_round3_demo.py --out <目录>` 默认读取修订版独立主张 `examples/round3_synthetic/synthesis_claims_v2.json`，若输入文本改动后导入的新当前版本与主张绑定的 `version_id` 不一致，返回退出码 3（`demo_input_changed_claims_not_auto_rebound`）拒绝把旧主张套到新文本。可用 `--claims` 显式指定重新核对过的主张文件。初版 C 独立主张 `synthesis_claims.json` 原样保留，初版 HTML/MD/CSV/对照页原样字节存于 `examples/round3_synthetic/historical_v1/`，重放时在 `<out>/历史版本_C初版/` 提供可直接点击的原样存档副本。
- **C 修订版阅读体验与篇幅口径**：正文采用流畅小节文章排版（每段末尾简洁出处链接），主张编号、版本哈希、原文引句、来源权利表与完整证据表放入默认折叠附录。统一计数规则为对主阅读区全部面向读者的字段值求和（含 `direct_answer`、各 `statement`、`detail`、`condition_label`、数字四字段 `value/unit/scope/condition`、未答 `why_unanswered/needed_evidence`），排除标题、标签词、导航、引文链接与折叠附录；页面每个字段带 `data-rfield` 属性，代码在写盘前用 HTML 解析器独立复算，不一致即报错。A、B 原始文案与提示词完全冻结。
