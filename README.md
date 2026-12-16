# 办事助手：制度知识库与 Agent 聊天

本地试用程序：简易登录、个人会话隔离、共享 PDF 制度知识库、员工经验、RAG 检索和 Agent 流式问答。前端 Vue 3 + TypeScript + Vite + Element Plus，后端 FastAPI + Pydantic AI + SQLite。解析、OCR、嵌入都在本机 CPU 运行，只有聊天会调用所配置的模型服务。

实现细节见 [docs/实现说明.md](docs/实现说明.md)，进展见 [开发计划.md](开发计划.md)、[验证记录.md](验证记录.md)。以下命令均在项目根目录的 PowerShell 中执行。

## 首次准备

```powershell
uv sync --locked
npm --prefix frontend ci
uv run --locked python -m backend.prepare
```

`backend.prepare` 下载并校验本地模型（需联网访问 Hugging Face 与 ModelScope，已准备的只校验）：中文嵌入 `BAAI/bge-small-zh-v1.5` 约 90 MB，RapidOCR 识别模型约 32 MB，版面检测与表格结构模型约 15 MB，都保存在 `data/models/`。无需 GPU 或向量数据库服务。

在项目根目录新建 `.env`，按所用模型填写（改完重启后端并新建会话）：

```dotenv
# DeepSeek（默认）
MODEL_PROVIDER=deepseek
DEEPSEEK_API_KEY=填写你的密钥
DEEPSEEK_MODEL=deepseek-flash

# 或 OpenAI：MODEL_PROVIDER=openai、OPENAI_API_KEY、OPENAI_MODEL，
#   可选 OPENAI_API=responses|chat_completions、OPENAI_REASONING_EFFORT=low 等
# 或本机 Ollama（无需密钥，需先启动 Ollama 并下载模型）：
#   MODEL_PROVIDER=ollama、OLLAMA_MODEL=qwen3.5:9b-q8_0、OLLAMA_BASE_URL=http://localhost:11434/v1
# 或院内 GPU 服务器上的 vLLM（需连接 iNode VPN）：
#   MODEL_PROVIDER=vllm、VLLM_API_KEY、VLLM_MODEL=qwen、VLLM_BASE_URL=https://10.8.58.66:8000/v1、
#   VLLM_CA_CERT=certs/vllm-ca.crt（院内 CA 证书，不入库）
#   可选 VLLM_PROXY=socks5h://127.0.0.1:10800：本机没有 VPN 时，经 ssh -N -D 10800 借另一台已连 VPN 的
#     电脑转发，只有模型请求走该代理；留空直连。也支持 socks5://、http://、https:// 代理
#   可选 VLLM_REASONING_EFFORT=off|low|high|xhigh（留空使用服务端默认值，Qwen4 服务当前为 high）
#   vLLM / OpenAI 下聊天框可附带图片提问（每次最多 5 张，自动压缩）；思考内容不展示，但随历史回传
#   配好后运行 uv run --locked python scripts/check_llm.py 自检连通、密钥、工具调用、图片和思考回传
# 可选 OPENING_SEARCH=on|off：每轮先用用户原话自动检索一次（默认 off，暂停中）
# 可选 UPLOAD_MAX_PAGES=100：上传 PDF 的页数上限（1–200，默认 100），浏览器预检和后端解析都按它检查
# 可选解析提速（多核服务器上用；留空即原有设置：一次解析一份、扫描页逐页识别、文字识别 2 线程）：
#   PARSE_WORKERS：同时解析的进程数，大于 1 时扫描页多进程同时识别，批量上传和重建索引同时解析多份；
#     每个进程各自加载一套 OCR/版面/表格模型，多占内存。解析结果与默认相同，不需要重建索引
#   PARSE_THREADS：每个进程里每个模型的线程数；建议 进程数 × 线程数 ≈ CPU 核数，如 16 核填 8 和 2
#   EMBED_THREADS：嵌入模型线程数（默认 2），算片段向量和检索时算查询向量共用
```

缺少密钥、Ollama 未启动或未连 VPN 时，登录和知识库照常可用，只有聊天会提示未配置或调用失败。

## 启动

| 用途 | 启动什么 | 浏览器地址 |
| --- | --- | --- |
| 日常开发（前后端自动更新） | 后端 `--reload` ＋ Vite，两个终端 | http://127.0.0.1:5173/ |
| 使用构建好的页面 | 只启动后端 | http://127.0.0.1:8000/ |

**开发：**终端一启动后端，终端二启动前端，从 5173 进入：

```powershell
uv run --locked python -m backend --reload
```

```powershell
npm --prefix frontend run dev
```

**构建后使用：**前端源码有改动时先构建，再只启动后端，从 8000 进入：

```powershell
npm --prefix frontend run build
```

```powershell
uv run --locked python -m backend
```

后端默认只监听本机 8000 端口，`Ctrl+C` 停止；加 `--host 0.0.0.0` 后局域网其他电脑可访问，见下文「局域网访问」。日志写入控制台和 `data/app/logs/server-时间-模式.txt`：默认 `--log-mode simple` 只记请求与调用次数；`--log-mode detailed` 另记每次模型请求和工具调用的输入输出（API 密钥脱敏）。Windows 下 `--reload` 请在普通终端前台运行，不要重定向输出。

## 启动自检与常见问题

后端启动前会自检，不通过就列出原因并中止，按提示处理后重新启动：

| 提示 | 处理 |
| --- | --- |
| 缺少依赖 | 先停止正在运行的后端，再 `uv sync --locked`（切换分支后常见） |
| 嵌入模型或 OCR、版面、表格识别模型未准备 | `uv run --locked python -m backend.prepare` |
| 检索索引与当前程序的索引版本不兼容，必须全量重建（列出文件） | 停止后端，运行 `uv run --locked python -m backend.reindex`，用库中保存的原 PDF 重建全部索引（文档 ID、账号、会话、经验保留；含扫描件时需几分钟），完成后再启动 |
| 提醒：有 N 份制度的索引是按旧版切分规则建立的 | 不影响启动和使用。管理员在知识库里筛选“旧版索引”，进入选择模式勾选后点“重建索引”，后台逐份重建；也可以停后端运行 `backend.reindex --outdated` 一次重建全部旧版 |
| 端口 8000 已被占用 | 已有后端在运行：在原终端 `Ctrl+C`；不确定时 `netstat -ano \| findstr :8000` 查进程 |

其他情况：

- `uv sync` 报 `cv2.pyd` 拒绝访问：后端或重建进程占用着 OpenCV，先全部停止再同步。
- `data/app/ocr-cache.sqlite3` 是扫描页文字识别结果的缓存，可随时删除（删了只是下次重建索引要重新识别，较慢）；备份运行库时不必带上。
- 8000 打开的页面是旧的：重新 `npm --prefix frontend run build`，或开发时改用 5173。
- 中文路径下 `npm run build` 直接退出（`-1073740791`）：Node 24.12.0 的已知问题，升级到 24.13.1 及以上。

## 局域网访问

先构建前端，再以 `uv run --locked python -m backend --host 0.0.0.0` 启动，其他电脑用 `http://本机IP:8000/` 访问。需要在 Windows 防火墙放行 TCP 8000 入站（网络类型设为「专用」），并给本机固定 IP。开放前先改掉测试账号的默认密码。仍只支持单进程运行，不要同时开两个后端。

### HTTPS（自签名证书）

先生成证书（写到 `data/app/certs/`，有效期 825 天，IP 变了或快到期时重新运行；`server.key` 是私钥，不要外传）：

```powershell
uv run --locked python scripts/make_cert.py --ip 本机IP
uv run --locked python -m backend --host 0.0.0.0 --https
```

加 `--https` 后网页走 443 端口，同事访问 `https://本机IP/`；8000 端口只做跳转（307），旧的 `http://本机IP:8000/` 地址会自动转到 https。防火墙需同时放行 TCP 443 和 8000。证书没有机构担保，浏览器首次访问会提示「连接不是私密连接」，点「高级 → 继续访问」即可。证书缺失时启动自检会中止，剩余不足 30 天时启动会提醒。`--https` 不能和 `--reload` 同时使用。

## 账号与登录

新数据库只自动建一个高级管理员账号 `admin`，初始密码 `demo12345`。旧库里原有的 alice、bob 等账号保留。

- **初始密码必须改**：凡是用 `demo12345` 登录的账号，以及用下面脚本设置过密码的账号，登录后只能进入「修改密码」页，改完才能使用。新密码至少 8 位，不能与账号相同，不能是 `demo12345`。
- **自己改密码**：左下角钥匙图标进入「修改密码」，需输入原密码；改完后该账号在其他电脑、浏览器上的登录全部退出，当前浏览器保留。
- **登录保持**：7 天不使用才需要重新登录，期间每天使用会自动顺延。掉线后重新登录会回到原来的页面。
- **试错锁定**：同一账号连续输错 8 次锁定 15 分钟；同一台电脑每分钟最多尝试 20 次。锁定计数在内存里，重启后端即解除。

**三类角色**：

| 角色 | 能做什么 | 怎么授予 |
| --- | --- | --- |
| 高级管理员 | 管理员的全部权限，另加「用户管理」 | 只能在服务器上用脚本授予或撤销；升级前原有的管理员账号自动成为高级管理员 |
| 管理员 | 管理制度库（上传、目录、移动、删除）、「管理工作台」审核经验、「回答反馈」 | 高级管理员在「用户管理」里把普通员工设为管理员，也可降回 |
| 普通员工 | 问答、浏览知识库、记录经验、给回答点赞点踩 | 默认角色 |

**用户管理**（仅高级管理员，左侧「用户管理」）：新建账号（填初始密码，角色可选普通员工或管理员）；批量导入（粘贴“账号,姓名”两列，共用一个初始密码，都是普通员工，有一行不合格整批不导入）；改姓名、在普通员工和管理员之间切换；重置密码（该账号立即下线，下次登录须改密）；停用 / 启用（停用即下线、不能登录，聊天和经验等记录保留，不提供删除）；强制下线；查看操作记录。高级管理员账号在网页上只能改姓名、强制下线，不能改角色、停用或重置密码。账号只能用 2–40 位字母、数字、下划线、点或连字符。

服务器上的账号脚本（新密码输入两次、不回显；设置密码后该账号需重新登录，并在首次登录后改成自己的密码）：

```powershell
uv run --locked python scripts/set_password.py admin                        # 重置已有账号的密码
uv run --locked python scripts/set_password.py zhangsan --name 张三           # 新增普通员工
uv run --locked python scripts/set_password.py lisi --name 李四 --role super  # 新增高级管理员
uv run --locked python scripts/set_password.py zhangsan --role super         # 已有账号设为高级管理员（不改密码）
uv run --locked python scripts/set_password.py zhangsan --role employee      # 撤销为普通员工（不改密码）
```

`--role` 可选 `super`（高级管理员）、`manager`（管理员）、`employee`（普通员工）。不能撤销最后一个启用中的高级管理员。

管理员也看不到其他人的聊天。

## 功能概览

- **办事助手**：流式回答，可展开「检索过程」查看每步查询与结果；需要条件时会弹出追问卡片。回答引用打开右侧证据栏，在原 PDF 上高亮所查片段。
- **知识库 → 制度**：制度按目录树存放，搜索时改为结果列表并显示所在目录；阅读器默认「切分预览」显示实际检索片段。管理员先在树里选中目录（默认根目录），再「上传文件夹」或「上传文件」：文件夹连同各级子文件夹按原有层级放入选中目录，同名目录合并；非 PDF、隐藏文件和 `~$` 临时文件自动忽略。选好后浏览器先读每份页数并按文件内容查重，列出勾选清单：库里已有的（鼠标悬停可看库中位置）和清单里内容重复的不可勾选；超过页数上限、超过 20 MB、加密或打不开的默认不勾，可临时调低或调高本次上限（不超过 `UPLOAD_MAX_PAGES`）。确认后逐份上传、后台逐份解析（配置 `PARSE_WORKERS` 后同时解析多份，先解析完的先入库），上传过程中需保持页面打开；「查看明细」显示每份是否入库、已在库中（同一份 PDF 只入库一次）或失败原因，记录存在数据库里，重启后已收到的文件继续解析，失败的可重试。目录可新建、改名、移动；点「选择」进入选择模式，可在目录树或搜索结果里勾选多份制度和目录（勾目录即勾其下全部内容，Shift 连选），从底部操作栏批量移动或删除。删除前确认框列出会删多少份、其中几份有片段标记或填表模板；勾选的目录里有内容时可选「保留，移到上一级」（同名目录合并）或「一起删除」。管理员还能标记人工校验（看过切分预览、确认解析和切分无误）：列表上方显示校验进度，可筛出未校验或「待复核」（校验后重建过索引）的制度，目录后显示「已校验/共几份」；阅读区「标为已校验」后可直接打开下一份未校验的，也可在选择模式里批量标记。校验状态不影响检索，员工看不到。
- **员工经验**：任何人可记录经验并提交审核；管理员在「管理工作台」调整、发布或下架；已发布经验可在知识库浏览，并参与助手检索。

## 目录与数据

- `backend/`：后端（`parsing/` PDF 解析与表格识别，`indexing/` 结构树与检索片段，`knowledge/` 资料维护、检索与查表）。
- `frontend/`：Vue 前端；`设计样稿/`：已确认的静态样稿，不参与构建。
- `tests/`：后端测试。`data/fixtures/`：三份模拟制度（非正式依据）。`测试素材/`：本地真实制度，Git 忽略。
- `data/app/banshi.sqlite3`：账号、目录、原 PDF、检索索引、上传记录、会话与经验；`data/app/uploads/`：已收到待解析或解析失败的上传文件；`data/models/`：本地模型；`data/app/logs/`：日志。三者都不纳入 Git。
- 备份：停止后端后复制 `data/app`；恢复时在停止状态放回原处。只支持单进程运行。

## 自动测评

测评集是一份 Excel（“测评集”页：编号、问题、补全问法、计分要点、待确认要点、依据、期望行为、问题标注、答案标注、追问时的回答、是否测评……），放在被 Git 忽略的 `data/eval/`。先照常启动后端，再用一个单独的测评账号跑：

```powershell
uv run --locked python scripts/set_password.py eval --name 测评账号   # 建账号后先在网页登录一次改掉初始密码
$env:EVAL_PASSWORD = "测评账号的密码"
uv run --locked python scripts/run_eval.py data/eval/常见问题测评集.xlsx --user eval --run 第一轮
```

脚本像员工一样逐题提问（补全问法一格可写多行，每行都问；助手反问时自动代答），默认跑 4 轮：每轮把全部问法完整跑一遍、单独打乱题序，同一题的几种问法不挨着（`--rounds` 可调），再用 `.env` 里配置的模型当裁判逐条判 覆盖/部分/未覆盖/说错，报告写到 `data/eval/runs/第一轮/测评报告-第一轮.xlsx`（汇总、明细、稳定性与问法对比）。明细里每题有“打开对话”链接：用测评账号登录后点开就是原始对话。同一个 `--run` 名称重跑只补没做完的题；改了计分要点后用 `--rejudge` 只重新判分；`--only C01,F13` 只测部分题；`--judge-effort low` 调低裁判思考强度；提问和判分默认 3 路同时进行，`--workers 1` 改回逐题。

## 验证命令

```powershell
uv run --locked python -m pytest -q
uv run --locked ruff check backend tests
npm --prefix frontend run build
```

测试使用临时数据库、本地模型和模拟聊天响应，不调用真实聊天 API；运行前需已执行 `backend.prepare`。
