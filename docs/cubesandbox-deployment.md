# CubeSandbox 部署与集成指南

> ⚠️ **当前状态（2026-12-12）：本机未部署，已放弃。** 本文仅作参考保留。
>
> 放弃原因：官方镜像在私有 TCR（`cube-sandbox-int.tencentcloudcr.com`）本机无法拉取；
> 且 CubeSandbox 的 PVM / 裸金属路线要求 **x86_64 Linux + KVM**，本机是 Apple Silicon。
> 后续若在 x86_64 Linux 集群上再试，可直接按本文执行。
>
> `deploy/local/config.yaml` 已回退为 `deerflow.sandbox.local:LocalSandboxProvider`。

> 适用版本：CubeSandbox v0.9.x / my-agent-platform v1.x
> 更新日期：2026-12

本文档说明如何将 CubeSandbox（硬件隔离 MicroVM 沙箱）部署到 Kubernetes 集群，并接入 my-agent-platform 的 CubeSandboxProvider。

---

## 1. 架构对比

| 特性 | 当前 Provisioner + AioSandbox | CubeSandbox (目标) |
| --- | --- | --- |
| 隔离级别 | 容器命名空间 | 硬件级 MicroVM (KVM) |
| 冷启动 | 秒级 | < 60ms (内存快照) |
| 内存开销 | 100MB+/沙箱 | < 5MB/沙箱 |
| 并发密度 | 受限 | 数千/节点 |
| 镜像源 | Docker Hub / 私有 | 私有 TCR / 自建 |
| 存储 | 共享 PVC | Cubestor (分布式) |
| 网络 | CNI | CubeVS (eBPF) |
| 运维复杂度 | 低 | 中 (需 Operator) |

---

## 2. 前置条件

| 组件 | 要求 |
| --- | --- |
| Kubernetes | 1.24+ (推荐 1.28+) |
| Helm | 3.10+ |
| 节点架构 | x86_64 (PVM 与裸金属)；ARM64 仅裸金属 |
| 容器运行时 | containerd / CRI-O |
| 存储类 | 支持 RWX 的 CSI (Cubestor / JuiceFS / Longhorn) |
| 网络插件 | 支持 Multus / CNI (CubeVS 需要) |
| 磁盘 | `/data/cubelet` 必须 XFS，≥ 50GB (推荐 200GB+) |
| 权限 | 集群管理员 (安装 CRD / Operator) |

单节点开发环境：
- 节点需打标签：`cube.tencent.com/cube-control=true` `cube.tencent.com/cube-node=true`
- 单节点还需：`cube.tencent.com/allow-pvm-bootstrap=true`（走 PVM 路线时）

---

## 3. 镜像准备

### 3.1 默认使用私有 TCR

CubeSandbox 默认从私有 TCR 拉取镜像：

```
cube-sandbox-int.tencentcloudcr.com/cube-sandbox/<component>:v0.9.0
cube-sandbox-cn.tencentcloudcr.com/cube-sandbox/<component>:v0.9.0   # 中国大陆
```

需配置 `imagePullSecrets`，或预拉取到本地 registry。**这是本机放弃的直接原因。**

### 3.2 本地开发：自建镜像并推到本地 Registry

```bash
# 1. 启动本地 registry
docker run -d -p 5000:5000 --name local-registry --restart=always registry:2

# 2. 克隆 CubeSandbox 并构建
git clone --depth 1 https://github.com/TencentCloud/CubeSandbox.git
cd CubeSandbox/deploy/kubernetes/images
VERSION=v0.9.0 REGISTRY=localhost:5000/cube-sandbox ./build-cube-images.sh

# 3. 验证镜像
docker images | grep cube-sandbox
```

### 3.3 组件与基础镜像

| 组件 | 基础镜像 | 构建说明 |
| --- | --- | --- |
| cubelet | golang:1.22 + 源码编译 | 需 CGO / Rust 工具链 |
| cube-shim | rust:1.78 + 源码编译 | 需 clang + bpf2go |
| cube-node-init | alpine:3.20 | 简单脚本 |
| cube-wait-node-prep | alpine:3.20 | 简单脚本 |
| cube-pvm-host-bootstrap | ubuntu:22.04 | 内核模块安装 |

> ⚠️ 完整构建需完整 Go / Rust / C 工具链，**强烈建议使用官方预构建镜像**。

---

## 4. Helm 部署

### 4.1 单节点开发环境

```bash
helm install cubesandbox ./deploy/kubernetes/chart \\
  --namespace cubesandbox --create-namespace \\
  -f ./deploy/kubernetes/chart/values-single-node.yaml \\
  --set mysql.password=changeme \\
  --set mysql.rootPassword=changeme \\
  --set redis.password=changeme \\
  --set global.imageRegistry=localhost:5000 \\
  --set global.imagePrefix=cube-sandbox \\
  --timeout 10m
```

关键配置项（values-single-node.yaml）：

```yaml
placement:
  controlPlane:
    nodeSelector:
      cube.tencent.com/cube-control: "true"
    tolerations:
      - key: cube.tencent.com/control
        effect: NoSchedule
  compute:
    nodeSelector:
      cube.tencent.com/cube-node: "true"
```

### 4.2 生产环境关键配置

| 参数 | 说明 | 推荐值 |
| --- | --- | --- |
| `global.imageRegistry` | 镜像仓库地址 | 私有 Harbor / TCR |
| `global.imagePullSecrets` | 拉取凭据 | `[{"name": "tcr-secret"}]` |
| `mysql.password` | MySQL 密码 | **必改** |
| `redis.password` | Redis 密码 | **必改** |
| `replicas` | 副本数 | 3+ (HA) |
| `storageClass` | 存储类 | Cubestor / JuiceFS RWX |
| `cubestor.enabled` | 启用 Cubestor | true (生产) |

### 4.3 验证部署

```bash
kubectl wait --for=condition=Ready pod -l app.kubernetes.io/instance=cubesandbox \\
  -n cubesandbox --timeout=10m

kubectl get pods -n cubesandbox

kubectl port-forward -n cubesandbox svc/cube-master 8080:80 &
curl http://localhost:8080/healthz
```

---

## 5. my-agent-platform 集成

### 5.1 Provider 归属（重要）

`CubeSandboxProvider` 属于 **DeerFlow Gateway**，不属于 control-plane。
control-plane 只通过配置告诉 gateway 用哪个 provider，自己不跑沙箱。

### 5.2 配置 Provider（gateway 侧）

在 gateway 环境变量或 K8s Secret 中设置：

```bash
# 必需
CUBESANDBOX_API_KEY=your-api-key
CUBESANDBOX_ENDPOINT=https://cube-master.cubesandbox.svc.cluster.local

# 可选
CUBESANDBOX_TEMPLATE=default
CUBESANDBOX_IDLE_TIMEOUT=600
CUBESANDBOX_REPLICAS=3
CUBESANDBOX_OVERFLOW_POLICY=wait
```

### 5.3 切换沙箱提供者（gateway 的 config.yaml）

```yaml
sandbox:
  use: cubesandbox_provider:CubeSandboxProvider
  # 原配置
  # use: deerflow.sandbox.local:LocalSandboxProvider
  # 或
  # use: deerflow.community.aio_sandbox:AioSandboxProvider
```

**前提**：该 provider 必须已经在 gateway 镜像里（`deerflow/sandbox/cubesandbox_provider.py` 等）。
只改配置而不装 provider 会让 gateway 启动即失败。

### 5.4 重启与验证

```bash
# 本地 compose
docker compose restart deerflow-gateway

# K8s
kubectl rollout restart deployment/deerflow-gateway -n agent-platform
```

```bash
# 1. 就绪检查
curl http://localhost:8080/readyz

# 2. 建 Agent 并发布
curl -X POST http://localhost:8080/platform/v1/agents \\
  -H "Content-Type: application/json" \\
  -H "X-Platform-Tenant: test" -H "X-Platform-User: admin" \\
  -d '{"name":"test","system_prompt":"test","model":{"ref":"deepseek-chat"}}'
curl -X POST http://localhost:8080/platform/v1/agents/test/publish \\
  -H "X-Platform-Tenant: test" -H "X-Platform-User: admin"

# 3. 真实对话（会拉起沙箱）
curl -X POST http://localhost:8080/platform/v1/agents/test/chat \\
  -H "Content-Type: application/json" \\
  -H "X-Platform-Tenant: test" -H "X-Platform-User: admin" \\
  -d '{"message":"run: echo hello from cubesandbox"}'
```

---

## 6. 故障排查

### 6.1 镜像拉取失败

| 现象 | 原因 | 解决 |
| --- | --- | --- |
| `ErrImagePull` / `ImagePullBackOff` | 私有 TCR 无凭据 | 配置 `imagePullSecrets` 或预拉取到本地 registry |
| `EOF` / `connection refused` | 网络不通 | 检查防火墙 / 安全组，确保节点可访问 TCR |

### 6.2 Pod 启动失败

| 组件 | 常见原因 | 排查 |
| --- | --- | --- |
| cube-node-init | KVM 不可用 | 确认节点 `/dev/kvm` 存在，BIOS 开启虚拟化 |
| cubelet | 缺少内核模块 | `modprobe kvm kvm_intel`（或 `kvm_amd`） |
| cubestor | 存储类不支持 RWX | 确认 CSI 驱动支持 ReadWriteMany |
| cube-proxy | 端口冲突 | 检查 8080 / 8443 被占用 |

### 6.3 沙箱创建超时

```bash
kubectl logs -n cubesandbox -l app=cube-master -f
kubectl logs -n cubesandbox -l app=cubelet -f
kubectl exec -n cubesandbox ds/cubevs -- cubevs-cli network list
```

### 6.4 卸载卡在 Terminating（本机踩到过）

```bash
# 1. 跳过 hook 卸载（chart 的 pre-delete hook 依赖 namespace，ns 已删时会失败）
helm uninstall cubesandbox -n cubesandbox --no-hooks --wait=false

# 2. 删残留的集群级 RBAC
kubectl delete clusterrolebinding cube-cidr-cubesandbox-<suffix> --ignore-not-found
kubectl delete clusterrole cube-cidr-cubesandbox-<suffix> --ignore-not-found

# 3. 强删卡住的最终化器
kubectl get ns cubesandbox -o json \\
  | python3 -c "import json,sys; d=json.load(sys.stdin); d['spec']['finalizers']=[]; print(json.dumps(d))" \\
  | kubectl replace --raw /api/v1/namespaces/cubesandbox/finalize -f -

# 4. 如有卡住的 Pod
kubectl delete pod <name> -n cubesandbox --force --grace-period=0
```

---

## 7. 监控与告警

| 指标 | 来源 | 告警阈值 |
| --- | --- | --- |
| `cubesandbox_sandboxes_active` | cube-master | > 80% 副本数 |
| `cubesandbox_sandbox_create_duration_seconds` | cube-master | p99 > 30s |
| `cubesandbox_node_cpu_usage` | cubelet | > 90% |
| `cubesandbox_node_memory_usage` | cubelet | > 90% |
| `cubestor_disk_usage` | cubestor | > 80% |

---

## 8. 升级与回滚

```bash
# 升级
helm upgrade cubesandbox ./deploy/kubernetes/chart -n cubesandbox \\
  -f ./deploy/kubernetes/chart/values-single-node.yaml \\
  --set mysql.password=changeme --set mysql.rootPassword=changeme \\
  --set redis.password=changeme --timeout 10m

# 回滚
helm rollback cubesandbox -n cubesandbox [REVISION]
```

沙箱数据在 Cubestor 中，**回滚控制平面不影响已运行沙箱**，但新沙箱将使用旧版运行时。

---

## 9. 参考资源

| 资源 | 链接 |
| --- | --- |
| CubeSandbox 官网 | https://cubesandbox.com |
| GitHub 仓库 | https://github.com/TencentCloud/CubeSandbox |
| Helm Chart 文档 | `deploy/kubernetes/chart/README.md` |
| 架构设计 | `docs/zh/architecture/overview.md` |
| 故障排查指南 | `docs/zh/guide/troubleshooting/` |
| K8s 部署指南 | `docs/guide/kubernetes/install.md` |
| PVM 部署 | `docs/guide/pvm-deploy.md` |
