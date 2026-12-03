# CSSCI 期刊增量采集

只使用 CSSCI 工作表。按原 Excel G 列排除「无下载源」「无官网」「知网」。首轮从官网最新一期开始，后续处理停跑期间新增的所有刊期，并复查最近两期。每刊独立保存起始刊期和进度。

## 入口清单

`CSSCI过刊浏览地址.xlsx` 的交接工作表保留序号、期刊名称、过刊浏览地址、官方网站四列。`input/journals.json` 是默认程序输入，包含候选入口、排除标记和逐刊核验依据。工作簿的汇总统计来自这份 JSON。传给 `--workbook` 的四列交接表需要配套的 `--registry`，程序按序号和刊名合并已有核验与排除信息。

CSSCI 期刊之间的期号 URL 由各官网页面提供。入口表不要求填写每期子 URL。当前内置首刊的公开浏览器目录阅读，以及能在 HTML 中识别刊期和文章链接的通用阅读器。需要年份下拉、分页、动态控制或其它页面结构的来源，可以接入下文的识别模块。

## 服务器运行

需要 Python 3.12 或 Docker Compose。以下命令从项目目录运行。

```sh
docker compose build worker
docker compose run --rm worker --data /data --id 1 --inspect
docker compose run --rm worker --data /data --id 1
docker compose run --rm worker --data /data
```

命令按顺序执行构建、首刊目录检查、首刊试跑、全体符合条件的期刊单轮采集。需要定时运行时，将最后一条作为服务器上已有调度器的任务，例如每日一次。Compose 命名卷为 `journal_data`，用于保留 SQLite、PDF 和报告。

改用宿主机目录挂载到 `/data` 时，先保证容器用户 `10001:10001` 有写权限。新建专用目录可以执行 `sudo install -d -o 10001 -g 10001 -m 0750 /opt/cssci/data` 后再配置挂载。已有数据目录及其内部文件也需要让该用户可写。

也可以直接用 Python 运行。Linux 安装 Chromium 所需系统库时用 Playwright 的 `install --with-deps chromium`。

```sh
python -m pip install -r requirements.txt
python -m playwright install chromium
python -m collector --id 1 --inspect
python -m collector --data data
```

常用参数

| 参数 | 含义 |
|---|---|
| `--id 1` | 指定 CSSCI 序号，可多次使用 |
| `--inspect` | 检查目录及目标刊期 |
| `--recent 2` | 回看期数 |
| `--workbook path.xlsx` | 读取原始「CSSCI」表，按「是否下载」排除，或合并四列交接表和 `--registry` |
| `--data data` | 持久化目录，包含断点、PDF 和报告 |
| `--resolver collector.handoff:build` | 接入单独运行的目录识别模块 |

新下载的 PDF 输出到 `data/pdf/cssci/<序号_刊名>/<年>/<期>/`。复跑会按 SQLite 记录复用旧版已保存的文件，包括原 `pdf/cssici/` 下的存档。PDF 可读但提取文字无法确认标题时，文件保存在 `data/review/cssci/`，等待 OCR 或人工核验。两三个字的短标题可通过前两页的独立标题行核验。

SQLite 记录在 `data/state.sqlite3`，本轮条目及原因见 `data/reports/latest.json`。同一数据目录一次运行一个 worker。退出码 `0` 表示本轮没有记录到失败或目录缺口，`2` 表示部分期刊需要核查，`3` 表示数据目录已有运行实例。目录内尚未提供 PDF 的条目保留在补抓队列，超出最近两期后也继续尝试。若识别模块暂时打不开旧刊期，报告会保留该缺口。

## 4B 模型和浏览器接入

模型和浏览器识别执行端由学长部署，交付包提供采集 worker 和接入协议。用普通浏览器定位官网目录、年份选项和刊期按钮，并输出单刊观察记录。JSON 模式会把有观察文件的期刊交给该模块，缺少观察文件的期刊继续用内置阅读器。需要在浏览器里完成的合法下载可以通过交接文件提供给 worker 校验、去重和归档。见 [模型接入协议](模型接入协议.md)。

## 本次核验

2026-12-03 从 674 条 CSSCI 记录中按 G 列排除 283 条。本次检查 391 刊，已核验过刊入口 176 刊，有候选地址 29 刊，暂未确认入口 186 刊。另有 209 个候选入口或查找起点经用户人工核实，该数字与上面的分类可重叠。逐刊记录见 `input/journals.json` 的 `status`、`evidence`、`seed_url` 和 `seed_verification` 字段。入口核验只覆盖目录识别，批量 PDF 采集仍取决于各站目录结构和下载入口。

2026-12-03 在交互式浏览器核实，安徽大学学报的总目录是 `https://ahdxzsb.ahu.edu.cn/#/dlistnum`。第 5 期和第 4 期分别打开 `IssueId=120` 和 `IssueId=119`，页面上可见 PDF 下载入口。当前环境的独立无头试跑返回 412，已照实记录。模型接入后应在新服务器现场复测，遇到来源限制时让该刊记录原因。

用财经问题研究的 2026 年第 10 期实测了下载及复跑。第一次保存 8 份 PDF，1 条因连接中断未完成。第二次复用 8 份并补回 1 份。测试数据在本地核验目录，服务器部署项目从空目录起跑。

`python -m unittest discover -s tests -v` 验证了首轮范围、去重、旧版归档路径、超窗补抓、短标题与扫描件、四列交接表，以及模型回退和文件交接。当前电脑通过了 Docker Compose 配置检查，Docker 引擎未启动，容器构建及新服务器运行待部署时验证。4B 模型由部署方接入。
