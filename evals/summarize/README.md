# 总结 prompt 的固定样本

判的是**同一段文字喂给同一个 prompt，输出是否还合格**。prompt 本身不在这里 —— 它是 `wx_dlh/summarize.py` 里的 `SYSTEM_PROMPT`，跟着 wheel 一起装；这里只放输入样本和评判标准。改那段文字之前，按下面的方法跑一遍每个样本并记录结果。

## 怎么跑

评测只用每个公开样本的 `text.txt`，通过 `--text` 传入去重后的 OCR 文字。评测不向模型发送视频或截图。

```bash
# 在本地检查两个样本的请求，不调用模型
wx-dlh summarize --text evals/summarize/m0-mac-duo/text.txt --dry-run
wx-dlh summarize --text evals/summarize/no-text/text.txt --dry-run
wx-dlh summarize --text evals/summarize/no-text/text.txt  # 检查本地报错，预期退出码为 1

# 仅由获授权的评测者调用模型，输出写入 Git 忽略的 temp/
wx-dlh summarize --text evals/summarize/m0-mac-duo/text.txt --out temp/eval
```

私人视频只在本机用 `wx-dlh summarize <片子目录> --dry-run --max-images 0` 检查请求。视频、截图、OCR 文字和请求体都留在本机。

在「历次运行」中，检查请求记为 `dry-run`，不按下方标准评分。只有收到模型回复才记为 `genuine`，并记录模型、档位、是否合格及未达标项。可用 `--model` 和 `--effort` 切换模型和档位。`m0-mac-duo` 调用模型时若未收到回复，在当次 PR 说明中记录错误类型。`no-text` 按预期在本地报错就算合格，不按失败上报。

## 样本

| 样本 | 输入 | 考的是什么 |
|------|------|-----------|
| `m0-mac-duo/` | M0 实测片子的真实 OCR 结果（21 行，含误识别） | 能不能从脏文本里还原出正确的一段话 |
| `no-text/` | 空转写 | 没有信息时是否在本地报错，不去问模型 |

### m0-mac-duo

来源：M0 验证用的那条视频号内容（7.48 秒、1080x2344、5 张截屏），`tesseract -l chi_sim+eng --psm 3` 的真实输出，逐行原样保留，没有手工修正。这条片子是一张**文字卡片**——内容全在画面上，没有旁白，正是选 OCR 那条路的理由。

合格的输出要满足：

- **一句话概要**说清是「把 iPhone Duo 的折叠屏透视效果移植到 Mac 的开源工具」；
- 保住这几个事实：项目名 `Mac-Duo`、作者 `Makito`、`15999 元`、`GitHub`、`Apache2.0`、运行在 macOS 菜单栏、实时处理画面；
- **不要**把 OCR 的错字当内容抄进去：`折玛屏`/`折私屏`/`折县手机` 都是「折叠屏」，`了人 GitHub`/`ard GitHub`/`a GitHub` 都是「已上传 GitHub」，`RT SHSM`/`KMS HSM`/`34)`/`Aim, ia` 是噪声，直接丢掉；
- **不要**发明来源里没有的东西：下载量、星标数、发布日期、价格的换算、作者身份。

常见的失败：把 `Apache20` 写成 `Apache 2.0` 之外的协议；把 `15999 元` 说成「售价 15999 元的软件」（原文是被移植的那个**视觉效果**值 15999 元，指的是 iPhone Duo 那台机器）——这一条最能区分「读懂了」和「顺着字面编」。

### no-text

空文件，也没有截图。合格的结果是**不加 `--dry-run` 运行时在本地报错**：输出 `nothing to summarize: no text was extracted and no stills exist`，以非零状态退出，不发出模型请求，也不写 `summary.md`。

`--dry-run` 仍能构造这份请求，只用来检查格式。不加 `--dry-run` 的检查结果记在当次 PR 说明中，不填「历次运行」。

## 历次运行

| 日期 | 运行类型 | 模型 / effort | 样本 | 结论 |
|------|----------|---------------|------|------|
| 2026-09-11 | `dry-run` | 未记录 | M0 本机视频（7.48 秒） | M3 阶段仅检查请求体，不适用评分标准 |
| 2026-12-27 | `dry-run` | `claude-opus-5` / `medium` | `m0-mac-duo` | 仅用文字构造请求，未调用模型，不适用评分标准 |
| 2026-12-27 | `dry-run` | `claude-opus-5` / `medium` | `no-text` | 仅用文字构造请求（空文本提示），未调用模型，不适用评分标准 |
| 2026-12-28 | `genuine` | `claude-opus-5` / `medium` | `m0-mac-duo` | **不合格，差一项**：一句话概要没有写出 `iPhone Duo`（内容要点里有）。其余事实都保住了，没有抄入错字，没有编造，也没有把 15999 元说成软件售价。请求由 `wx-dlh summarize` 构造，经 Claude Code CLI 发出，未经过 `post_messages` 的 HTTP 调用。未核对 CLI 是否在请求中附加了其他内容 |
