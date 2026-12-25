# hinas-webui

轻量级海纳思（Hi3798MV200 / n2ns1，Ubuntu 20.04 aarch64）Web 控制台，单文件 Python 3 标准库后端 + 单页前端，常驻内存很低，不依赖数据库和前端构建链。

![hinas-webui 总览](docs/screenshots/dashboard.png)

> 截图使用脱敏演示数据：IP `192.168.1.100`、MAC `02:1a:2b:3c:4d:5e`、主机名 `hinas-n2ns1` 均为占位，不是真实设备信息。

## 界面截图

**登录页**：直接校验系统 root 密码，与 SSH / 串口 / tty1 同步。

![登录页](docs/screenshots/login.png)

**MMZ 媒体内存**：查看当前生效 / 下次启动档位与使用量，四档切换写入 bootargs。

![MMZ 面板](docs/screenshots/mmz.png)

**运行监测与日志**：服务、进程和系统日志按需定时刷新，退出登录即停止。

![运行监测](docs/screenshots/monitor.png)

## 功能

- **登录与账号**：WebUI 直接校验系统 root 密码，登录后修改的密码通过 `chpasswd` 写回系统，SSH / 串口 / tty1 同步生效。
- **状态面板**：CPU 使用率、内存、根分区、运行时间、系统负载、MMZ 媒体内存（实际值 / 启动配置值 / 使用量），登录期间定时刷新，退出登录或空闲 15 分钟自动停止轮询和会话。
- **网络与设备**：查看 / 修改主机名，查看 / 修改 MAC 地址，随机 MAC（需要再次输入系统密码确认），修改后重启生效。
- **MMZ 调节**：在 WebUI 切换 256 / 128 / 64 / 32 MB 四档，写入启动参数配置，下次重启生效。
- **系统控制**：重启、关机、SSH 服务开关、服务与进程静态检测。
- **HDMI 播放器**：填写播放地址后临时停止 `fbvc`，由 `player.py` 调用静态 ffmpeg 软解并写 `/dev/fb0`；停止播放后自动恢复 `fbvc` 和 HDMI tty1 控制台。
- **资源节约**：无操作 15 分钟自动退出登录，会话绝对上限 12 小时；退出后前端停止定时请求。

## 兼容性

主要面向海纳思 Hi3798MV200（n2ns1）系统，依赖：

- Linux + systemd + Python 3.8+（仅标准库，`crypt` / `http.server` / `systemctl`）
- 海纳思特有接口：`/etc/bootargs_input.txt`、`/dev/mmcblk0p2`、`mkbootargs`、`/proc/media-mem`、`/dev/fb0`、`fbvc.service`
- 可选播放器依赖：`/opt/hinas-player/bin/ffmpeg`（aarch64 静态 ffmpeg）

在普通 Linux 上可以启动 WebUI 并查看基础状态，但 MAC / MMZ / HDMI 播放 / fbvc 相关接口会返回不可用，不要在这些设备上强行修改启动参数。

## 安装

在目标盒子（root）上执行：

```bash
git clone https://github.com/billypala/hinas-webui.git
cd hinas-webui
sudo bash install.sh
```

安装脚本会复制文件到 `/opt/hinas-webui`，安装并启动 `hinas-webui.service`。默认监听 `0.0.0.0:8080`。

访问 `http://设备IP:8080/`，默认账号 `root`，默认密码 `ecoo1234`（与系统 root 相同）。**首次登录后请立即修改默认密码。**

卸载：

```bash
sudo bash uninstall.sh           # 停止并移除服务，保留 /opt/hinas-webui
sudo bash uninstall.sh --purge   # 同时删除 /opt/hinas-webui（含配置备份）
```

## 文件说明

| 文件 | 说明 |
| --- | --- |
| `server.py` | WebUI 后端：HTTP 服务、登录会话、状态采集、MAC / MMZ / 服务 / 播放器接口 |
| `index.html` | WebUI 前端，单文件内嵌 CSS / JS |
| `player.py` | HDMI 播放器，把解码帧写入 `/dev/fb0`，退出时恢复 `fbvc` |
| `hinas-webui.service` | systemd 服务单元 |
| `install.sh` / `uninstall.sh` | 安装 / 卸载脚本 |
| `firmware/` | 海纳思 n2ns1 全量 HiTool 刷机包的分区表、烧录说明和校验值（大文件镜像不放进 Git 仓库） |

## 安全说明

- WebUI 使用明文 HTTP，仅适合可信局域网；不要把 8080 端口直接暴露到公网。需要外网访问请走 VPN 或 HTTPS 反向代理。
- 登录会话使用 `HttpOnly; SameSite=Strict` Cookie，修改类请求校验 `X-Requested-With: hinas-webui`。
- 随机 MAC、修改 MAC 等敏感操作需要再次校验系统密码。
- `server.py` 内置默认密码 `ecoo1234` 仅用于提示“仍在使用默认密码”，不会绕过系统密码校验；请及时修改。

## 海纳思 HiTool 刷机包

适用于 Hi3798MV200（n2ns1，4G eMMC，64 位）。分区表已把原 512M backup 分区合并进根分区，根分区从 118M 开始，总大小约 3.66 GiB。

- 固件压缩包：`hinas-n2ns1-webui-hitool-20261226.zip`（154,247,703 字节）
- SHA-256：`2acc5be6ff474fb882918f347b8dc7b69a2e31cbf33faae803f68c58f2d78028`
- GitHub Release 下载（推荐）：https://github.com/billypala/hinas-n2ns1-slim/releases/tag/v2026.12.26
- 固件说明仓库：https://github.com/billypala/hinas-n2ns1-slim

压缩包包含：

- `emmc_TTL-hi3798n2-64-webui.xml`（HiTool 分区表，全部默认勾选）
- `fastboot-hi3798mv2dmc-n2ns1-64.bin`、`bootargs9-64-webui.bin`、`baseparam.img`、`pq_param.bin`
- `logo-cwnas.img`（CWNAS 开机 Logo）
- `hi_kernel-n2-64.bin`、`recoverybox64.ext4`（p7 救援区）
- `rootfs-64.img.gz`（合并后根文件系统，解压约 3.83GB，ext4）
- `解压rootfs-64.bat`（Windows 下双击解压 `rootfs-64.img.gz`）
- `SHA256SUMS.txt`、`烧录说明.txt`

刷机前请阅读 `firmware/烧录说明.txt`：先用 `解压rootfs-64.bat` 把 `rootfs-64.img.gz` 解压为 `rootfs-64.img`，导入 XML 后确认 8 个分区全部勾选再开始烧写。镜像内网卡 MAC 为通用占位 `00:11:22:33:44:55`，多台设备同时使用请在 WebUI 中点“随机 MAC”。首次启动会自动生成新的 `/etc/machine-id` 和 SSH 主机密钥。

## 许可证

本仓库自研源码采用 MIT License，见 [LICENSE](LICENSE)。

刷机包内含原厂闭源分区（fastboot / kernel / recovery / baseparam / pqparam 等）和 GPLv3 的静态 FFmpeg，版权归原权利人所有，仅供个人学习与设备维护，请勿商用或二次分发；详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) 和刷机包内 `烧录说明.txt`。