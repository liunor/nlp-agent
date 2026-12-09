# Sandbox Phase 5 extension boundary

Phase 5 is deliberately opt-in. The Phase 3 gVisor `runsc` backend remains the
default and the only backend enabled by the production examples.

## Runtime adapters

- `KataRuntimeAdapter` uses the same hardened Docker command contract with
  `kata-qemu` and an immutable image digest.
- `FirecrackerRuntimeAdapter` exposes pinned guest inputs and a jailer launch
  command, but guest-agent lifecycle operations fail closed until a Linux
  deployment provides the integration and its security tests.
- `runtime_factory.create_runtime_adapter()` selects a backend explicitly;
  unknown backends are rejected. The Kubernetes option requires
  `NLP_AGENT_SANDBOX_KUBERNETES_CLIENT_FACTORY` in the isolated Manager
  environment. The value is a `module:function` factory that returns an
  implementation of `KubernetesRuntimeClient`; it is loaded only by the
  Manager and fails closed when absent or incomplete.

The test and production publish workflows build the `sandbox-runtime` image,
promote its manifest digest alongside the application image, pull that exact
digest on the deployment host, and start `nova-sandbox-manager` with the
Docker socket. The deployment `.env` must set
`NLP_AGENT_SANDBOX_DOCKER_IMAGE_DIGEST` to the promoted runtime digest.
The Linux validation workflow records stage P50/P95 measurements and, on the
dedicated sandbox branch, commits the measured compatibility row back to
`configs/sandbox_preload_matrix.json`.

## Multi-node scheduling

`SandboxNodeScheduler` filters labels, taints, and available slots before
choosing a deterministic least-loaded node. `KubernetesRuntimeManifest`
produces a reviewable non-root Pod manifest with no service-account token and
all Linux capabilities dropped. Kubernetes API ownership remains with the
isolated Manager when a cluster deployment is introduced.

## Project Storage

Persistent project code is not enabled by default. `DisabledProjectStorage`
is the configured implementation unless the product explicitly sets both
`NLP_AGENT_SANDBOX_PROJECT_STORAGE_ENABLED=true` and a storage root. The local
opt-in implementation validates project-relative paths, rejects symlinks, and
writes files atomically.

## Runtime snapshots

Snapshots remain disabled by default. `RuntimeSnapshotPolicy` requires an
explicit enablement flag, a recognized backend, clean runtime state, and
entropy re-seeding. No snapshot command is issued until the backend-specific
guest lifecycle and restore tests satisfy that gate.
# 课堂按次运行（灰度）

先在测试环境执行 `alembic upgrade head`，构建包含 `classroom_files.py` 的课堂镜像，并将 Web 与 Sandbox Manager 配置为同一新镜像版本、数据库和 Redis。运行时镜像使用已构建的不可变 digest，宿主机需要 Linux Docker、gVisor `runsc` 及共享主机预算锁。Web 和 Manager 共享产物存储卷，预览沿用现有产物域名配置。

- `NLP_AGENT_SANDBOX_CLASSROOM_TASKS_ENABLED=true` 开启灰度。默认关闭。
- `NLP_AGENT_SANDBOX_CLASSROOM_QUEUE_LIMIT` 默认 40，`NLP_AGENT_SANDBOX_CLASSROOM_MAX_WAIT_S` 默认 60 秒，`NLP_AGENT_SANDBOX_CLASSROOM_WARM_TARGET` 默认 1。
- `NLP_AGENT_SANDBOX_CLASSROOM_HEAVY_SCRIPT_HASHES` 接收逗号分隔的课件脚本 SHA-256。基础脚本执行限时 15 秒，匹配的重型脚本限时 30 秒，每个部署同时最多执行一个重型任务。首版两类脚本共用容器规格。
- 输入最多 16 个文件且合计 1 MiB，脚本从 `inputs/文件名` 读取快照。产物写入 `artifacts/`，最多 16 个文件且合计 1 MiB。产物保存会重新检查权限与配额。

回退时保持任务功能开启并设置 `NLP_AGENT_SANDBOX_CLASSROOM_DRAIN_ONLY=true`。Web 停止接收新任务，Manager 继续处理已提交任务和清理，已保存任务仍可查询。确认队列清空、容器回收后关闭功能开关。保留数据库迁移以保留任务记录。

Scratch 在主机预算锁内创建带期限的 Docker 容器预约，退出锁后再启动。已创建、运行和等待清理的 Scratch 容器均计入容量，Manager 对账会回收超期预约。

容量验收使用 `tests/load/classroom_sandbox.py`。在已准备好测试账号的目标环境执行 `uv run python tests/load/classroom_sandbox.py --base-url <测试站> --profile <账号配置.json> --users 40 --waves 2`。可重复传入 `--script` 混合不同课件。报告中的开始和首输出是客户端观察时间，包含轮询延迟。容量结论需要结合宿主机指标和同期网站延迟。

脚本在负载前和负载中采样首页与会话列表 HTTP 延迟，分别输出 P50、P95 和错误数。在 Docker CLI 连接同一测试主机时，加上 `--docker-namespace <测试命名空间>` 可同时记录浏览前后和负载后的容器数。浏览阶段模拟面板的配置请求；浏览器的零 Lease 行为由前端回归覆盖。
