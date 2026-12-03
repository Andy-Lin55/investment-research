# 日报独立调度与发送核对

生产入口为 Daily Pipeline 的 workflow_dispatch，必填 report_date，使用北京时间的 YYYY-MM-DD。补跑时填写原日报日期。preview_only=true 生成预览，预览仍会查询及按现有逻辑写入 Notion 事件。

## 启用顺序

1. 将待发布分支跑一次预览。确认日期、生成结果、五个业务 job 和发送跳过日志。
2. 创建独立 Git 分支 daily-briefing-delivery，备妥一份仅限本仓库的 Actions 读写凭据，并在独立调度主机上存为 BRIEFING_STATE_TOKEN。工作流自身使用 GitHub 提供的短期令牌。设置独立随机仓库密钥 BRIEFING_RECIPIENT_KEY，用来生成可重复核对的收件人标识。发送记录仅保留日期、运行编号、状态与不含地址的收件人标识。
3. 在独立主机用 --dry-run 确认读到运行列表和状态分支。用预览验证主机上的凭据可以触发 GitHub。正式切换前确认原有日报没有排队或运行，登记切换当天已发的日报。
4. 合并后启用独立时钟。原生 GitHub schedule 入口随该版本去除。
5. 连续五个工作日记录调度时间、GitHub 开始时间、SMTP 接收时间及重复发送次数。Google API 及 SMTP 实际故障仍可能影响送达。

## 独立主机

安装 Python 3.11 和 requests。设置 BRIEFING_STATE_TOKEN 后，在 UTC 时区执行下面的 cron。星期编号按 cron 规则。首次部署先加 --dry-run。

```cron
53 20 * * 0-4 /opt/investment-daily/poll
30,45 23 * * 0-4 /opt/investment-daily/poll
0,15,30,45 0 * * 1-5 /opt/investment-daily/poll
0,15,30 1 * * 1-5 /opt/investment-daily/poll
```

poll 是运维入口，使用文件锁串行执行同一主机的检查。它应从主机密钥配置加载 BRIEFING_STATE_TOKEN，调用 `python3 scripts/daily_briefing_dispatch.py`，并把非零退出转发给既有告警通道。脚本在 08:45 汇报未发送状态，09:30 标记未达到目标。SMTP 接收代表邮件服务器已接受提交，收件箱送达需查收件端。

## 补跑与核对

可以在 Actions 选择 Run workflow，传入日报日期。同一天已确认发送则跳过。明确拒收的地址允许补发。SMTP 传输异常或发送记录写入失败时，保留 sending 状态。用日报日期、运行编号和尝试号定位 Message-ID，核对原 run 的日志及发件服务器记录后，以当前文件 SHA 为条件登记每个收件人的 accepted 或 rejected。确认所有地址均接受后将全局状态标为 accepted；确认某些地址没有接收时标为 retryable。暂时查不到交付证据时保留 sending。已处于 sending 的记录不得由超时直接释放。

跨午夜补跑包括原日报窗口内已记录的事件，以及原日报日期发布后晚入库的同日报日事件。
