# 2026-10-19 冻结调用报价：本地开发记录

## 基线与范围

核实 Project 位于 /Users/mikawang/Projects/InsightBot-signal-desk。
原分支 codex/signal-desk，HEAD b03a8104d470c01b67754c38f0c9ec26b345104b，初始工作树干净。
旧文档的路径与历史验收不作为当前部署证据。

依据 METHODOLOGY §9.3 的 P1“配方估算不等于实际冻结调用上界”，本轮先修复报价口径。
原仓库 .git 只读，创建分支返回 Operation not permitted；未申请扩权。
使用原仓库本地复制的 /tmp/signal-desk-frozen-quote-20261019，在
codex/signal-desk-frozen-quote 分支实现。未读取运行实例状态或凭据，未调用外部服务。

## 改动与验收

preflight 使用 authorization.call_limits 与 costcontrol.estimate，与 grant 批准预览共用正文、评论需求。
返回逐端点调用次数、单价及金额；不再按模式配方加入 JustOneAPI 搜索费用。
明确金额只计成功调用变动费用、未扣缓存、未计模型/席位/人工成本，且不授予权限。
新增回归覆盖自定义正文、评论额度、零额度、授权预览一致性与派生体检不改变缓存身份。

执行命令（隔离副本 cwd，使用 Project 现有 Python）：

    PYTHONPATH=. /Users/mikawang/Projects/InsightBot-signal-desk/.venv-signal-desk/bin/python -m pytest -q tests/signal_desk --ignore=tests/signal_desk/test_web.py --ignore=tests/signal_desk/test_prototype_poc_http.py

结果：491 passed，6 条既有 feedparser 警告。
compileall insightbot scripts 与 git diff --check 通过。

原仓库基线完整测试：490 passed，2 failed，4 errors；六处均在 socket.bind 处被沙箱拒绝。
两个 HTTP 测试模块在实现后回归中整体排除，因此不称全量测试通过。未做浏览器验收。

## 未完成与下一步

本轮只关闭报价金额的有限子项。千瓜各能力次数明细及其月额度归属、价格版本冻结仍待补齐。
preflight 的 H/余量仍读规划环境，未统一为当前授权规则；不将其描述为有效执行许可。
下一切片优先统一实时契约输入，然后落实既定 H==0 调度准入及模式不足显式接受，
验收无额度、耗尽、旧计划、撤销与 H>0 不保证产出。
每日次数轴、主动通知、两期真实业务试读均未完成。
未 push、合并、部署、清理旧候选或修改运行实例。

## 原 Project 持久落地（同日续接）

父任务明确要求正常审批落地后，通过 require_escalated 的 git switch 成功创建
codex/signal-desk-frozen-quote，确认此前只读为沙箱边界，不是仓库损坏。
未修改文件权限、安全策略或原 codex/signal-desk 分支。

补丁已应用到 /Users/mikawang/Projects/InsightBot-signal-desk。
本目录重新执行上述回归：491 passed，6 条既有警告（8.68s）；
编译及 git diff --check 通过。补充独立数值断言：1 次正文 ¥0.15、
6 次正文 ¥0.90、2 次正文 + 4 次评论 ¥0.90，避免只比较两个共用函数而掩盖共同错误。
HTTP 两模块仍排除，未声称全量或浏览器验收通过。

### 独立审查

独立审查代理复核 build_plan → preflight、authorization.call_limits/preview、
costcontrol.estimate、缓存哈希及回归测试，未发现正常计划生成路径的阻塞缺陷。
build_plan 提供经过 _budget 校验的完整预算；缓存身份排除派生 preflight，已有真实缓存读取回归。

记录的边缘缺口：直接给 preflight 传缺失 budget 的不完整对象，报价为零但 H 仍回退模式预算；
budget=None 可触发 AttributeError。当前唯一生产调用点始终提供完整 budget，
本轮不扩展旧/非法输入处理；下一轮统一契约输入时应明确验证并拒绝或规范化这些对象。
