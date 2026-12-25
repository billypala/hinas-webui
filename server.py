#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Hinas WebUI (port 8080)
轻量级无依赖控制台：标准库 http.server + pbkdf2 认证 + systemd 服务
功能：状态监控 / 修改 WebUI 凭据 / 修改 root 密码 / 修改 MAC(写 bootargs) / 主机名 / 重启关机 / 日志
"""
import fcntl
import http.server
import json
import os
import re
import secrets
import signal
import socket
import struct
import subprocess
import threading
import time
import crypt
from urllib.parse import urlparse
from http.cookies import SimpleCookie

HOST = "0.0.0.0"
PORT = 8080
BASE_DIR = "/opt/hinas-webui"
INDEX_FILE = os.path.join(BASE_DIR, "index.html")
ADMIN_USER = "root"
BOOTARGS_IN = "/etc/bootargs_input.txt"
BOOTARGS_DEV = "/dev/mmcblk0p2"
MKBOOTARGS = "/usr/sbin/mkbootargs"
BOOTARGS_LOCK = threading.Lock()
BOOTARGS_BACKUP_DIR = os.path.join(BASE_DIR, "backup")
MMZ_TIERS = (256, 128, 64, 32)
MMZ_TIERS_INFO = (
    {"mb": 256, "linux_mb": 656, "headroom_mb": 238, "note": "当前默认 · 硬解推荐", "risk": "normal"},
    {"mb": 128, "linux_mb": 784, "headroom_mb": 110, "note": "硬解可用 · 可腾约 128 MB", "risk": "normal"},
    {"mb": 64, "linux_mb": 848, "headroom_mb": 47, "note": "软解推荐 · 可腾约 192 MB", "risk": "normal"},
    {"mb": 32, "linux_mb": 880, "headroom_mb": 15, "note": "高风险档 · 可能导致 HDMI 黑屏", "risk": "danger"},
)
CHPASSWD = "/usr/sbin/chpasswd"
SESSION_TTL = 12 * 3600          # 会话绝对上限 12 小时
SESSION_IDLE = 15 * 60           # 无操作空闲 15 分钟后自动失效（后台轮询不续期）

SESSIONS = {}          # token -> {"exp": 绝对过期时间戳, "last": 最近用户操作时间戳}
LOGIN_FAILS = {}       # ip -> [count, first_ts]
LOCK = threading.Lock()
SSH_CACHE = {"t": 0.0, "v": None}          # detect_ssh 缓存（TTL 10 秒，降低 systemctl 子进程开销）
DEFAULT_PW_CACHE = {"key": None, "val": False}  # /etc/shadow 未变时缓存默认密码检测结果
CPU_LOCK = threading.Lock()
CPU_CACHE = {"t": 0.0, "prev": None, "last": None}  # /proc/stat 两次采样差值 → CPU 使用率（1 秒内复用）

# ---------- HDMI 自研播放器（播放地址 / 投屏链接）----------
PLAYER_SCRIPT = os.path.join(BASE_DIR, "player.py")
PLAYER_FFMPEG = "/opt/hinas-player/bin/ffmpeg"
PLAYER_DIR = "/run/hinas-player"
PLAYER_REQ = os.path.join(PLAYER_DIR, "request.json")
PLAYER_STATUS = os.path.join(PLAYER_DIR, "status.json")
FBVC_UNIT = "fbvc.service"
PLAYER_LOCK = threading.Lock()
_PLAYER_PROC = None


def read_file(path, default=""):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except Exception:
        return default


def read_ethaddr():
    txt = read_file(BOOTARGS_IN)
    m = re.search(r"^ethaddr=([0-9A-Fa-f:]+)", txt, re.M)
    return m.group(1).lower() if m else ""


def read_active_mmz():
    """解析 /proc/cmdline 中当前生效的 MMZ 大小（MB）。"""
    m = re.search(r"(?:^|\s)mmz=ddr,0,0,(\d+)M(?:\s|$)", read_file("/proc/cmdline"))
    return int(m.group(1)) if m else None


def read_bootargs_mmz():
    """解析 /etc/bootargs_input.txt 中 bootargs_1G 行配置的 MMZ 大小（MB）。"""
    m = re.search(r"^bootargs_1G=.*\bmmz=ddr,0,0,(\d+)M\b", read_file(BOOTARGS_IN), re.M)
    return int(m.group(1)) if m else None


def read_mmz_usage():
    """解析 /proc/media-mem 末尾 MMZ Summary 行（避开前面的 SMMU 汇总行）。"""
    txt = read_file("/proc/media-mem")
    idx = txt.rfind("MMZ Total Size")
    if idx >= 0:
        txt = txt[idx:]
    else:
        txt = txt[-1200:]
    m = re.search(r"\|\s*(\d+)MB\s+(\d+)MB\s+(\d+)MB\s+\d+\s+\d+\s*\|", txt)
    if not m:
        return {"total": 0, "used": 0, "idle": 0}
    return {"total": int(m.group(1)), "used": int(m.group(2)), "idle": int(m.group(3))}


def mmz_status():
    active = read_active_mmz()
    configured = read_bootargs_mmz()
    usage = read_mmz_usage()
    return {
        "active": active,
        "configured": configured,
        "total": usage["total"],
        "used": usage["used"],
        "idle": usage["idle"],
        "tiers": [dict(t) for t in MMZ_TIERS_INFO],
    }


def get_ip():
    """通过 ioctl 直接读取 eth0 的 IPv4/掩码，避免每次状态刷新都 fork ip 子进程。"""
    s = None
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        req = struct.pack("256s", b"eth0")
        ip = socket.inet_ntoa(fcntl.ioctl(s.fileno(), 0x8915, req)[20:24])   # SIOCGIFADDR
        mask = socket.inet_ntoa(fcntl.ioctl(s.fileno(), 0x891b, req)[20:24])  # SIOCGIFNETMASK
        prefix = str(bin(struct.unpack("!I", socket.inet_aton(mask))[0]).count("1"))
        return ip, prefix
    except Exception:
        pass
    finally:
        if s is not None:
            try:
                s.close()
            except Exception:
                pass
    # 极少数情况下 ioctl 不可用，回退到 ip 命令
    try:
        out = subprocess.run(
            ["/usr/sbin/ip", "-4", "-o", "addr", "show", "dev", "eth0"],
            capture_output=True, text=True, timeout=3,
        ).stdout
        m = re.search(r"inet (\d+\.\d+\.\d+\.\d+)/(\d+)", out)
        if m:
            return m.group(1), m.group(2)
    except Exception:
        pass
    return "", ""


def detect_ssh(force=False):
    """检查本机 SSH 服务端是否安装，以及对应 systemd 单元状态（10 秒内复用缓存）。"""
    now = time.monotonic()
    if not force and SSH_CACHE["v"] is not None and now - SSH_CACHE["t"] < 10:
        return dict(SSH_CACHE["v"])
    installed = os.path.exists("/usr/sbin/sshd") or os.path.exists("/usr/bin/sshd")
    unit = ""
    for u in ("ssh.service", "sshd.service"):
        for d in ("/etc/systemd/system", "/lib/systemd/system", "/usr/lib/systemd/system"):
            if os.path.exists(os.path.join(d, u)):
                unit = u
                break
        if unit:
            break
    active = False
    enabled = False
    if installed and unit:
        try:
            r = subprocess.run(["/bin/systemctl", "is-active", unit], capture_output=True, text=True, timeout=5)
            active = r.stdout.strip() == "active"
            r = subprocess.run(["/bin/systemctl", "is-enabled", unit], capture_output=True, text=True, timeout=5)
            enabled = r.stdout.strip() in ("enabled", "enabled-runtime", "static", "indirect")
        except Exception:
            pass
    res = {"installed": bool(installed), "unit": unit, "active": active, "enabled": enabled}
    SSH_CACHE["t"] = time.monotonic()
    SSH_CACHE["v"] = res
    return dict(res)


def default_password_active():
    """默认密码检测结果按 /etc/shadow 的 mtime/size 缓存，避免每次状态轮询都做 crypt。"""
    try:
        st = os.stat("/etc/shadow")
        key = (st.st_mtime_ns, st.st_size)
    except Exception:
        return False
    if DEFAULT_PW_CACHE["key"] != key:
        DEFAULT_PW_CACHE["val"] = verify_system_password("ecoo1234")
        DEFAULT_PW_CACHE["key"] = key
    return bool(DEFAULT_PW_CACHE["val"])


def list_services():
    """静态快照：当前处于 running 的 systemd service 列表。"""
    items = []
    try:
        out = subprocess.run(["/bin/systemctl", "list-units", "--type=service", "--state=running",
                              "--no-legend", "--plain", "--no-pager"],
                             capture_output=True, text=True, timeout=6).stdout
        for ln in out.splitlines():
            ln = ln.strip()
            if not ln:
                continue
            parts = ln.split(None, 4)
            if len(parts) < 4:
                continue
            unit, load, active, sub = parts[:4]
            desc = parts[4].strip() if len(parts) >= 5 else ""
            items.append({"unit": unit, "active": active, "sub": sub, "desc": desc})
    except Exception:
        pass
    items.sort(key=lambda x: x["unit"])
    return {"count": len(items), "items": items}


def list_processes(limit=80):
    """静态快照：读取 /proc 生成进程列表（按内存占用倒序，最多 limit 条）。"""
    procs = []
    total = 0
    try:
        pids = [p for p in os.listdir("/proc") if p.isdigit()]
    except Exception:
        pids = []
    for p in pids:
        total += 1
        name = ""
        state = ""
        rss_kb = 0
        threads = 0
        cmd = ""
        try:
            st = read_file("/proc/%s/status" % p)
            for line in st.splitlines():
                if line.startswith("Name:"):
                    name = line.split(":", 1)[1].strip()
                elif line.startswith("State:"):
                    state = line.split(":", 1)[1].strip().split()[0:1]
                    state = state[0] if state else ""
                elif line.startswith("VmRSS:"):
                    rss_kb = int(line.split()[1])
                elif line.startswith("Threads:"):
                    threads = int(line.split()[1])
            raw = open("/proc/%s/cmdline" % p, "rb").read(512)
            cmd = raw.replace(b"\x00", b" ").decode("utf-8", "replace").strip()
            if not cmd:
                cmd = "[%s]" % name
        except Exception:
            continue
        procs.append({"pid": int(p), "name": name, "state": state, "rss_kb": rss_kb,
                      "threads": threads, "cmd": cmd[:180]})
    procs.sort(key=lambda x: x["rss_kb"], reverse=True)
    return {"total": total, "shown": min(len(procs), limit), "items": procs[:limit]}


def _parse_cpu_stat():
    """读取 /proc/stat：返回 (总 jiffies, 总空闲 jiffies, [(每核 jiffies, 空闲), ...])。"""
    total = idle = 0
    cores = []
    for line in read_file("/proc/stat").splitlines():
        if not line.startswith("cpu"):
            continue
        parts = line.split()
        if not parts:
            continue
        name = parts[0]
        try:
            vals = [int(x) for x in parts[1:9]]
        except Exception:
            continue
        while len(vals) < 8:
            vals.append(0)
        vals = vals[:8]  # user nice system idle iowait irq softirq steal
        tot = sum(vals)
        idl = vals[3] + vals[4]
        if name == "cpu":
            total, idle = tot, idl
        elif name[3:].isdigit():
            cores.append((int(name[3:]), tot, idl))
    cores.sort(key=lambda x: x[0])
    return total, idle, [(t, i) for _, t, i in cores]


def _cpu_pct(tot, idl, ptot=None, pidle=None):
    if ptot is None:
        dt, di = tot, idl
    else:
        dt, di = tot - ptot, idl - pidle
    if dt <= 0:
        return None
    di = max(0, min(di, dt))
    return round((dt - di) * 100.0 / dt, 1)


def cpu_stats():
    """用两次 /proc/stat 采样的差值计算整机与各核心 CPU 使用率（首次为开机以来均值）。"""
    now = time.monotonic()
    with CPU_LOCK:
        last = CPU_CACHE["last"]
        if last is not None and now - CPU_CACHE["t"] < 1.0:
            return {"usage": last["usage"], "cores": list(last["cores"]), "count": last["count"]}
        total, idle, cores = _parse_cpu_stat()
        prev = CPU_CACHE["prev"]
        usage = None
        core_usage = None
        if prev is not None and total > prev[0]:
            usage = _cpu_pct(total, idle, prev[0], prev[1])
            pcores = prev[2]
            if len(pcores) == len(cores):
                core_usage = []
                for idx, (ct, ci) in enumerate(cores):
                    u = _cpu_pct(ct, ci, pcores[idx][0], pcores[idx][1])
                    if u is None:
                        u = 0.0
                    core_usage.append(u)
        if usage is None:
            usage = _cpu_pct(total, idle) or 0.0
        if core_usage is None:
            core_usage = [_cpu_pct(ct, ci) or 0.0 for ct, ci in cores]
        res = {"usage": usage, "cores": core_usage, "count": len(cores)}
        CPU_CACHE["prev"] = (total, idle, cores)
        CPU_CACHE["t"] = now
        CPU_CACHE["last"] = res
        return {"usage": res["usage"], "cores": list(res["cores"]), "count": res["count"]}


def status():
    st = {}
    st["hostname"] = socket.gethostname()
    st["model"] = read_file("/proc/device-tree/model").strip("\x00\n ") or "unknown"
    try:
        st["kernel"] = os.uname().release
    except Exception:
        st["kernel"] = ""
    # uptime/load
    try:
        up = float(read_file("/proc/uptime").split()[0])
        st["uptime"] = int(up)
    except Exception:
        st["uptime"] = 0
    try:
        l1, l5, l15 = [float(x) for x in read_file("/proc/loadavg").split()[:3]]
        st["load"] = [l1, l5, l15]
    except Exception:
        st["load"] = [0, 0, 0]
    st["cpu"] = cpu_stats()
    # memory
    mi = {}
    for line in read_file("/proc/meminfo").splitlines():
        parts = line.split()
        if len(parts) >= 2:
            try:
                mi[parts[0].rstrip(":")] = int(parts[1])
            except Exception:
                pass
    total = mi.get("MemTotal", 0)
    avail = mi.get("MemAvailable", mi.get("MemFree", 0))
    st["mem"] = {"total": total, "available": avail, "used": total - avail,
                 "percent": round((total - avail) * 100.0 / total, 1) if total else 0}
    # swap
    swap_total = swap_used = 0
    try:
        lines = read_file("/proc/swaps").splitlines()[1:]
        for ln in lines:
            p = ln.split()
            if len(p) >= 4 and p[0].startswith("/dev/zram"):
                swap_total += int(p[2]) // 1024  # KiB -> MiB
                swap_used += int(p[3]) // 1024
    except Exception:
        pass
    st["zram"] = {"total": swap_total, "used": swap_used}
    # disk /
    try:
        s = os.statvfs("/")
        bsize = s.f_frsize or s.f_bsize
        total_b = s.f_blocks * bsize
        free_b = s.f_bavail * bsize
        used_b = (s.f_blocks - s.f_bfree) * bsize
        st["disk"] = {"total": total_b, "used": used_b, "avail": free_b,
                      "percent": round((total_b - free_b) * 100.0 / total_b, 1) if total_b else 0}
    except Exception:
        st["disk"] = {"total": 0, "used": 0, "avail": 0, "percent": 0}
    # net
    mac_live = read_file("/sys/class/net/eth0/address").strip().lower()
    ip, prefix = get_ip()
    state = read_file("/sys/class/net/eth0/operstate").strip()
    speed = read_file("/sys/class/net/eth0/speed").strip()
    st["net"] = {"mac": mac_live, "ethaddr": read_ethaddr(), "ip": ip, "prefix": prefix,
                 "state": state, "speed": speed}
    st["ssh"] = detect_ssh()
    st["admin_user"] = ADMIN_USER
    st["default_password"] = default_password_active()
    mmz = mmz_status()
    st["mmz"] = mmz
    mac_pending = bool(mac_live and read_ethaddr() and mac_live != read_ethaddr())
    mmz_pending = bool(mmz["active"] and mmz["configured"] and mmz["active"] != mmz["configured"])
    st["reboot_required"] = mac_pending or mmz_pending
    return st


def verify_system_password(password):
    """校验系统 root 密码（读取 /etc/shadow 的 crypt 哈希）。"""
    if not password:
        return False
    try:
        for ln in read_file("/etc/shadow").splitlines():
            parts = ln.split(":")
            if len(parts) >= 2 and parts[0] == "root":
                stored = parts[1]
                if not stored.startswith("$"):
                    return False
                return secrets.compare_digest(crypt.crypt(password, stored) or "", stored)
    except Exception:
        return False
    return False


def random_local_mac():
    """生成本地管理、单播的随机 MAC（首字节 bit1=1, bit0=0）。"""
    b = bytearray(secrets.token_bytes(6))
    b[0] = (b[0] & 0xFC) | 0x02
    return ":".join("%02x" % x for x in b)


def valid_mac(m):
    if not re.fullmatch(r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", m):
        return False, "格式必须是 6 组两位十六进制，如 18:05:09:00:04:00"
    b = int(m[:2], 16)
    if b & 1:
        return False, "该地址是组播地址（首字节最低位为 1），不能作为网卡 MAC"
    if m.lower() == "00:00:00:00:00:00" or m.lower() == "ff:ff:ff:ff:ff:ff":
        return False, "不能使用全 0 或广播地址"
    return True, ""


def _backup_bootargs():
    """首次写入前把 p2 前 64KB 与 /etc/bootargs_input.txt 备份为基线，后续修改不覆盖。"""
    p2_path = os.path.join(BOOTARGS_BACKUP_DIR, "p2_bootargs.bak")
    in_path = os.path.join(BOOTARGS_BACKUP_DIR, "bootargs_input.txt.bak")
    if os.path.exists(p2_path) and os.path.exists(in_path) and os.path.getsize(p2_path) >= 65536:
        return
    try:
        os.makedirs(BOOTARGS_BACKUP_DIR, mode=0o700, exist_ok=True)
        with open(BOOTARGS_DEV, "rb") as f:
            p2_blob = f.read(65536)  # 只备份 bootargs 镜像前 64KB，避免整分区 1MB 占用
        with open(p2_path, "wb") as f:
            f.write(p2_blob)
        os.chmod(p2_path, 0o600)
        with open(in_path, "w", encoding="utf-8", newline="\n") as f:
            f.write(read_file(BOOTARGS_IN))
        os.chmod(in_path, 0o600)
    except Exception as e:
        raise RuntimeError("备份 bootargs 失败，已中止写入: %s" % e)


def write_bootargs_text(txt):
    """将 bootargs 文本生成 64KB 镜像写入 p2，并同步回 /etc/bootargs_input.txt。"""
    with BOOTARGS_LOCK:
        # 确保 bootargs 里有 model=mv200 前缀（否则 mkbootargs 生成的 bootargs 会丢 model）
        txt = re.sub(r"^(bootargs=)(?!model=mv200 )", r"\1model=mv200 ", txt, flags=re.M)
        tmp_in = "/tmp/.hinas_bootargs_input"
        tmp_bin = "/tmp/.hinas_bootargs.bin"
        try:
            with open(tmp_in, "w", encoding="utf-8", newline="\n") as f:
                f.write(txt)
            r = subprocess.run([MKBOOTARGS, "-s", "64", "-r", tmp_in, "-o", tmp_bin],
                               capture_output=True, timeout=15)
            if r.returncode != 0 or not os.path.exists(tmp_bin):
                raise RuntimeError("mkbootargs 生成失败: " + r.stderr.decode("utf-8", "replace")[:200])
            with open(tmp_bin, "rb") as f:
                blob = f.read()
            if len(blob) != 65536:
                raise RuntimeError("bootargs 镜像大小异常: %d" % len(blob))
            _backup_bootargs()
            with open(BOOTARGS_DEV, "r+b") as f:
                f.seek(0)
                f.write(blob)
                f.flush()
                os.fsync(f.fileno())
            with open(BOOTARGS_IN, "w", encoding="utf-8", newline="\n") as f:
                f.write(txt)
                f.flush()
                os.fsync(f.fileno())
        finally:
            for p in (tmp_in, tmp_bin):
                try:
                    os.remove(p)
                except Exception:
                    pass


def apply_ethaddr(mac):
    txt = read_file(BOOTARGS_IN)
    if not re.search(r"^ethaddr=", txt, re.M):
        txt = txt.rstrip("\n") + "\nethaddr=" + mac + "\n"
    else:
        txt = re.sub(r"^ethaddr=.*$", "ethaddr=" + mac, txt, flags=re.M)
    write_bootargs_text(txt)


def apply_mmz(mb):
    if mb not in MMZ_TIERS:
        raise ValueError("MMZ 档位只支持 256 / 128 / 64 / 32 MB")
    txt = read_file(BOOTARGS_IN)
    lines = txt.splitlines()
    found = 0
    out = []
    for ln in lines:
        if ln.startswith("bootargs_1G="):
            found += 1
            if re.search(r"(?:^|\s)mmz=ddr,0,0,\d+M(?:\s|$)", ln):
                ln = re.sub(r"(?<=\s)mmz=ddr,0,0,\d+M(?=\s|$)", "mmz=ddr,0,0,%dM" % mb, ln, count=1)
            else:
                ln = ln.rstrip() + " mmz=ddr,0,0,%dM" % mb
        out.append(ln)
    if found != 1:
        raise RuntimeError("bootargs_1G 行缺失或重复（找到 %d 行），已中止写入" % found)
    write_bootargs_text("\n".join(out) + "\n")


def set_hostname(name):
    with open("/etc/hostname", "w", encoding="utf-8") as f:
        f.write(name + "\n")
    subprocess.run(["/bin/hostname", name], capture_output=True, timeout=5)
    hosts = read_file("/etc/hosts")
    lines = [ln for ln in hosts.splitlines() if not ln.startswith("127.0.1.1")]
    lines.append("127.0.1.1 %s" % name)
    with open("/etc/hosts", "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def set_root_password(pw):
    p = subprocess.run([CHPASSWD], input=("root:%s\n" % pw).encode("utf-8"),
                       capture_output=True, timeout=10)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.decode("utf-8", "replace")[:200] or "chpasswd 失败")


def get_logs(lines=80):
    try:
        out = subprocess.run(["/usr/bin/journalctl", "-n", str(lines), "--no-pager", "-o", "short-iso"],
                             capture_output=True, text=True, timeout=5).stdout
        return out[-16000:]
    except Exception as e:
        return "读取日志失败: %s" % e


def delayed_action(cmd):
    def run():
        time.sleep(0.8)
        try:
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass
    threading.Thread(target=run, daemon=True).start()


# ======================================================================
# HDMI 自研播放器控制（WebUI「播放地址 / 投屏链接」）
# 打开：停 fbvc.service 释放 fb0 → 启动 player.py 拉流解码写 fb0
# 关闭：结束 player.py（其退出时自动 systemctl start fbvc）→ 再确认 fbvc 已恢复
# ======================================================================
def _write_json_file(path, obj, mode=0o600):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    try:
        os.chmod(tmp, mode)
    except Exception:
        pass
    os.replace(tmp, path)


def _read_json_file(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            obj = json.load(f)
            return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _pid_cmdline(pid):
    try:
        with open("/proc/%d/cmdline" % int(pid), "rb") as f:
            return f.read(512).replace(b"\x00", b" ").decode("utf-8", "replace")
    except Exception:
        return ""


def _is_player_cmd(pid):
    cmd = _pid_cmdline(pid)
    return "hinas-webui/player.py" in cmd


def _fbvc_is_active():
    try:
        r = subprocess.run(["/bin/systemctl", "is-active", FBVC_UNIT],
                           capture_output=True, text=True, timeout=6)
        return r.stdout.strip() == "active"
    except Exception:
        return False


def _ensure_fbvc():
    """确保 fbvc（tty1→HDMI 镜像）处于 active；成功返回 True。"""
    if _fbvc_is_active():
        return True
    for _ in range(3):
        try:
            subprocess.run(["/bin/systemctl", "start", FBVC_UNIT],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        except Exception:
            pass
        for _ in range(10):
            if _fbvc_is_active():
                return True
            time.sleep(0.15)
    return False


def _active_player_pid():
    global _PLAYER_PROC
    if _PLAYER_PROC is not None and _PLAYER_PROC.poll() is None:
        return _PLAYER_PROC.pid
    st = _read_json_file(PLAYER_STATUS)
    try:
        pid = int(st.get("pid") or 0)
    except Exception:
        pid = 0
    if pid > 1 and _is_player_cmd(pid):
        return pid
    return 0


def player_status():
    st = _read_json_file(PLAYER_STATUS)
    pid = _active_player_pid()
    active = bool(pid)
    state = str(st.get("state") or ("starting" if active else "idle"))
    if active and state not in ("starting", "playing"):
        state = "starting"
    if not active and state in ("starting", "playing"):
        state = "stopped"
    out = {
        "active": active,
        "state": state,
        "url": str(st.get("url") or ""),
        "message": str(st.get("message") or ""),
        "pid": pid,
        "frames": int(st.get("frames") or 0),
        "fps": float(st.get("fps") or 0),
        "elapsed": int(st.get("elapsed") or 0),
        "tty_restored": bool(st.get("tty_restored", not active)),
        "width": int(st.get("width") or 0),
        "height": int(st.get("height") or 0),
        "decoder": "ffmpeg-static 7.0.2",
    }
    if not active and not st:
        out["state"] = "idle"
        out["message"] = "未在播放，HDMI 显示 tty1 终端"
        out["tty_restored"] = True
    return out


def _terminate_player_locked():
    """结束当前播放器进程（不启动 fbvc），返回之前是否存在活跃播放器。"""
    global _PLAYER_PROC
    pid = _active_player_pid()
    was_active = bool(pid)
    if pid:
        try:
            os.kill(pid, signal.SIGTERM)
        except Exception:
            pass
        deadline = time.time() + 5
        while time.time() < deadline:
            if _PLAYER_PROC is not None and _PLAYER_PROC.pid == pid:
                if _PLAYER_PROC.poll() is not None:
                    break
            elif not _is_player_cmd(pid):
                break
            time.sleep(0.1)
        still_alive = False
        if _PLAYER_PROC is not None and _PLAYER_PROC.pid == pid:
            still_alive = _PLAYER_PROC.poll() is None
        else:
            still_alive = _is_player_cmd(pid)
        if still_alive:
            st = _read_json_file(PLAYER_STATUS)
            try:
                fpid = int(st.get("ffmpeg_pid") or 0)
            except Exception:
                fpid = 0
            if fpid > 1 and "ffmpeg" in _pid_cmdline(fpid):
                try:
                    os.kill(fpid, signal.SIGKILL)
                except Exception:
                    pass
            try:
                os.kill(pid, signal.SIGKILL)
            except Exception:
                pass
            if _PLAYER_PROC is not None and _PLAYER_PROC.pid == pid:
                try:
                    _PLAYER_PROC.wait(timeout=2)
                except Exception:
                    pass
    if _PLAYER_PROC is not None and _PLAYER_PROC.poll() is not None:
        _PLAYER_PROC = None
    return was_active


def start_player(url):
    """打开播放：校验地址 → 写入请求 → 停 fbvc → 启动 player.py。"""
    global _PLAYER_PROC
    url = str(url or "").strip()
    if not url:
        raise ValueError("请输入播放地址 / 投屏链接")
    if len(url) > 4096:
        raise ValueError("播放地址过长（上限 4096 字符）")
    if any(ord(c) < 32 or ord(c) == 127 for c in url) or " " in url:
        raise ValueError("播放地址不能包含空格或控制字符")
    try:
        sp = urlparse(url)
    except Exception:
        raise ValueError("播放地址格式不正确")
    if sp.scheme.lower() not in ("http", "https", "rtsp", "rtmp", "rtmps") or not sp.netloc:
        raise ValueError("仅支持 http / https / rtsp / rtmp 播放地址（如 .m3u8、.mp4 直链）")
    if not os.path.exists(PLAYER_SCRIPT):
        raise RuntimeError("播放器脚本缺失：%s" % PLAYER_SCRIPT)
    if not os.path.exists(PLAYER_FFMPEG):
        raise RuntimeError("解码器缺失：%s" % PLAYER_FFMPEG)

    with PLAYER_LOCK:
        # 若已有播放，先切掉旧任务（不立刻起 fbvc，避免抖动）
        _terminate_player_locked()
        try:
            os.makedirs(PLAYER_DIR, mode=0o700, exist_ok=True)
            os.chmod(PLAYER_DIR, 0o700)
        except Exception:
            pass
        _write_json_file(PLAYER_REQ, {"url": url, "started_at": time.time()}, 0o600)
        _write_json_file(PLAYER_STATUS, {
            "state": "starting", "url": url, "pid": 0, "ffmpeg_pid": 0,
            "message": "正在启动播放器…", "frames": 0, "fps": 0.0,
            "elapsed": 0, "started_at": time.time(), "tty_restored": False,
            "width": 0, "height": 0,
        }, 0o600)
        # 停止 fbvc 释放 /dev/fb0（stop 时 systemd 不会触发 Restart=always）
        r = subprocess.run(["/bin/systemctl", "stop", FBVC_UNIT],
                           capture_output=True, text=True, timeout=15)
        if r.returncode != 0:
            _ensure_fbvc()
            raise RuntimeError("停止终端镜像服务失败：" + (r.stderr.strip()[:160] or "systemctl 返回错误"))
        for _ in range(20):
            if not _fbvc_is_active():
                break
            time.sleep(0.1)
        try:
            _PLAYER_PROC = subprocess.Popen(
                ["/usr/bin/python3", PLAYER_SCRIPT],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                close_fds=True,
            )
        except Exception as e:
            _ensure_fbvc()
            raise RuntimeError("启动播放器失败：%s" % e)
        time.sleep(0.3)
        st = player_status()
        if _PLAYER_PROC.poll() is not None:
            _ensure_fbvc()
            st = player_status()
            if st.get("state") == "error":
                raise RuntimeError(st.get("message") or "播放器启动失败")
        return st


def stop_player():
    """关闭播放并恢复 TTY；返回 (status, was_active, tty_ok)。"""
    with PLAYER_LOCK:
        was_active = _terminate_player_locked()
        tty_ok = _ensure_fbvc()
        st = _read_json_file(PLAYER_STATUS)
        if was_active:
            st.update({
                "state": "stopped",
                "message": "已关闭播放，HDMI 已恢复 tty1 终端显示" if tty_ok else "播放已停止，但 TTY 恢复失败，请检查 fbvc.service",
                "pid": 0, "ffmpeg_pid": 0, "tty_restored": tty_ok,
            })
            _write_json_file(PLAYER_STATUS, st, 0o600)
        elif st.get("state") in ("starting", "playing") or not st:
            st.update({
                "state": "idle",
                "message": "未在播放，HDMI 显示 tty1 终端" if tty_ok else "当前无播放，但 tty1 终端镜像未运行",
                "pid": 0, "ffmpeg_pid": 0, "tty_restored": tty_ok,
            })
            _write_json_file(PLAYER_STATUS, st, 0o600)
        else:
            st["tty_restored"] = tty_ok
            _write_json_file(PLAYER_STATUS, st, 0o600)
        return player_status(), was_active, tty_ok


def reconcile_player():
    """WebUI 启动时校准：若没有活跃播放器且 fbvc 未运行，则恢复 fbvc。"""
    try:
        os.makedirs(PLAYER_DIR, mode=0o700, exist_ok=True)
        with PLAYER_LOCK:
            if not _active_player_pid():
                st = _read_json_file(PLAYER_STATUS)
                tty_ok = _ensure_fbvc()
                if st.get("state") in ("starting", "playing"):
                    st.update({
                        "state": "stopped",
                        "message": "播放器已退出，HDMI 已恢复 tty1 终端显示" if tty_ok else "播放器已退出，但 tty1 终端镜像未运行",
                        "pid": 0, "ffmpeg_pid": 0, "tty_restored": tty_ok,
                    })
                    _write_json_file(PLAYER_STATUS, st, 0o600)
    except Exception:
        pass


def session_check(tok, touch=False):
    """校验会话。touch=True 仅用于真实用户操作（POST/前端活动心跳），后台 GET 轮询不续期。"""
    if not tok:
        return False
    now = time.time()
    with LOCK:
        rec = SESSIONS.get(tok)
        if not rec:
            return False
        if rec["exp"] <= now or now - rec["last"] > SESSION_IDLE:
            SESSIONS.pop(tok, None)
            return False
        if touch:
            rec["last"] = now
        return True


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 16
    allow_reuse_address = True


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "hinas-webui"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        # 静默，避免日志写 eMMC
        pass

    # ---------- helpers ----------
    def _send(self, code, body=b"", ctype="application/json; charset=utf-8", headers=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        if headers:
            for k, v in headers.items():
                self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _json(self, code, obj, headers=None):
        self._send(code, json.dumps(obj, ensure_ascii=False), headers=headers)

    def _cookie(self, token=None, clear=False):
        if clear:
            return {"Set-Cookie": "hn_sid=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict"}
        return {"Set-Cookie": "hn_sid=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Strict" % (token, SESSION_TTL)}

    def _token(self):
        c = self.headers.get("Cookie")
        if not c:
            return None
        try:
            ck = SimpleCookie()
            ck.load(c)
            if "hn_sid" in ck:
                return ck["hn_sid"].value
        except Exception:
            pass
        return None

    def _authed(self, touch=False):
        return session_check(self._token(), touch=touch)

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except Exception:
            n = 0
        if n <= 0 or n > 65536:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    def _same_origin(self):
        # 简单 CSRF 防护：要求自定义头 + JSON
        return self.headers.get("X-Requested-With") == "hinas-webui"

    # ---------- routes ----------
    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            html = read_file(INDEX_FILE, "<h1>missing index.html</h1>")
            self._send(200, html, "text/html; charset=utf-8")
            return
        if path == "/favicon.ico":
            self._send(204, b"", "image/x-icon")
            return
        if path == "/api/status":
            if not self._authed():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            self._json(200, {"ok": True, "data": status()})
            return
        if path == "/api/logs":
            if not self._authed():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            self._json(200, {"ok": True, "data": get_logs(80)})
            return
        if path == "/api/services":
            if not self._authed():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            self._json(200, {"ok": True, "data": list_services()})
            return
        if path == "/api/processes":
            if not self._authed():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            self._json(200, {"ok": True, "data": list_processes()})
            return
        if path == "/api/player/status":
            if not self._authed():
                self._json(401, {"ok": False, "error": "未登录"})
                return
            self._json(200, {"ok": True, "data": player_status()})
            return
        self._send(404, "not found", "text/plain; charset=utf-8")

    def do_POST(self):
        path = urlparse(self.path).path
        if not self._same_origin():
            self._json(403, {"ok": False, "error": "bad request"})
            return
        data = self._body()

        if path == "/api/auth/login":
            ip = self.client_address[0]
            now = time.time()
            with LOCK:
                rec = LOGIN_FAILS.get(ip, [0, now])
                if now - rec[1] > 60:
                    rec = [0, now]
                if rec[0] >= 6:
                    self._json(429, {"ok": False, "error": "尝试过于频繁，请 60 秒后再试"})
                    return
            user = str(data.get("username", "")).strip()
            pw = str(data.get("password", ""))
            # 只允许系统管理员 root：密码直接校验 /etc/shadow，与系统 root 密码实时同步
            if user != ADMIN_USER or not verify_system_password(pw):
                with LOCK:
                    rec = LOGIN_FAILS.get(ip, [0, now])
                    if now - rec[1] > 60:
                        rec = [0, now]
                    rec[0] += 1
                    LOGIN_FAILS[ip] = rec
                if user != ADMIN_USER:
                    self._json(401, {"ok": False, "error": "只能使用系统管理员账号 root 登录"})
                else:
                    self._json(401, {"ok": False, "error": "系统管理员密码错误"})
                return
            with LOCK:
                LOGIN_FAILS.pop(ip, None)
                # 清理已过期/空闲超时的旧会话
                for k in [k for k, v in SESSIONS.items()
                          if v["exp"] <= now or now - v["last"] > SESSION_IDLE]:
                    SESSIONS.pop(k, None)
                if len(SESSIONS) >= 64:
                    SESSIONS.clear()
                tok = secrets.token_urlsafe(32)
                SESSIONS[tok] = {"exp": now + SESSION_TTL, "last": now}
            self._json(200, {"ok": True, "idle_timeout": SESSION_IDLE}, headers=self._cookie(tok))
            return

        if path == "/api/auth/logout":
            tok = self._token()
            if tok:
                with LOCK:
                    SESSIONS.pop(tok, None)
            self._json(200, {"ok": True}, headers=self._cookie(clear=True))
            return

        if path == "/api/auth/touch":
            if not self._authed(touch=True):
                self._json(401, {"ok": False, "error": "未登录或登录已超时"})
                return
            self._json(200, {"ok": True, "idle_timeout": SESSION_IDLE})
            return

        if not self._authed(touch=True):
            self._json(401, {"ok": False, "error": "未登录"})
            return

        try:
            if path in ("/api/account/root", "/api/account/webui"):
                cur = str(data.get("current_password", ""))
                new_pw = str(data.get("new_password", ""))
                if not verify_system_password(cur):
                    self._json(400, {"ok": False, "error": "当前系统管理员（root）密码不正确"})
                    return
                if len(new_pw) < 8:
                    self._json(400, {"ok": False, "error": "新密码至少 8 位"})
                    return
                if new_pw == "ecoo1234":
                    self._json(400, {"ok": False, "error": "不能继续使用默认密码 ecoo1234"})
                    return
                if new_pw == cur:
                    self._json(400, {"ok": False, "error": "新密码不能与当前密码相同"})
                    return
                set_root_password(new_pw)
                with LOCK:
                    SESSIONS.clear()
                self._json(200, {"ok": True,
                                 "message": "系统管理员（root）密码已修改：网页登录、SSH、串口、HDMI 全部同步生效，请用新密码重新登录"})
                return

            if path == "/api/device/mac":
                sys_pw = str(data.get("system_password", ""))
                mac = str(data.get("mac", "")).strip().lower()
                if not verify_system_password(sys_pw):
                    self._json(400, {"ok": False, "error": "系统密码（root 登录密码）不正确"})
                    return
                if data.get("random"):
                    mac = random_local_mac()
                ok, msg = valid_mac(mac)
                if not ok:
                    self._json(400, {"ok": False, "error": msg})
                    return
                apply_ethaddr(mac)
                self._json(200, {"ok": True, "mac": mac, "random": bool(data.get("random")),
                                 "message": "MAC 已写入 p2 bootargs（ethaddr=%s），重启后生效" % mac,
                                 "reboot_required": True})
                return

            if path == "/api/device/hostname":
                name = str(data.get("hostname", "")).strip()
                if not re.fullmatch(r"[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?", name):
                    self._json(400, {"ok": False, "error": "主机名只能包含字母/数字/连字符，1-63 位"})
                    return
                set_hostname(name)
                self._json(200, {"ok": True, "message": "主机名已修改为 " + name})
                return

            if path == "/api/system/ssh":
                sys_pw = str(data.get("system_password", ""))
                want = bool(data.get("enabled"))
                if not verify_system_password(sys_pw):
                    self._json(400, {"ok": False, "error": "系统密码（root 登录密码）不正确"})
                    return
                ssh = detect_ssh(force=True)
                if not ssh["installed"] or not ssh["unit"]:
                    self._json(400, {"ok": False, "error": "系统未安装 SSH 服务端"})
                    return
                unit = ssh["unit"]
                if want:
                    subprocess.run(["/bin/systemctl", "enable", unit], capture_output=True, timeout=10)
                    r = subprocess.run(["/bin/systemctl", "start", unit], capture_output=True, text=True, timeout=15)
                else:
                    r = subprocess.run(["/bin/systemctl", "stop", unit], capture_output=True, text=True, timeout=15)
                    subprocess.run(["/bin/systemctl", "disable", unit], capture_output=True, timeout=10)
                if r.returncode != 0:
                    self._json(500, {"ok": False, "error": "SSH 服务操作失败: " +
                                 (r.stderr.decode("utf-8", "replace").strip()[:160] or "systemctl 返回错误")})
                    return
                new_ssh = detect_ssh(force=True)
                ok = new_ssh["active"] == want
                self._json(200 if ok else 500, {
                    "ok": ok,
                    "ssh": new_ssh,
                    "message": ("SSH 服务已开启" if want else "SSH 服务已关闭") if ok else "SSH 状态未按预期切换，请检查服务",
                })
                return

            if path == "/api/system/mmz":
                sys_pw = str(data.get("system_password", ""))
                if not verify_system_password(sys_pw):
                    self._json(400, {"ok": False, "error": "系统密码（root 登录密码）不正确"})
                    return
                raw_mb = data.get("mmz_mb")
                if isinstance(raw_mb, bool):
                    raw_mb = None
                try:
                    mb = int(raw_mb)
                except Exception:
                    mb = None
                if mb not in MMZ_TIERS:
                    self._json(400, {"ok": False, "error": "MMZ 档位只支持 256 / 128 / 64 / 32 MB"})
                    return
                active = read_active_mmz()
                configured = read_bootargs_mmz()
                if configured == mb:
                    msg = "MMZ 配置已是 %d MB" % mb
                    if active and active != mb:
                        msg += "（已写入 bootargs_1G，重启后生效）"
                    else:
                        msg += "，无需修改 bootargs_1G"
                    self._json(200, {"ok": True, "changed": False, "mmz": mb,
                                     "message": msg, "data": mmz_status()})
                    return
                apply_mmz(mb)
                info = next(t for t in MMZ_TIERS_INFO if t["mb"] == mb)
                active = read_active_mmz()
                need_reboot = bool(active and active != mb)
                if need_reboot:
                    msg = "MMZ 已写入 p2 bootargs_1G（%d MB），重启后生效；Linux 可用内存预计约 %d MB" % (mb, info["linux_mb"])
                    if mb == 32:
                        msg += "。注意：32 MB 档 MMZ 仅剩约 15 MB 余量，存在 HDMI 黑屏风险"
                else:
                    msg = "MMZ 已写入 p2 bootargs_1G（%d MB），与当前启动一致，无需重启" % mb
                self._json(200, {"ok": True, "changed": True, "mmz": mb, "need_reboot": need_reboot,
                                 "message": msg, "data": mmz_status()})
                return

            if path == "/api/system/reboot":
                delayed_action(["/bin/systemctl", "reboot"])
                self._json(200, {"ok": True, "message": "系统即将重启"})
                return

            if path == "/api/system/poweroff":
                delayed_action(["/bin/systemctl", "poweroff"])
                self._json(200, {"ok": True, "message": "系统即将关机"})
                return

            if path == "/api/player/start":
                try:
                    st = start_player(data.get("url", ""))
                except ValueError as e:
                    self._json(400, {"ok": False, "error": str(e)})
                    return
                except RuntimeError as e:
                    self._json(500, {"ok": False, "error": str(e)})
                    return
                self._json(200, {"ok": True, "message": "播放器已启动，HDMI 正在接管显示", "data": st})
                return

            if path == "/api/player/stop":
                st, was_active, tty_ok = stop_player()
                if tty_ok:
                    msg = "已关闭播放，HDMI 已恢复 tty1 终端显示" if was_active else "当前没有正在播放的内容，HDMI 显示 tty1 终端"
                else:
                    msg = "播放已停止，但 tty1 终端镜像（fbvc.service）恢复失败，请检查服务"
                self._json(200 if tty_ok else 500, {"ok": tty_ok, "message": msg, "data": st})
                return

        except Exception as e:
            self._json(500, {"ok": False, "error": str(e)[:300]})
            return

        self._json(404, {"ok": False, "error": "not found"})


def main():
    global _PLAYER_PROC
    os.makedirs(BASE_DIR, exist_ok=True)
    reconcile_player()
    srv = Server((HOST, PORT), Handler)
    try:
        srv.serve_forever(poll_interval=1.0)
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        # WebUI 退出时若还在播放，结束播放器并恢复 TTY
        try:
            with PLAYER_LOCK:
                if _terminate_player_locked():
                    _ensure_fbvc()
        except Exception:
            pass


if __name__ == "__main__":
    main()