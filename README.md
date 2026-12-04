# OCI 东京 A1 容量重试

使用 Oracle 官方 Python SDK 为同一个 Always Free 实例提交创建请求。遇到东京 A1 容量不足时等待并重试。适用于 macOS 和 Linux。

## 实例配置

| 项目 | 值 |
|---|---|
| 实例 | `tokyo-free-vm`，根 compartment，东京主区域 AD-1 |
| 规格 | `VM.Standard.A1.Flex`，2 OCPU，12 GB 内存 |
| 镜像 | `Canonical-Ubuntu-24.04-Minimal-aarch64-2026.11.05-0` |
| 磁盘 | 120 GB 平衡档启动盘，传输加密，无额外数据盘 |
| 网络 | 已有 `tokyo-public-vcn` 内的 `public subnet-tokyo-public-vcn`，分配公网 IPv4、私有 IPv4 和私有 DNS |
| 登录 | 现有 SSH 公钥，Ubuntu 用户名 `ubuntu` |
| Oracle Cloud Agent | 开 Compute Instance Monitoring，关 Run Command、自定义日志、Cloud Guard Workload Protection 和其余列出的插件 |

它先确认东京是账户主区域，再查找已有网络和子网。提交前检查账户是否已有活动的 A1 或同名实例，以及加上 120 GB 启动盘后是否仍在 200 GB 免费块存储额度内。使用拥有对应读取权限的 OCI profile 运行。

## 本地设置

1. 准备 Python 3.12 或兼容的 Python 环境。安装固定版本的 SDK。

   ```sh
   python3 -m venv .venv
   source .venv/bin/activate
   python -m pip install -r requirements.txt
   ```

2. 准备 [OCI API 签名密钥和配置文件](https://docs.oracle.com/en-us/iaas/Content/API/Concepts/apisigningkey.htm)。默认读取 `~/.oci/config` 的 `DEFAULT` profile，其中的 `region` 应为 `ap-tokyo-1`。也可以用 `--oci-config` 和 `--profile` 指定已有配置。签名密钥用于调用 OCI API。桌面的 SSH 私钥用于登录创建出的 Ubuntu。

3. 准备匹配原 SSH 私钥的 `.pub` 文件。如果桌面只有下载的私钥，把示例文件名改成实际文件名，再从它导出公钥。

   ```sh
   mkdir -p ~/.ssh
   chmod 600 ~/Desktop/your-oci-ssh-key.key
   ssh-keygen -y -f ~/Desktop/your-oci-ssh-key.key > ~/.ssh/tokyo-free-vm.pub
   ```

## 先核对，再启动

```sh
python oci_retry.py plan --ssh-public-key ~/.ssh/tokyo-free-vm.pub
python oci_retry.py run --ssh-public-key ~/.ssh/tokyo-free-vm.pub
```

- `plan` 只查询账户、可用域、网络、镜像和配额占用。
- `run` 可以提交创建。默认每 300 秒尝试一次，遇到限流或连接故障会退避。Mac 睡眠期间进程不会继续发起请求。
- 遇到明确的容量不足会继续等待。权限或配额错误会停止。超时等结果不明的情况会保留 OCI Retry Token，避免将同一次创建当成新请求。
- 接到创建成功回执后，它保存实例 ID，转去查询实例状态和公网 IPv4。查询超时或本地进程退出后，用同一条命令恢复即可继续检查该实例。
- 如果原镜像已从常规列表移除，给 `plan` 和 `run` 都传 `--image-id`，使用同一构建的镜像 OCID。脚本会核对镜像名称和状态。
- 使用 `Ctrl+C` 可以停止本地重试。已经被 OCI 接受的创建可能继续完成。状态文件默认位于 `~/.local/state/oci-tokyo-a1-retry/state.json`。检查 OCI 实例列表后再处理旧状态。

凭据、私钥、公钥文件和本地状态都留在运行机器上。脚本只调用 OCI 的只读查询和实例创建接口，沿用已有的 VCN 和子网。

## 测试

```sh
python -m unittest -v
```

测试使用模拟 OCI 请求，覆盖创建参数、容量重试、同一请求的 Retry Token、已接受实例的恢复、额度错误和过期令牌。脚本的重试思路参考 [a1-hunter](https://github.com/ethereaglehq/oracle-free-tier-instance-hunter) 和 [oci-arm-catcher](https://github.com/deeplabua/oci-arm-catcher)。
