# 参与贡献

**简体中文** · [English](#contributing)

谢谢你愿意帮忙。这是个人维护的项目，回复可能较慢。

> 仓库目前只允许协作者发 issue、评论和 PR，外部用户暂时不能提交。限制到 2027-04-22 自动解除，也可能提前。

## 先看边界

只处理用户本人微信里已能正常播放的内容。下面这些不接受，写好了也不会合并：

- 破解付费或受限内容。
- 批量抓取他人账号。
- 再分发下载的媒体。
- 读取聊天内容、账号资料或登录凭据。

## 报告问题

用 issue 模板，写明系统、微信版本、用的方案和复现步骤。**issue 是公开的，** 不要贴 `decode_key`、视频链接、`captures/` 里的文件、二维码、聊天截图或好友名字。安全问题请按 [SECURITY.md](SECURITY.md) 私下报告。

微信更新后失效时，请写明更新前后的版本号，这类报告最有用。

## 提交代码

1. 改动较大时先开 issue 说明想法，确认方向后再写。
2. 从 `main` 新建分支。

   ```bash
   git clone https://github.com/amyteq/at_wxclip
   cd at_wxclip
   make setup
   ```

3. 写代码。规则见 [AGENTS.md](AGENTS.md)，目录职责见[目录说明](docs/directory-guide.md)。代码、标识符和提交说明用英文，文档用简体中文。测试只用合成数据。
4. 提交前运行 `make lint test`，必须通过。CI 只能由维护者手动运行。
5. 开 PR，按模板写明改了什么、怎么验证。改了用法就同时改文档。

改 `README.md` 时一起改 `i18n/README.en.md`。改 `docs/install/` 里的指南时一起改同名的 `.en.md`，测试会核对两份的步骤是否一致。

---

# Contributing

Thank you for helping. One person maintains this project, so replies may be slow.

> The repository currently accepts issues, comments and pull requests from collaborators only. The limit ends on 2027-04-22 at the latest.

**Scope.** Only content that already plays normally in the user's own WeChat. Changes that break paid or restricted content, bulk scrape other people's accounts, redistribute media, or read chats, account data or credentials will not be merged.

**Reporting a problem.** Use an issue template and include your system, WeChat version, setup and steps to reproduce. **Issues are public**: do not paste a `decode_key`, video links, files from `captures/`, QR codes, chat screenshots or friends' names. Report security problems privately as described in [SECURITY.md](SECURITY.md#security-policy). If a WeChat update broke something, give the version numbers before and after.

**Submitting code.** Open an issue first for larger changes. Branch from `main`, run `make setup`, and follow [AGENTS.md](AGENTS.md). Code, identifiers and commit messages are in English and documents are in Simplified Chinese. Tests use synthetic data only. `make lint test` must pass before you open a pull request, because CI runs only when a maintainer starts it. If you change `README.md` or a guide in `docs/install/`, change its English version too. A test compares the steps of the guides.
