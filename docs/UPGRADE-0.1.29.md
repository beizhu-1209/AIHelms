# 升级到 0.1.29（LLM 调用日志拆表）

本文介绍如何将 AIHelms 升级到 0.1.29 版本。0.1.29 变更了 LLM 调用日志的表结构，您在更新镜像后，数据库的表结构不会自动变更。这意味着日志、AI 效能、Dashboard 相关功能无法使用。您必须手动执行一次拆表脚本，完成表结构变更后才能正常使用。

## 适用场景

本文所述操作适用于以下场景：

- **场景 1：在当前服务器上升级。**
  该场景下，您需要执行步骤一 ~ 步骤五。
- **场景 2：迁移到新服务器的同时升级。**
  该场景下，您需要先按 [INTERNAL.md 服务器迁移](./INTERNAL.md#服务器迁移) 完成 `.env`、`data/` 的复制和数据库导入，再执行步骤四和步骤五。

  **说明**：如果旧服务器的数据库已经执行过拆表，`import` 会原样带入两张表，此时跳过步骤四，直接执行步骤五。

## 背景信息

### 表结构变更说明

0.1.29 将原本的一张 LLM 调用日志表拆分为两张：

| 表 | 存放内容 |
|------|---------|
| `aihelms.llm_call_logs` | 调用信息：时间、用户、Key、模型、Token、成本、时延、状态、客户端 |
| `aihelms.llm_call_contents` | 调用内容：请求和返回的对话正文 |

拆表脚本将原表改名为 `llm_call_contents`，另建一张 `llm_call_logs` 存放调用信息。对话正文不发生移动，因此不占用额外磁盘空间。

### 停机时长参考

拆表默认不迁移历史日志的来源 IP，新日志仍会记录来源 IP。实测 45 万条日志（13 GB）在 NVMe SSD 上，默认模式全程约 15 秒；迁移历史来源 IP 时全程约 1 分钟。迁移历史 IP 需要读取每条历史日志的原始信息，耗时约为默认模式的 10 倍。

拆表脚本在执行前会打印本机的实际数据量和预估耗时，请以该值为准安排停机窗口。执行过程中脚本会按实际进度刷新剩余时间。

停机期间管理后台和用户端无法访问。LiteLLM 容器不受影响，AI 调用不中断。

## 前提条件

- 磁盘可用空间满足步骤一的检查结果。
- 已完成步骤二的数据库备份。

## 注意事项

- 为防止升级失败导致数据丢失，请务必在执行步骤四前完成数据库备份。
- 拆表脚本执行期间请勿重启容器。如果中断，重新执行步骤四会从中断处继续。

## 操作步骤

### 步骤一：检查磁盘空间

拆表需要为调用信息和索引预留空间，所需空间与日志条数相关。

1. 登录服务器，进入部署目录。

2. 运行以下命令，查看所需空间：

   ```bash
   docker compose exec -T db psql -U aihelms -d aihelms -c "
   SELECT count(*) AS 日志条数, pg_size_pretty(count(*) * 1200) AS 需预留
   FROM aihelms.llm_call_logs;"
   ```

3. 运行以下命令，查看当前可用空间：

   ```bash
   df -h /
   ```

   `Avail` 字段的值需大于上一步的「需预留」。空间不足时，请清理后再继续。

### 步骤二：备份数据库

1. 运行以下命令导出数据库：

   ```bash
   bash docker/db/server-migrate.sh export ./backup
   ```

2. 确认 `backup/` 目录下已生成 `aihelms-db-<时间>.tar` 文件。

   **注意**：该文件是升级失败后恢复数据的唯一依据，请确认生成成功后再执行后续步骤。

3. 启动服务：

   ```bash
   docker compose up -d
   ```   

### 步骤三：更新镜像

1. 拉取代码：

   ```bash
   cd AIHelms && git pull
   ```

2. 修改 `.env` 文件，将 `AIHELMS_VERSION` 改为 `0.1.29`。

3. 拉取镜像：

   ```bash
   docker compose pull aihelms
   ```

   **注意**：此时不要执行 `docker compose up -d`。请直接进入步骤四，由拆表脚本负责停止和启动服务。

### 步骤四：执行拆表

1. 停止 aihelms 容器：

   ```bash
   docker compose stop aihelms
   ```

2. 运行以下命令：

   ```bash
   bash docker/db/split-llm-logs.sh
   ```

   如需保留历史日志的来源 IP，改为运行：

   ```bash
   bash docker/db/split-llm-logs.sh --with-ip
   ```

   **注意**：脚本中断后重新执行时，请使用与首次执行相同的命令；参数不一致时脚本会停止并提示正确命令。

3. 脚本打印本机数据量和预估耗时后会等待确认，输入 `y` 回车继续。

4. 脚本自动变更表结构、搬迁调用信息、重建索引，完成后自动启动全部服务。

   执行成功时，脚本最后输出「拆表完成」。

   **说明**：如果脚本提示「已完成拆表」，表示该环境此前已执行过，无需重复执行。运行 `docker compose up -d` 启动服务，然后进入步骤五。

   **说明**：如果耗时明显超过预估值，运行以下命令查看数据库当前执行的语句。只要有处于 `active` 状态的语句，即表示仍在正常执行，继续等待即可。

   ```bash
   docker compose exec -T db psql -U aihelms -d aihelms -c "
   SELECT query, state, now() - query_start AS 已耗时
   FROM pg_stat_activity WHERE datname = 'aihelms' AND state = 'active';"
   ```

### 步骤五：验证

1. 运行以下命令，核对两张表的行数：

   ```bash
   docker compose exec -T db psql -U aihelms -d aihelms -c "
   SELECT (SELECT count(*) FROM aihelms.llm_call_logs) AS 调用信息,
          (SELECT count(*) FROM aihelms.llm_call_contents) AS 调用内容;"
   ```

   两个数字应当一致。

2. 运行以下命令，确认服务状态和日志：

   ```bash
   docker compose ps
   docker compose logs --tail 50 aihelms
   ```

   所有服务的 `STATUS` 应为 `Up`，日志中无 `ERROR`。

3. 登录管理后台，依次检查：

   - 资源审计 → 用量日志 → LLM 调用：列表正常显示，可以翻页。
   - 点开任意一条日志的详情：请求内容和返回内容正常显示。
   - AI 效能、Dashboard：调用次数和成本与升级前一致。

## 升级失败的处理

### 拆表脚本执行失败

重新执行步骤四，脚本会从中断处继续搬迁，已完成的部分不会重复处理，**不需要恢复备份**。

### 拆表成功，但 0.1.29 存在其他问题

需要恢复备份并退回旧版本。

1. 停止服务：

   ```bash
   docker compose stop nginx aihelms litellm
   ```

2. 恢复备份：

   ```bash
   bash docker/db/server-migrate.sh import backup/aihelms-db-<时间>.tar
   ```

3. 修改 `.env` 文件，将 `AIHELMS_VERSION` 改回升级前的版本号。

4. 启动服务：

   ```bash
   docker compose pull aihelms
   docker compose up -d
   ```

   **注意**：此操作会丢失升级后产生的数据，包括这段时间的调用日志和配置修改。

## 后续操作

升级完成并确认无误后，运行以下命令释放备份库占用的空间：

```bash
bash docker/db/server-migrate.sh cleanup
```
