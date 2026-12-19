# 参与贡献 / Contributing

## 中文

欢迎提交议题和合并请求。动手前请先读 [AGENTS.md](AGENTS.md) 里「在本仓协作」一节，要点：

- 一个议题一件事，只改请求范围内的东西；先找本仓、ERPNext / Frappe 官方自带和成熟开源做法，最后才自写。
- **零私有词**：文件、截图、样例和提交说明里不得出现任何真实企业的名称、人员、内部地址、账号或凭据；
  样例只用虚构公司（如 `examples/qingyu-trading/`）。
- 改了任何受跟踪文件，运行 `python3 scripts/update_checksums.py` 重新生成 `install/CHECKSUMS.sha256`
  并一起提交；只跑受影响的测试，命令见 [README 维护者核验](README.md#维护者核验)。
- 安全问题不要开公开议题，走 [SECURITY.md](SECURITY.md) 里的私下报告渠道。

### 贡献的授权条款

提交合并请求，即表示你同意以下条款（本仓不使用单独签署的贡献者协议机器人）：

1. 你有权提交这些内容：它们是你自己写的，或者你有权按下面的条款授权；第三方代码须保留原许可和版权声明，并在
   [NOTICE](NOTICE) 里登记。
2. 你的贡献按它所在目录的许可授权给所有人（见 [LICENSE](LICENSE)：主体为 AGPL-3.0-or-later，
   `install/`、`plugins/bizhub-core/`、`examples/` 等为 MIT）。
3. 你同时授予本仓维护者一项永久、全球、免费、不可撤销、非独占的许可，允许维护者以 AGPL 之外的条款
   （包括[商业授权](COMMERCIAL.md)）使用、修改、再授权和分发你的贡献。
4. 你保留自己贡献的著作权；上述授权不要求你提供任何担保或支持。

如果你不同意第 3 条，请在合并请求里写明，维护者不会合并该贡献。

## English

Issues and pull requests are welcome. Read the "在本仓协作" section of [AGENTS.md](AGENTS.md)
first: one issue per change, reuse before writing new code, no real company or personal data
anywhere (samples use fictional companies only), and regenerate `install/CHECKSUMS.sha256` with
`python3 scripts/update_checksums.py` whenever a tracked file changes. Report security problems
privately as described in [SECURITY.md](SECURITY.md).

### License terms for contributions

By submitting a pull request you agree that (no separate CLA bot is used):

1. You have the right to submit the contribution; third-party code keeps its original license
   and copyright notice and is listed in [NOTICE](NOTICE).
2. Your contribution is licensed to everyone under the license of the directory it lands in
   (see [LICENSE](LICENSE): AGPL-3.0-or-later for the main body, MIT for `install/`,
   `plugins/bizhub-core/`, `examples/` and the other listed paths).
3. You also grant the maintainer of this repository a perpetual, worldwide, royalty-free,
   irrevocable, non-exclusive license to use, modify, sublicense and distribute your
   contribution under terms other than the AGPL, including the [commercial license](COMMERCIAL.md).
4. You keep the copyright in your contribution and give no warranty or support obligation.

If you do not agree to item 3, say so in the pull request and it will not be merged.
