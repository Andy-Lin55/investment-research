# 日报独立调度与发送核对

生产入口为 Daily Pipeline 的 workflow_dispatch，必填 report_date，使用北京时间的 YYYY-MM-DD。补跑时填写原日报日期。preview_only=true 生成预览，预览仍会查询及按现有逻辑写入 Notion 事件。

## 启用顺序

1. 将待发布分支跑一次预览。确认日期、生成结果、五个业务 job 和发送跳过日志。
2. 创建独立 Git 分支 daily-briefing-delivery。将私有 GitHub App 仅安装到本仓库，授予 Actions 读写和 Contents 读取权限，关闭 webhook。工作流自身使用 GitHub 提供的短期令牌。设置独立随机仓库密钥 BRIEFING_RECIPIENT_KEY，用来生成可重复核对的收件人标识。发送记录仅保留日期、运行编号、状态与不含地址的收件人标识。
3. 在 VPS 上用 `--dry-run` 确认读到运行列表和状态分支。再用 `--preview --ref codex/reliable-daily-briefing` 验证该凭据可以触发 GitHub。正式切换前确认原有日报没有排队或运行，登记切换当天已发的日报。
4. 合并后启用独立时钟。原生 GitHub schedule 入口随该版本去除。
5. 连续五个工作日记录调度时间、GitHub 开始时间、SMTP 接收时间及重复发送次数。Google API 及 SMTP 实际故障仍可能影响送达。

## 独立主机

使用 Python 3.11 或更新版本、requests 和系统 OpenSSL。把 `scripts/daily_briefing_dispatch.py` 与 `scheduler/briefing_delivery.py` 安装到 `/opt/investment-daily` 的相应目录。把 GitHub App 私钥保存到 `/etc/investment-daily/github-app.pem`，把 `client_id` 和 `installation_id` 保存到同目录的 `github-app.json`。两份文件均由 root 所有，权限为 0600。将 `deploy/daily-briefing` 下两个 systemd 文件装入 `/etc/systemd/system`。systemd 将凭据交给专用进程，并串行执行检查。

调度器每次检查时向 GitHub 申请新的安装令牌。安装令牌有效期约一小时，私钥在 GitHub 撤销前持续有效。更换私钥时，先用新私钥验证状态读取和工作流触发，再撤销旧私钥。

定时器使用北京时间，周一至周五 04:53 发起，05:00 到 09:30 每隔 15 分钟检查。已开始、已发送和发送结果待核对的日报会按记录处理。07:30 后可补触发一次。08:45 起，脚本把未提交状态作为失败写入 systemd 日志，09:30 记录未达到目标。接入既有告警通道时可订阅 `investment-daily.service` 的失败。SMTP 接收代表邮件服务器已接受提交，收件箱送达需查收件端。

完成预览和正式切换的检查后，用 `systemctl enable --now investment-daily.timer` 启用。使用 `systemctl list-timers investment-daily.timer` 和 `journalctl -u investment-daily.service` 核对触发和结果。

## 补跑与核对

可以在 Actions 选择 Run workflow，传入日报日期。同一天已确认发送则跳过。明确拒收的地址允许补发。SMTP 传输异常或发送记录写入失败时，保留 sending 状态。用日报日期、运行编号和尝试号定位 Message-ID，核对原 run 的日志及发件服务器记录后，以当前文件 SHA 为条件登记每个收件人的 accepted 或 rejected。确认所有地址均接受后将全局状态标为 accepted；确认某些地址没有接收时标为 retryable。暂时查不到交付证据时保留 sending。已处于 sending 的记录不得由超时直接释放。

跨午夜补跑包括原日报窗口内已记录的事件，以及原日报日期发布后晚入库的同日报日事件。
