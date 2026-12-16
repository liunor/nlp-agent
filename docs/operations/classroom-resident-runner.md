# 课堂常驻 Runner：Linux 接入与权限交接

## 当前行为

Web 中的课堂 Worker 对指定试点工作区接收代码任务，经 HTTPS 向独立常驻 Runner 申请槽位。每个任务使用新的 Python 进程、用户/挂载/进程/网络 namespace、独立 cgroup 和文件目录。执行结束后回收进程与目录，不保留变量。

Runner 实例数、槽位数和总资源预算目前由配置固定。Worker 按可用槽位及 CPU、内存、PID 预算调度；这不是按在线人数自动启动 Runner。旧 Sandbox Manager 的容器池预热逻辑没有迁移到此执行链路。

## 私有挂载交接

NsJail 在建立任务文件挂载前已经切换至任务 UID，因此不能直接穿过 launcher 所有的 `0700` 槽位目录。不能以给槽位增加其他用户搜索权限来解决。

1. 槽位根目录始终保持 launcher 所有、`0700`、独立且有容量限制的 tmpfs。仅内部本次任务工作目录交给对应任务 UID。
2. 父进程先把受信 Gate 放入任务 cgroup，再发送放行字节。
3. Gate 创建自己的 mount namespace，将挂载传播递归设为 private，再将工作目录 bind 到 `/tmp` 下随机的交接目录。其他 Runner 进程只看见一个空的 launcher 私有目录，不能看见这个 bind mount。
4. NsJail 从这个绝对别名挂载本次代码、只读输入和独立输出/tmp/shm。整个工作目录、配置、令牌和交接别名都不进入学生根文件系统；不额外传递文件描述符。
5. 确认整个任务 cgroup 已停止后删除临时目录并归还槽位。清理失败继续沿用原有隔离停用规则。

## 节点必要条件

独立 Linux 执行节点需要 cgroup v2 的 CPU、memory、pids 控制器，受信的只读 rootfs、NsJail 二进制和 seccomp 文件，以及每槽位独立 UID/tmpfs。不要给 Web 挂 Docker socket。

容器外层策略必须允许受信 launcher 创建 namespace、受限挂载并完成 `pivot_root`。Docker 默认 seccomp 模板可能不含 `pivot_root`；测试节点采用保留默认拒绝行为的专用模板，仅新增带 `CAP_SYS_ADMIN` 条件的该调用。不得用关闭 seccomp 替代。学生进程仍由 NsJail 的 `python-base.policy` 限制，并丢弃 capabilities。

AppArmor 另需允许受信 NsJail 的用户 namespace、挂载、pivot，以及 libnl 初始化隔离网络所需的 `network netlink raw`。这些是节点策略权限，需要独立审核；不能改成学生网络可用。当前基础 rootfs 仅含标准库，不能据此声称已支持科学计算依赖。

## Web 试点配置

所有连接字段必须同时配置，密钥从私有文件读取：

```dotenv
NLP_AGENT_CLASSROOM_RUNNER_URL=https://<受信的控制入口>
NLP_AGENT_CLASSROOM_RUNNER_ID=<与 Runner 一致>
NLP_AGENT_CLASSROOM_RUNNER_EPOCH=<与 Runner 一致>
NLP_AGENT_CLASSROOM_RUNNER_WORKSPACE_ID=<试点工作区 UUID>
NLP_AGENT_CLASSROOM_RUNNER_TOKEN_FILE=/app/.data/classroom-runner-control/token
NLP_AGENT_CLASSROOM_PROFILE=python-base
NLP_AGENT_CLASSROOM_SLOTS=2
NLP_AGENT_CLASSROOM_CPU_MILLI=1000
NLP_AGENT_CLASSROOM_MEMORY_MIB=512
NLP_AGENT_CLASSROOM_PIDS=64
NLP_AGENT_CLASSROOM_DRAIN=false
```

示例预算可同时容纳两个基础任务；还须在节点上独立设置硬限制。执行端口应限制在内部网络，HTTPS 控制入口必须有源地址访问限制、TLS 校验和每请求 Bearer 认证。令牌目录 `0700`、文件 `0600`；不要将令牌放入文档、镜像或日志。当前工作区限制不支持用 `*` 开启所有工作区。

部署前保存现有环境、Web 镜像引用和节点配置；保持现有认证设置，仅重建目标环境的 Web。若 Compose 还有专用 environment override，后续部署和回退必须同时处理该 override，避免它覆盖环境文件。回退时先停止接收并等待任务/结果确认，再恢复原环境文件，将 override 中五个 Runner 连接字段置空，重建同一 Web；随后停用专用 Runner。保留任务 journal，不能删除未确认结果来解除 quarantine。

## 2026-12-15 测试节点记录

修复前，真实 NsJail 连 `print(5)` 都在挂载 `main.py` 时失败。修复镜像摘要为 `sha256:dd2b5449072592e62899d9358f7e4a67cb3e29ef5770da2312420b3741063cc1`。

已在真实 NsJail/AppArmor/cgroup 下验证：输入与产物、没有额外继承 FD、15 秒超时、256 MiB 任务内存上限、输出截断、双任务文件与网络隔离、运行中取消，以及挂载交接失败时 namespace 不传播、目录无残留。

测试站通过真实 HTTPS 和两个临时学生账号验证：试点模式启用、任务完成并确认清理、输入与产物入库、跨账号任务读取 `404`、双用户任务同时运行、取消成功。一次简单脚本提交至完成约 1.15 秒，仅为单次观测，不是延迟承诺或课堂容量验收。临时账号已删除，同一个 Runner 容器持续复用，结束时任务 cgroup 为空、无未确认结果；正式站容器未替换。

仅启用了独立试点工作区和两个槽位，没有给原课堂全部切换执行器，也没有实现自动扩缩容。

双 Runner 配置：保留原主 Runner 五个连接字段，再设置 `NLP_AGENT_CLASSROOM_ADDITIONAL_RUNNERS_FILE`，指向 Web 可读的私有 JSON 文件（建议 0600）。文件内容为额外连接数组，每项恰好包含 `url`、`runner_id`、`runner_epoch`、`token_file`；URL 必须是 TLS 控制入口，令牌仍从文件读取。Runner ID 必须唯一。每个 Runner 沿用现有槽位与逻辑资源预算，执行节点必须另外设置覆盖所有 Runner 的硬 CPU/内存总预算。四个基础槽位在最坏情况下需要覆盖 4×256 MiB 任务内存及启动器/临时文件开销，不能将轻量脚本的低占用当成满配内存保证。

Runner 池将排队任务分配给不同身份的 Worker；现有数据库队列锁、claim_epoch、Runner 代际、取消和结果 ACK 逻辑保持生效。健康的 Runner 可继续接单，失联 Runner 的任务只能由原身份恢复和确认，不能冒充已经清理。队列上限调整为 64，仍有 60 秒等待期限；队列扩大不代表吞吐提高。
