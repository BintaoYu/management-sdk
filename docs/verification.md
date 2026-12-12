# SDK 验证

当前源码为 0.9.0，使用 `apps-management/1` 管理协议。SDK 默认使用 TCP，也可选择 UDP。使用方法见[客户端说明](usage.md)。

0.9.0 在隔离的 Linux Python 3.12 环境构建并安装 wheel 后通过 54 项协议单测，覆盖 TCP、UDP 的单次迁移请求、实例创建、共享队列切换和删除请求。回环夹具验证请求路径与响应，真实容器迁移使用 Runtime 管理接口。未上传包索引。

| 项目 | 0.6.0 历史验证结果（2026-11-23） |
| --- | --- |
| 独立分发 | Linux / Python 3.12 在仓库外的虚拟环境构建、安装并导入 `management_sdk-0.6.0-py3-none-any.whl`。wheel 未上传包索引 |
| wheel SHA-256 | `241708715c250c768e8afdc659cc87bfcf8fc96a07989bd8e89495f3eebc4537` |
| 协议测试 | 安装 wheel 后，TCP 和 UDP 各 25 项通过。覆盖运行身份绑定、响应请求 ID、请求限长、超时与未知结果 |
| TCP 单 Runtime | 安装后的 SDK 经 Apps 完成 Data 驱动替换、Event/Data 批量断开与恢复。三次修订均读回，Python Worker 状态和进程身份保持，清理后确认进程释放 |
| UDP 双 Runtime | 安装后的 SDK 经 Apps 完成五批拓扑事务，覆盖 Event/WITH 路由切换、扇出、安装回执丢失后的撤销、提交后继续及远端组移除与重建。核对 Worker 出生身份、执行状态、业务读回及清理 |
| 已安装 Apps 只读验证 | TCP 和 UDP 均读取会话与类型目录，并在所选 Runtime 无运行应用时收到 `MG_NO_CURRENT` |

单端与双端事务回归使用隔离的 mount、IPC 和 network namespace、匹配的 Runtime/原生 SDK、真实生成节点和模拟 OCI/cgroup。Windows 和物理设备未在本轮运行。
