# 第三方与固件说明

- 本仓库 `server.py`、`index.html`、`player.py`、systemd 单元和安装脚本为自研代码，采用 MIT License。
- `firmware/` 下的 HiTool 分区表、烧录说明与校验值用于描述海纳思 Hi3798MV200（n2ns1）刷机包结构。
- 对应刷机包内含海思 / 原厂闭源分区二进制（fastboot、kernel、recovery、baseparam、pqparam 等），版权归原权利人所有，仅供个人学习与设备维护，请勿商用或二次分发。
- 刷机包根文件系统内含 [johnvansickle.com](https://johnvansickle.com/ffmpeg/) 的 FFmpeg 7.0.2-static（GPLv3）；再分发时请遵守 GPLv3，并保留对应源码获取方式。
- 刷机包内含 Ubuntu 20.04 基础系统组件，遵循其各自许可证。
- 本项目和固件包与海纳思、海思官方无关；刷机造成的数据丢失或硬件损坏由使用者自行承担。