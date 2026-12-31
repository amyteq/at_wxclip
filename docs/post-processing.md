# 视频后处理：截屏 / 文字 / 总结

拿到可播放文件之后，一条命令走完三步，产物落在 `processed/<文件名>/`（不进版本库）：

```bash
wx-dlh process downloads/xxx.mp4              # 截屏 → OCR → 总结
wx-dlh process downloads/xxx.mp4 --no-summary # 只到文字，不调模型、不需要凭据
```

```text
processed/xxx/
├── shots.json              # 选了哪几帧、为什么选、当时的场景分
├── shot-001-t0.00s.jpg …   # 关键帧截屏
├── text.txt                # 去重后的 OCR 文字
├── text.json               # 每张截屏各读出什么，原始输出也留着
└── summary.md              # 总结、模型和截图数，非默认服务另列服务名和 token 用量
```

三步也能单独跑，产物互相复用 —— 改 prompt 重跑一次总结，不会重新截屏、重新 OCR：

```bash
wx-dlh shots <视频>                    # 只截屏
wx-dlh extract --check                 # 先看 OCR 能不能跑（缺哪个语言包）
wx-dlh extract <视频|目录>             # 只提文字
wx-dlh summarize <视频|目录>           # 只总结
wx-dlh summarize <目录> --dry-run      # 把请求体打出来看，不发请求
```

**截屏**时，`wx-dlh shots` 默认在第 0、1、2 秒各截一张，跳过超出画面范围的时刻（片长未知时片头只截第 0 秒）。片头截图计入 `--max-shots` 上限（默认 12 张）。接着按 ffmpeg 的场景分数挑选后续变化最大的画面，检测结果（含首帧）少于 `--min-shots` 时则在片头之后均匀取帧。如果只选到了片头，第 2 秒之后还有可截的画面且张数未达上限，程序会再截一张。优先选场景切换处，没有合适的切换点就取剩余画面的中点。指定 `--every` 则只按固定间隔截屏，不受张数上限限制。音频可能比画面长，因此程序会用 ffprobe 探测视频末帧，把截图时间限制在末帧及以前。`shots.json` 仍记录文件总时长。若视频流时长未知、探测失败、超时或读满 512 个包，就沿用原来的片长规则。此时仍可能截不到画面，命令会报错退出。

**文字提取先走 OCR 这条路**：视频号下载下来没有字幕流（字幕是烧进画面的），而实测样本本身就是一张文字卡片 —— 内容全在画面上，没有旁白。截屏已经有了，OCR 只是每张多调一次 `tesseract`，不下模型、不加 Python 依赖。同一张卡片跨帧重复的行会按相似度合并，但**数字不同就不算重复**（宁可留一条近似重复，也不能把金额、版本号删掉）。语音转写单独保存在 `transcript.txt` 和 `transcript.json`，不改 OCR 结果。

```bash
# 缺中文语言包时 extract --check 会把两种装法都告诉你
sudo pacman -S tesseract-data-chi_sim tesseract-data-eng     # Arch
wx-dlh extract <目录> --tessdata-dir ~/.local/share/tessdata # 不用 root 的那条路
```

## 本地语音转写（可选）

对一条已能播放的本地视频运行 `wx-dlh transcribe VIDEO [--out DIR] [--redo]`。只做转写，不截屏、不做 OCR、不生成摘要。装好程序和模型后可离线使用，声音和文字都留在本机。跳过这步时，其他命令照常使用，无需安装转写工具或增加 Python 依赖。

在一台 16 GB 的 M5 Mac 上比较了三条视频，包括普通话口播和带背景音乐的片段。SenseVoice 更快，快速口播漏字较多。whisper.cpp 1.9.6 的 large-v3-turbo 自动语言模式在中英混说时比固定中文少漏英文，术语命中也多于 SenseVoice。术语命中是间接指标，没有人工标准答案。这台 Mac 每秒约处理 11 秒音频，峰值内存约 1 GB，其他平台未测。默认用 `whisper-cli`，自动识别语言（`auto`），4 线程。语音活动检测（VAD）始终开启，在 46 段无语音或接近无语音的样本中，出字的片段从 46 段降到 3 段。

**安装工具**。macOS 用 `brew install whisper.cpp`，Arch 用 `pacman -S whisper-cpp`。若缺少 `ffmpeg` 或 `ffprobe`，分别用 `brew install ffmpeg` 或 `pacman -S ffmpeg`。1.9.6 发布页没有现成的 Windows 程序，Windows 未测试。

**准备模型**。在自选的空目录手动下载主模型（约 547 MiB）和 VAD 模型（约 0.9 MiB）。程序不会自动下载。另请为临时的单声道 16 kHz PCM WAV 每分钟留约 1.9 MB 空间。

```sh
curl -fLO https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3-turbo-q5_0.bin
curl -fLO https://huggingface.co/ggml-org/whisper-vad/resolve/main/ggml-silero-v5.1.2.bin
shasum -a 256 ggml-large-v3-turbo-q5_0.bin ggml-silero-v5.1.2.bin
```

Arch 也可用 `sha256sum` 核对这两个文件。逐项对照下面的 SHA-256，任一不符就停下。

```text
394221709cd5ad1f40c46e6031ca61bce88931e6e088c188294c6d5a55ffa7e2  ggml-large-v3-turbo-q5_0.bin
29940d98d42b91fbd05ce489f3ecf7c72f0a42f027e4875919a28fb4c04ea2cf  ggml-silero-v5.1.2.bin
```

两项都匹配后，在模型目录执行以下命令。单独运行时也可把这两个绝对路径写到当前目录的 `.env`，进程环境优先。流水线只用进程导出的绝对路径。

```sh
export WX_DLH_WHISPER_MODEL="$PWD/ggml-large-v3-turbo-q5_0.bin"
export WX_DLH_WHISPER_VAD_MODEL="$PWD/ggml-silero-v5.1.2.bin"
```

回到视频所在项目目录，按需执行：

```sh
wx-dlh transcribe downloads/xxx.mp4
wx-dlh transcribe downloads/xxx.mp4 --out processed --redo
wx-dlh summarize downloads/xxx.mp4 --dry-run
```

`--out` 指定产物根目录，默认取 `WX_DLH_PROCESS_DIR` 或 `processed`。在其下的 `xxx/` 中，`transcript.txt` 每段一行，带毫秒起止时间，如 `[00:00:01.250 --> 00:00:03.500] 文字`。`transcript.json` 记录版本、输入指纹、请求和检测语言、语音判定及过滤后的分段。超过面板单文件上限 256 KiB 的文件仍保留本地全文，面板不显示。

无音轨时只需用 ffprobe 探测。对于有音轨的视频，程序按句比较字母和数字，忽略大小写与标点，连续重复至少三次就整组移除。剩下少于 16 个字母或数字（包括汉字）和无音轨一样，写入“没有识别到语音”和空分段，视为成功。这套规则能减少音乐误报，也可能漏掉真实极短句或滤掉正常重复，不能完全区分人声和音乐。

复用要求两份文件完整、时间和文字一致，且视频和两个模型的规范绝对路径、大小、纳秒修改时间、请求语言和过滤规则版本匹配。同名视频不能互用。原位换过内容而大小和修改时间均未变时，用 `--redo` 重做转写，流水线用 `--force` 开新一轮。请勿同时手动写同一目录。单写者下每份文件单独替换，第二份发布失败会回滚。两次替换之间的瞬时读取、断电和强杀不在保证范围内。FFmpeg 和 whisper-cli 各限时 600 秒，流水线的整步超时若先到则提前停止。Linux 和 macOS 上只清理没有自行脱离进程组的前台子树。

## 总结

自选一个服务生成摘要时，`wx-dlh summarize` 和 `wx-dlh process` 会发送提示词、视频基本信息、去重后的 OCR 文字、有效的语音转写文字、所选截图和时标，不发送视频、音频或转写 JSON。**订阅 CLI 也会把这些资料交给所选服务，可能计费或消耗额度。** 只想在本地截屏和提取文字时，用 `process --no-summary` 跳过转写读取、模型配置、登录检查和总结。

`summarize` 可指定视频或已有 `shots.json` 的目录。它和 `process` 即使加 `--redo` 也不会启动转写。`summarize`、`process` 和流水线只读同目录中与视频匹配的转写，都需沿用转写时的两个模型变量。缺少任一变量就按没有转写处理，流水线可能再次生成摘要并收费。

`summarize --text FILE` 只读指定文字。缺少转写、转写无效或没有语音时，OCR 文字保持原格式和长度。有语音时，画面 OCR 和语音正文分栏，各取前 6,000 个字符（含内部换行），合计最多 12,000 个，不互借额度。十分钟口播约 4,500 字。此时即使 OCR 为空，`--max-images 0` 也能生成摘要，但空 OCR 仍会让 `extract` 和 `process` 退出 1。

先在仓库根目录用公开文字样本预览。下面的模型名是占位值，实际调用前请换成账户可用的模型。预览无需密钥或登录，不调用模型，也不写 `summary.md`。API 预览显示请求体，订阅预览显示服务、模型、标准输入和附图数量。图片数据会隐藏，文字仍可见，请勿公开私人资料的预览。

```bash
wx-dlh summarize --provider anthropic --model your-anthropic-model --text evals/summarize/m0-mac-duo/text.txt --dry-run
wx-dlh summarize --provider openai --model your-openai-model --text evals/summarize/m0-mac-duo/text.txt --dry-run
wx-dlh summarize --provider claude-cli --model your-claude-model --text evals/summarize/m0-mac-duo/text.txt --dry-run
wx-dlh summarize --provider codex-cli --model your-codex-model --text evals/summarize/m0-mac-duo/text.txt --dry-run
```

下面的命令会实际调用所选接口。确认基址和费用后再运行。它发送提示词、基本信息、去重文字和有效语音转写文字，不附图。

```bash
wx-dlh process downloads/xxx.mp4 --provider openai --model your-openai-model --max-images 0
```

**选择服务和模型**

每项设置依次取命令行参数、进程环境、当前目录的 `.env`、默认值。进程环境里的空值也会遮住文件中的同名值。先按 `--provider` 或 `WX_DLH_PROVIDER` 选服务，再读 `--model` 或该服务对应的变量。只填密钥或其他服务的模型不会切换服务。密钥只能通过环境或 `.env` 提供。

| 服务 | 模型变量 | 模型和登录方式 |
|---|---|---|
| `anthropic`（默认） | `WX_DLH_ANTHROPIC_MODEL` | 默认 `claude-opus-5`，使用 Anthropic Messages API |
| `openai` | `WX_DLH_OPENAI_MODEL` | 必填模型名，Azure v1 填部署名，使用兼容 Chat Completions 的 API |
| `claude-cli` | `WX_DLH_CLAUDE_CLI_MODEL` | 必填模型名，安装官方 Claude Code，本人在本机运行 `claude auth login` 选择 Claude 订阅 |
| `codex-cli` | `WX_DLH_CODEX_CLI_MODEL` | 必填模型名，安装官方 Codex CLI，本人在本机运行 `codex login` 选择 ChatGPT 登录 |

**凭据和费用**

- 默认服务使用 `ANTHROPIC_API_KEY`，按 Anthropic API 规则计费。原有 `ANTHROPIC_AUTH_TOKEN` 入口保留，同时设置时优先使用 API 密钥。**不要把 Claude 订阅的登录凭据填进 `ANTHROPIC_AUTH_TOKEN`。** [Claude Code 凭据使用说明](https://code.claude.com/docs/en/legal-and-compliance)要求通过官方流程登录，开发者不得收集、保存或中转 Claude.ai 凭据或会话令牌。
- 选择 `openai` 时设置 `OPENAI_API_KEY` 和模型名，用 `--openai-base-url` 或 `OPENAI_BASE_URL` 指定包含版本路径的基址，默认 `https://api.openai.com/v1`。只向你信任的地址发送密钥，服务商按 API 用量收费。Azure v1 的基址须包含 `/openai/v1`。
- [Claude 订阅调用](https://support.claude.com/en/articles/15036540-use-the-claude-agent-sdk-with-your-claude-plan)和 [ChatGPT 登录的 Codex](https://learn.chatgpt.com/docs/auth)使用相应计划的额度。实际额度和额外用量规则以账户设置为准。密钥登录会走 API 计费。

**本项目的限制**

- 两个 API 都接受正整数 `--max-tokens`（默认 16000）。Anthropic 使用 `max_tokens`，仅它支持 `--effort`（默认 `medium`）。OpenAI 兼容接口默认使用 `max_completion_tokens`，只支持旧字段的服务加 `--openai-token-field max_tokens` 或设置 `WX_DLH_OPENAI_TOKEN_FIELD=max_tokens`。程序只发送一个上限字段，失败后不改字段重试。基址末尾会自动追加 `/chat/completions`。只接受 HTTPS，直连本机的 `localhost` 和回环 IP 可用 HTTP，不跟随重定向。
- 两种订阅入口都不接受 `--effort` 或 `--max-tokens`。程序只通过本机官方 CLI 检查已有登录，拒绝密钥登录和无法确认的状态。预检限时 10 秒，无法检查剩余额度或锁定账号，请勿中途切换。遇到额度错误立即停止，不切换到 API。模型调用默认限时 120 秒。Windows 下请让 `PATH` 指向官方可执行程序，程序会拒绝可能调用命令解释器的 `.cmd` 和 `.bat` 包装脚本。
- 登录检查和总结时，wx-dlh 都会把进程环境中已设置的 `HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY`、`NO_PROXY` 及其小写形式原样传给所选的订阅 CLI（`claude-cli` 或 `codex-cli`）。其他代理变量和仅写在 `.env` 里的代理设置不会传给 CLI。代理地址可能含密码，请勿公开。
- 在 Linux 和 macOS 上，主线程调用订阅 CLI 时收到 `SIGHUP` 或 `SIGTERM`，wx-dlh 会终止 CLI 和同进程组的子进程，回收 CLI 进程并删除临时目录和附图。原本已忽略的 `SIGHUP` 仍会被忽略。Windows 关闭窗口时不保证完成这些清理。
- 默认从全片均匀选最多 4 张截图，宽度最多 768 像素。用 `--max-images 0` 只发文字，适合不支持图片的模型。用 `--image-width 0` 保留原图尺寸。没有文字也没有可发送的截图时，只能预览。
- `summary.md` 保留原有的模型和截图数，`process` 还写入视频路径和文字来源。Anthropic 的文件格式不变，另外三种服务在模型行下方增加服务名、输入和输出 token 数。终端也会显示用量，缺失或无效的计数显示“未知”，实际为 0 时显示 0。输入用量只取服务返回的输入计数，Claude Code 从缓存读写的部分另计，所以显示的数字可能很小。拒答或截断会返回失败。Anthropic 仍会写入拒答提示，新服务失败及任何已识别的截断都不会覆盖旧总结。

**验证范围**

自动测试使用模拟响应和进程。两种订阅入口于 2026-12-29 在 Linux 上各用一段合成视频实测过一次，都读出了只在图中出现的短码：Claude Code 2.1.358（`sonnet`）和 Codex CLI 0.180.0（`gpt-6-luna`）。macOS、Windows 和其他版本尚未实测。Claude Code 使用安全模式并禁用工具，部分托管设置仍可能生效。Codex 使用空工作目录、只读沙箱并禁用搜索等功能，托管策略控制的 `unified_exec` 可能仍开启，不能保证所有工具都已关闭。版本不支持所需选项时会停止。兼容服务的真实图文调用尚未实测，等待负责人验证。

提示词在 `wx_dlh/summarize.py` 的 `SYSTEM_PROMPT`，公开样本和评判标准见 [总结评测](../evals/summarize/README.md)。两个 API 都用标准库 `urllib`，无需额外的 Python 依赖。

## 可配置的后处理流水线

要按自己的顺序处理可播放的本地 MP4，可在 `~/.config/wx-dlh/workflows.toml` 保存下面的配置。Linux、macOS 和 Windows 都使用这个位置。若进程设置了 `XDG_CONFIG_HOME`，请用绝对路径，文件改放在其下的 `wx-dlh/workflows.toml`。只让机主写入配置和同级的 `workflows/`。不要使用链接，也不要把配置放进下载目录、产物目录或视频旁。程序不从当前目录搜索配置，写在 `.env` 里的 `XDG_CONFIG_HOME` 和 CA 路径都不能指定它。

这份示例只在本机截屏和提取文字。先装好前文所述的 FFmpeg、Tesseract 和语言包。原来的 `process` 仍按固定步骤运行，不读取流水线配置。

```toml
[pipelines.local]
on = []

[[pipelines.local.steps]]
name = "frames"
uses = "shots"

[[pipelines.local.steps]]
name = "ocr"
uses = "extract"
```

```bash
wx-dlh workflow local downloads/clip.mp4 --dry-run
wx-dlh workflow local downloads/clip.mp4
wx-dlh workflow local downloads/a.mp4 downloads/b.mp4
wx-dlh workflow local downloads/
wx-dlh workflow local downloads/clip.mp4 --force
```

首次预览会按顺序列出 `frames ocr`。预览只读快照，不锁定、不写文件、不启动程序。视频和产物目录的路径都要能用 UTF-8 表示。正式运行会等锁并重新读取进度。目标按给定顺序处理，同一路径只取第一次。目录按文件名排序，只取第一层的普通 MP4 文件，扩展名不分大小写，跳过链接和残片。

流水线和步骤名只用英文字母、数字、下划线和连字符，同一条流水线内步骤名不能重复。每步在 `uses` 和 `run` 中选一项。内置步骤有 `shots`、`extract`、`transcribe`、`summarize`、`obsidian`、`ds8t`，共用本轮产物，单独写 `summarize` 也会补齐截图和 OCR。**转写在本地完成。摘要会把提示词、视频基本信息、OCR 文字、有效语音转写文字和所选截图及时标发给所选服务，订阅 CLI 也一样，可能计费或消耗额度。** 先核对前文的服务设置和费用。子进程从程序目录启动，模型设置请通过进程环境提供。

要在摘要前加入本地语音转写，可把下面这段追加到同一份配置。这个示例只手动运行，先导出上文两项模型路径和所选摘要服务的设置。空 OCR 会让 `extract` 退出 1，如需继续可在该步加 `continue_on_error = true`，这一步仍计失败。

~~~toml
[pipelines.speech]
on = []

[[pipelines.speech.steps]]
name = "frames"
uses = "shots"

[[pipelines.speech.steps]]
name = "ocr"
uses = "extract"

[[pipelines.speech.steps]]
name = "voice"
uses = "transcribe"

[[pipelines.speech.steps]]
name = "summary"
uses = "summarize"
~~~

用 `wx-dlh workflow speech downloads/clip.mp4 --dry-run` 预览，确认发送范围和费用后去掉 `--dry-run` 执行。单独的 `transcribe` 步骤无需截图和 OCR，缺项时可单独运行 `wx-dlh transcribe VIDEO` 查看安装提示。摘要只复用本轮目录的有效转写。即使只配置了 `summarize`，新增、更换或移走有效转写也会使摘要及后续步骤重跑，完整的无语音结果也计入复用判断。

自定义步骤可写成 `run = ["/opt/my-tools/report", "--file={video}", "{out}"]`。第一项是机主信任的固定前台程序，其余每项是一个参数。`{video}` 和 `{out}` 分别替换为视频和本轮产物目录的绝对路径，只替换一次。标题、作者放在子进程环境变量 `WX_DLH_TITLE` 和 `WX_DLH_AUTHOR` 里，手动续跑和 `--force` 沿用该流水线为同一视频版本记录的标题和作者。没有记录时为空。程序直接启动，拒绝 shell、`env`、`busybox` 和批处理文件。不支持后台脱离或自行并发的命令。自定义程序能读取本机文件和环境，请先检查它是否外发数据或收费。

**自动运行默认关闭。** 只把要自动运行的流水线改为 `on = ["download"]`。改回 `on = []` 或省略这一行即可关闭。没有配置文件时，保存视频不会创建队列。开启后，用 `wx-dlh capture`、`wx-dlh download`、`wx-dlh redroid-save`、`wx-dlh redroid-run` 或通过来源检查的面板本页下载新保存一个符合条件的 MP4，入队并成功启动后台进程即可唤醒队列。流水线按配置顺序执行，保存方无需等锁或等待步骤完成。原始密文、已存卡片和图文不触发。面板先按上文的本页规则检查来源，无法核实时拒绝下载，也不排队。通过检查的重复请求在下载期间共用同一任务。

**进度和恢复**　产物默认放在 `processed/<视频 ID>/<流水线名>/<轮次>/<文件主名>/`，其中 `processed` 相对启动目录。续跑时请留在原目录，或始终将 `WX_DLH_PROCESS_DIR` 设为同一绝对路径。**换目录导致产物根目录改变时，已成功的步骤也会全部重做，摘要可能重复收费。**

视频 ID 来自规范绝对路径。配置文件旁的 `workflows/videos/<视频 ID>/state.json` 记录输入版本、产物目录、每步状态、UTC 时间、退出码和日志位置。每次尝试的日志在该视频目录下的 `logs/<运行 ID>/<序号>.log`。自动待办在 `workflows/queue/`，汇总在 `workflows/batches/`。这些文件可能含私人路径或文字，请留在本机。

每步默认限时 600 秒。`timeout` 可设为 1 到 86400 之间的整数秒。失败后默认跳过本视频的剩余步骤，下一视频照常处理。设置 `continue_on_error = true` 可继续执行，仍计为失败。手动处理一批视频时，轮到某个文件才发现它已移走，会列出文件名，计为失败后继续。全部成功或复用时退出码为 0，有失败为 1，输入或配置错误为 2。

排队失败时手动补跑。已排队但启动失败的任务留到下次有效唤醒。后台处理每条待办前都会检查整份 `workflows.toml`。配置损坏时，后台保留当前和后续待办，写入 `workflows/batches/blocked.log` 后退出，退出码为 1。此时新保存的视频不会入队。配置文件缺失、视频缺失或已替换时，后台会把对应待办记为失败并移除，继续处理下一条。

删除流水线、关闭自动运行或修改步骤只影响对应的流水线。新增流水线不处理旧待办。手动运行后，更早排队的待办会跳过同一视频版本的这条流水线，即使手动运行失败或中断。如果系统时间调早了，在时钟追上队列里最晚的待办时间前，再次保存同一版本也可能跳过这条流水线。

自动步骤继承持有运行锁的执行进程的环境，可能与保存视频时不同，包括 `PATH` 和模型服务选择（`WX_DLH_PROVIDER`）。需要固定程序位置时请写绝对路径。

手动汇总按视频统计成功、失败和整条复用。汇总时，终端和自动运行的批次日志会按顺序列出每个视频失败或中断的步骤及原因。批次日志还会写明跳过的原因。日志不含程序输出。要看输出，请先核对外部操作和费用，再单独运行失败步骤的命令，例如 `wx-dlh extract VIDEO`。

待办或对应的批次日志损坏时，待办改名为 `.invalid`，日志留在原处。其他视频继续处理。读写流水线记录时，如果磁盘已满或权限不足，后台会保留待办并停止，退出码为 1。手动运行会显示错误并停止，退出码为 2。两者都会把原因和已知的文件路径写入 `workflows/batches/blocked.log`。日志也写不进去时不会有新记录。预览不写日志。

在 Linux 和 macOS 上，步骤运行中按 Ctrl-C（`SIGINT`）会清理当前步骤，退出码为 130。收到 `SIGTERM` 或 `SIGHUP` 也会清理进程组，退出码分别为 143 和 129。启动时已忽略的 `SIGINT` 或 `SIGHUP` 仍会被忽略。Windows 上的流水线行为尚未实测。

无法确认步骤已结束，或 `workflows/active.json` 损坏、指向的状态文件缺失或损坏时，全部运行暂停。后台把原因写进 `workflows/batches/blocked.log`。按提示核对视频、状态文件和进程号。即使没有记下进程号，也要先确认该步骤及子进程都已结束。确认后删除 `workflows/active.json`，不要删除锁文件。状态文件完好时可直接重发手动命令。

修好配置、磁盘、权限或按上面的步骤安全处理 `workflows/active.json` 后，保留的待办要等下次有效唤醒才会按原顺序继续。改文件、预览、手动执行 `wx-dlh workflow`、面板「续跑」和「全部重跑」都不会排空自动队列。

损坏的 `state.json` 会留在原处。没有 `active.json` 指向它时，其他视频照常处理。要再处理这个视频，请先把损坏的 `state.json` 移走，再运行手动命令。**这条流水线的所有步骤都会重做，可能再次收费。标题和作者为空。**

失败或已中断的步骤不会自动重放。手动续跑前请核对外部操作，以免重复收费。成功且定义和所用参数相同的步骤会复用，缺少截图、文字或摘要时从相应步骤补跑。仅笔记缺失或过期时，只补写笔记，后面已成功的步骤仍复用。大小或纳秒修改时间变化会开启新一轮，两者都没变却换过内容时请用 `--force` 全部重做，旧轮次保留。

同一台机器、同一机主、同一配置根、本地文件系统上的手动和自动运行共用 `workflows/runner.lock`，每次只处理一个视频、一个步骤。连续保存时，`workflows/waiter.lock` 让最多一个自动进程等待运行锁。命令行和面板的手动请求直接等待运行锁，不受这个上限影响。**整机同时运行的 ffmpeg 进程最多 5 个**，还要计算流水线以外的任务。机主须为前台命令留出余量，无法确认时请关闭自动运行，只做预览。

### 将摘要写入 Obsidian，把视频复制到 DS8T

两个归档步骤可独立使用，都保留本地 MP4。把下面的示例加到同一份 `workflows.toml`。`archive` 先生成摘要，再写笔记，最后复制视频。**实际运行摘要可能外发文字和截图并产生费用。** 只需复制时选 `copy`，不需要摘要、截图、OCR 或模型。两条流水线默认都不自动排队。

```toml
[pipelines.archive]
on = []

[[pipelines.archive.steps]]
name = "summarize"
uses = "summarize"

[[pipelines.archive.steps]]
name = "obsidian"
uses = "obsidian"

[[pipelines.archive.steps]]
name = "ds8t"
uses = "ds8t"

[pipelines.copy]
on = []

[[pipelines.copy.steps]]
name = "ds8t"
uses = "ds8t"
```

只给选用的步骤设置下表的进程环境变量。手动命令用调用进程的环境。自动运行由持锁的执行进程读取目标和 `PATH`，它可能和保存视频的进程不同。`.env`、网页、待办和视频旁的文件都不能设置归档目标。预览只检查本地输入和设置，不连接远端。归档目标未设置或设置有误时，面板显示该视频受阻，原因见 `workflows/batches/blocked.log`。

| 步骤 | 环境变量 | 要求 |
|---|---|---|
| `obsidian` | `WX_DLH_OBSIDIAN_VAULT` | 已有私人库的绝对路径，使用真实路径，逐级避开链接，末尾不要加 `/` |
| `obsidian` | `WX_DLH_OBSIDIAN_SUBDIR` | 库内已有相对子目录，可用中文、空格和 `/` 分层，不用空段、点段、盘符、反斜杠或链接 |
| `ds8t` | `WX_DLH_DS8T_HOST` | 机主 SSH 配置的别名，以 ASCII 字母或数字开头，后面还可用 `.`、`_` 和 `-` |
| `ds8t` | `WX_DLH_DS8T_DIR` | 远端已有的非链接绝对目录，每段以 ASCII 字母、数字或下划线开头，后面还可用 `.` 和 `-`，末尾不要加 `/` |

```bash
wx-dlh workflow archive VIDEO --dry-run
wx-dlh workflow archive VIDEO
wx-dlh workflow copy VIDEO
python -m wx_dlh obsidian VIDEO --out DIR
python -m wx_dlh ds8t VIDEO --out DIR
```

`VIDEO` 是本地可读、非链接的普通 MP4。单独调用时 `DIR` 是本轮产物根，笔记只读 `DIR/<视频主名>/summary.md`，包含生成信息，不调用模型。流水线内要先有本轮摘要。缺失、空白、链接或非 UTF-8 的摘要都会使笔记步骤失败。

**私人笔记**　笔记和远端视频都用本地完整视频的 SHA-256 命名，扩展名分别为 `.md` 和 `.mp4`。同内容共用一篇笔记，最后一次写入的本地位置生效。笔记含私人的 `file:` 绝对路径、校验值、标题、作者、来源、日期和日期依据。请检查库的同步范围。直接调用可用 `WX_DLH_TITLE`、`WX_DLH_AUTHOR`、`WX_DLH_SOURCE` 和 `WX_DLH_CARD_DATE` 提供文字，缺省标题和作者为空，来源为 `local`。抓取、面板和从记录下载记 `capture`，直接下载记 `download`。`Redroid` 的卡片日记 `card_day`，批量运行只记可能推定的月份 `YYYY-MM` 和 `card_month`。无卡片日期时用视频修改时间的 UTC 日 `file_mtime_utc`，不能据此判断发布日期。

笔记权限为 600，每次更新都会恢复这个权限。

手写内容请放在 `<!-- wx-dlh:end … -->` 结束标记的下一行起。保留文件首行、开始注释、生成区和结束标记。标记或校验有误时原件保留，请先手动整理。标题、作者和摘要中的代码围栏、Dataview 行内表达式、Templater 定界符和仿造标记会转为可读文字，其他插件语法不在保证范围。写入需支持按目录句柄逐级拒绝链接、同目录原子替换和独占建立文件名，不支持时会失败。

首次发布后中断不影响笔记的完整性，若每次更新都报 `note write failed`，请在停止写入后删除笔记子目录里残留的隐藏文件 `.wx-dlh-*.tmp`。

同一配置根的流水线排队执行。单独命令、Obsidian 编辑和跨机同步不受这把锁约束。写入前发现笔记已改会报 `note changed`，可在保存完成后重跑。请避开发布瞬间编辑或同步，最终复查到原子替换之间仍有竞争，未落盘的编辑也无法检测。

**复制前提**　机主须事先配置 SSH 账户、端口和密钥并核实主机身份。直接探测和 `rsync -e` 都用 `ssh -o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=yes`，不提示输入密码，不接受未知主机。两端需有兼容的 `rsync`，远端还需支持 shell 独占创建、`stat -c`、`sha256sum`、`ln -T` 非覆盖硬链接和 `rm`。不会建目标目录。建议把复制放在最后，并按文件大小设置整步 `timeout`。

远端视频权限为 600，只有 SSH 账户能读，媒体服务器使用其他账户时请自行调整权限。

机主已在 macOS 26.4.1 核对系统 `openrsync` 的版本和帮助，显示协议 29、兼容 rsync 2.6.9，列有 `--partial`、`--partial-dir`、`--append`、`--inplace`、`--ignore-existing`、`--timeout` 和 `--out-format`。Homebrew rsync 3.x 可能在 `PATH` 中优先，会自行转义远端文件名。这里用共同的 `--partial`、`--append` 和 `--timeout=60`，只传安全的 ASCII 目标名，不给目标参数嵌入引号，不依赖 `--append-verify`、`--protect-args` 或 `--secluded-args`。版本和选项核对不代表两端实测。

本轮产物目录里的传输记录只保存随机标识。中断后先检查对应暂存件的链接数、长度和已有部分的 SHA-256，再续传。暂存件已丢失或记录为空时，重跑会从头复制。传完核对完整 SHA-256，再独占建立成品名，最后重新校验成品。已有同内容成品免传，异内容、符号链接或不明暂存件会报冲突，保留原件。两机使用独立的本轮目录和暂存名，可能重复传输，不能覆盖对方的成品。不要跨机共用产物目录。恶意改动远端目录或底层存储故障不在保证范围。

已有同内容成品时，重跑只清理本轮记录对应且内容相同的暂存件。没传完的文件会保留。没有复制任务在运行时，可手动删除 NAS 上不再需要的 `.wx-dlh-*.part`。

报 `remote conflict` 时先看 NAS 上的 `校验值.mp4`。若内容不同，或是符号链接、目录等非普通文件，请核对后移走该项，删除暂存件无效。同内容硬链接无需移走。若暂存件冲突或校验不符，请停止复制，确认可丢弃后删除 NAS 上的 `.wx-dlh-校验值-标识.part` 和本轮产物目录里含同一标识的 `.ds8t-*` 记录。若记录损坏、读不出标识，删除这条以 `.ds8t-` 开头的记录只会让复制从头开始。

自动运行遇到归档配置错误时，有笔记或自定义步骤的流水线会保留标题和作者。笔记还会保留来源和卡片日期。手动补跑沿用同一视频版本的记录。

失败后先检查日志里的固定原因，修正连接、空间或笔记问题，保持视频版本、产物根、步骤和设置不变，再发同一条 `wx-dlh workflow NAME VIDEO`。不要加 `--force`，它会开新一轮，可能重新付费。失败不会自动重放。`ds8t reused` 表示复用先前成功记录，没有连接远端。若要重新校验远端，单独运行 `ds8t` 命令。

机主启用前请用一条允许保存的视频在真实库和 DS8T 各执行一次并重跑。只记录笔记内容、手写保留、无重复、两端校验相同和本地保留是否通过，不公开路径、主机、媒体或校验值。
