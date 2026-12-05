# OCI Always Free A1 抢机脚本

在甲骨文云（Oracle Cloud, OCI）上自动重试创建 Always Free 的 Ampere A1 实例（ARM，默认 2 OCPU / 12 GB），直到抢到为止。任何区域都能用：脚本自动使用你账户的 **主区域（home region）**，这是唯一能创建 Always Free 资源的区域。

> English: a careful retry launcher for OCI Always Free Ampere A1 instances. It works in any home region, rotates availability domains, never creates a duplicate instance, refuses anything outside the free allowance unless you pass `--allow-paid`, and can install an optional keep-alive so Oracle never reclaims the VM as idle. See `python oci_retry.py --help`.

## 它做了什么

- 遇到 `Out of host capacity`（容量不足）就等一会儿再试，默认每 120 秒一次；遇到 429 限流或网络故障会指数退避（最长 30 分钟）。
- 区域有多个可用域（AD）时轮流尝试，例如 Ashburn、Phoenix、Frankfurt 各有 3 个。
- **不会重复开机**：网络超时等结果不明确的情况，用同一个 OCI Retry Token 重试，OCI 会把它当成同一次请求。创建被接受后，脚本把实例 ID 记到本地状态文件，之后只查询状态，不再提交创建。
- **默认不花钱**：提交前检查账户里已有的 A1 用量和磁盘总量，超出 Always Free 额度（2 OCPU / 12 GB，块存储 200 GB）就停下来。确实想开更大的，要显式加 `--allow-paid`。
- 权限不足、额度用完这类不是容量问题的错误，会直接停下，不会无限重试。
- 自动选最新的 Ubuntu 或 Oracle Linux ARM 镜像，自动找你唯一的公网子网；没有网络的话，`network` 命令能一键建好。
- 可选 `--keepalive`：开机时自动装一个最低优先级的 CPU 负载，防止被判定为闲置回收（见下文）。

只用 Oracle 官方 Python SDK（`oci`），没有其他依赖。凭据和状态文件都只留在你自己的电脑上。

## 准备工作（约 10 分钟）

需要 macOS 或 Linux，Windows 请在 WSL 里运行；Python 3.9 或更新版本。

### 1. 注册 OCI，记住主区域

注册时选的区域就是主区域，**之后不能改**。热门区（东京、首尔、新加坡、大阪等）很难抢到；还没注册的话，选人少的区会轻松很多。

### 2. 创建 API 签名密钥，写好 `~/.oci/config`

1. 登录控制台 → 右上角头像 → **My profile（我的概要信息）** → **API keys** → **Add API key**。
2. 选 **Generate API key pair**，下载 **私钥**（`.pem`），点 **Add**。
3. 页面会显示一段配置预览，复制下来存成 `~/.oci/config`，把最后一行 `key_file` 改成私钥的实际路径：

   ```ini
   [DEFAULT]
   user=ocid1.user.oc1..xxxx
   fingerprint=xx:xx:...
   tenancy=ocid1.tenancy.oc1..xxxx
   region=ap-tokyo-1          # 必须是你的主区域
   key_file=~/.oci/oci_api_key.pem
   ```

4. 收紧权限：`chmod 600 ~/.oci/config ~/.oci/oci_api_key.pem`。

### 3. 准备 SSH 密钥（以后登录新机器用）

```sh
ssh-keygen -t ed25519 -f ~/.ssh/oci-free -C oci-free
```

会生成私钥 `~/.ssh/oci-free` 和公钥 `~/.ssh/oci-free.pub`。脚本只需要 **公钥**。

### 4. 下载脚本，安装依赖

```sh
git clone https://github.com/zjywlive/oci-a1-retry.git
cd oci-a1-retry
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

### 5. 网络（只需一次）

新注册的账户通常还没有 VCN。运行下面的命令，会创建 VCN、互联网网关、默认路由和一个公网子网。默认安全列表已经放行 SSH（22 端口）。已经有公网子网的话，它什么都不做。

```sh
python oci_retry.py network
```

## 使用

先只读核对一遍。这一步不会创建任何东西，能检查凭据、主区域、镜像、子网和免费额度：

```sh
python oci_retry.py plan --ssh-public-key ~/.ssh/oci-free.pub --keepalive
```

没问题就开始抢：

```sh
python oci_retry.py run --ssh-public-key ~/.ssh/oci-free.pub --keepalive
```

抢到后会打印公网 IP 和登录命令，例如：

```sh
ssh -i ~/.ssh/oci-free ubuntu@<公网IP>
```

**让它一直跑**：
- macOS：在命令前加 `caffeinate -i`，防止闲置睡眠（合盖仍会睡眠）。
- Linux 服务器：用 `tmux` 或 `screen`，退出 SSH 后照样在跑。
- 按 `Ctrl+C` 停止。中途停了，用同一条命令重新运行，会接着检查，不会重复开机。

### 常用参数

| 参数 | 默认值 | 说明 |
|---|---|---|
| `--ocpus` / `--memory` | 2 / 12 | 规格。超过免费额度要加 `--allow-paid` |
| `--boot-gb` | 100 | 启动盘大小，最小 50。所有磁盘合计 200 GB 以内免费 |
| `--os` | `ubuntu` | `ubuntu` 或 `oracle-linux`（登录用户分别是 `ubuntu`、`opc`） |
| `--os-version` | Ubuntu 24.04 / OL 9 | 例如 `22.04`、`26.04`、`8`、`10` |
| `--minimal` | 关 | 使用 Ubuntu Minimal 镜像（更小，常用工具要自己装） |
| `--name` | `free-a1` | 实例名。同名实例已存在时会拒绝 |
| `--ad` | 全部轮换 | 只试某几个 AD，例如 `--ad 1` 或 `--ad 1,3` |
| `--interval` | 120 | 两次尝试的间隔（秒），最小 30 |
| `--keepalive` | 关 | 装保活负载，见下文 |
| `--subnet-id` | 自动 | 有多个公网子网时，指定用哪一个 |
| `--image-id` | 自动 | 指定镜像 OCID |
| `--profile` / `--oci-config` | `DEFAULT` / `~/.oci/config` | 使用其他 OCI 配置 |
| `--allow-paid` | 关 | 跳过免费额度检查。**可能产生费用** |

## 提高成功率的经验

- **升级为 Pay As You Go（按量计费）是效果最明显的办法。** 社区里很多人反映，免费账户抢几周都没结果，升级后几分钟到一天就能开出来。升级后，Always Free 额度内的资源照样免费。升级时信用卡上会有一笔约 $100 的临时预授权，之后会撤销。Oracle 没有承诺升级后容量优先，所以这只是经验，不是保证。**升级前先停掉脚本**，免得升级生效时多开一台。
- 间隔不用太短：60–120 秒足够，太频繁容易触发 429 限流。
- 规格越小越容易塞进空位，但之后再扩容同样要过容量检查。
- 东京、首尔、新加坡这类热门区，免费账户等几周到几个月都很正常。

## 闲置回收与 `--keepalive`

Oracle 的 Always Free 文档写明：连续 7 天内，CPU 使用率的 95 分位、网络使用率、内存使用率（A1）都低于 20% 的实例，**可能被回收**。

加 `--keepalive` 后，新实例开机时，cloud-init 会安装 `keepalive-cpu.service`：

- 机器空闲时，整机 CPU 保持在约 30%。
- 它放在一个权重最低的 systemd slice 里，并使用 `SCHED_IDLE` 调度，**有真实负载时会完全让出 CPU**，实测几乎不影响其他程序。
- 不想要的话，执行 `sudo systemctl disable --now keepalive-cpu` 关掉。

## 抢到之后

- **开新端口要改两处**：OCI 控制台里子网的安全列表，以及实例里的防火墙。Ubuntu 镜像默认用 iptables，只放行 22 端口。
- 在 Billing → Budgets 设一个小额预算告警，万一产生费用能第一时间知道。
- 这台实例占用了 A1 免费额度。想重新抢，要先在控制台终止旧实例。

## 常见问题

- **一直 `A1 capacity unavailable`**：正常，就是在等容量，让它继续跑。
- **`NotAuthenticated` / 401**：`~/.oci/config` 里的 fingerprint、key_file 或 user/tenancy 有误。
- **提示不是主区域**：把配置里的 `region` 改成提示中的主区域。
- **`LimitExceeded`**：账户的服务限制不够，或者已有实例占满了额度。
- **提示有未完成的启动请求**：上一次请求结果不明确。先到控制台的 Instances 页面看有没有新实例，确认后再处理状态文件（默认在 `~/.local/state/oci-a1-retry/`）。

## 测试

```sh
python -m unittest -v
```

测试用模拟的 OCI 请求，覆盖：请求参数、AD 轮换、Retry Token 复用、已接受实例的恢复、免费额度检查、镜像与子网选择、保活配置。

## 致谢与声明

重试思路参考了 [a1-hunter](https://github.com/ethereaglehq/oracle-free-tier-instance-hunter) 和 [oci-arm-catcher](https://github.com/deeplabua/oci-arm-catcher)。本项目与 Oracle 无关，请遵守 Oracle Cloud 的服务条款，风险自负。

以 [MIT 许可证](LICENSE) 发布。
