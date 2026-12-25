#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
hinas-player —— 海纳思 HDMI 自研播放器（由 WebUI「播放地址 / 投屏链接」控制）

工作方式：
  1. WebUI 先把播放地址写入 /run/hinas-player/request.json，并停止 fbvc.service（释放 /dev/fb0）；
  2. 本进程启动 ffmpeg（静态 aarch64 解码后端）把 URL 解码/缩放为 1920x1080 BGRA 原始帧；
  3. 本进程直接把帧写入 /dev/fb0（Hi3798 hifb，虚拟 1920x2160，可见 1920x1080）；
  4. 无论正常播完、出错、收到 SIGTERM，还是 WebUI 服务退出（PR_SET_PDEATHSIG），
     本进程都会在退出前自动 `systemctl start fbvc.service`，让 HDMI 恢复 tty1 终端画面。

状态：/run/hinas-player/status.json（tmpfs，不写 eMMC）
"""
import ctypes
import json
import mmap
import os
import re
import signal
import subprocess
import sys
import time

FB_PATH = "/dev/fb0"
FB_W, FB_H, FB_VROWS = 1920, 1080, 2160
FB_BPP = 4
FRAME_BYTES = FB_W * FB_H * FB_BPP
FONT_PATH = "/usr/local/lib/fbvc/font8x16.bin"
FFMPEG = "/opt/hinas-player/bin/ffmpeg"
RUN_DIR = "/run/hinas-player"
REQ_FILE = os.path.join(RUN_DIR, "request.json")
STATUS_FILE = os.path.join(RUN_DIR, "status.json")
LOG_FILE = os.path.join(RUN_DIR, "ffmpeg.log")
FBVC_UNIT = "fbvc.service"
SYSTEMCTL = "/bin/systemctl"
MSG_FPS_LOG_INTERVAL = 1.0


class StopRequest(Exception):
    pass


def _on_signal(signum, frame):
    raise StopRequest()


def write_status(st):
    tmp = STATUS_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False)
        os.replace(tmp, STATUS_FILE)
    except Exception:
        pass


class Screen:
    """直接绘制 /dev/fb0 的极简 framebuffer 屏幕。"""

    def __init__(self):
        self.fd = os.open(FB_PATH, os.O_RDWR)
        self.mm = mmap.mmap(self.fd, FB_W * FB_VROWS * FB_BPP)
        try:
            with open(FONT_PATH, "rb") as f:
                self.font = f.read()
        except Exception:
            self.font = b""

    def fill(self, rgb=(13, 17, 23)):
        r, g, b = rgb
        px = bytes((b, g, r, 255))
        self.mm[0:FRAME_BYTES] = px * (FB_W * FB_H)

    def text_center(self, text, y, scale=2, fg=(230, 237, 243)):
        if not self.font:
            return
        cw, ch = 8 * scale, 16 * scale
        text = text[:max(1, FB_W // cw)]
        x0 = (FB_W - len(text) * cw) // 2
        fg_px = bytes((fg[2], fg[1], fg[0], 255))
        glyph_count = len(self.font) // 16
        for idx, chx in enumerate(text):
            code = ord(chx)
            if code >= glyph_count:
                code = ord("?")
            glyph = self.font[code * 16:code * 16 + 16]
            cx = x0 + idx * cw
            for row, src in enumerate(glyph):
                if not src:
                    continue
                for bit in range(8):
                    if (src >> (7 - bit)) & 1:
                        px_x = cx + bit * scale
                        for dy in range(scale):
                            off = ((y + row * scale + dy) * FB_W + px_x) * FB_BPP
                            for dx in range(scale):
                                self.mm[off + dx * FB_BPP:off + dx * FB_BPP + 4] = fg_px

    def blit_center(self, mv, w, h):
        """把 w*h 的 BGRA 帧居中写到 1920x1080 可见区（不放大，周围保持黑边）。"""
        mm = self.mm
        if w == FB_W and h == FB_H:
            # 1080p 全屏：整块连续拷贝为 MMAP 写入，单次 8MB memcpy
            mm[0:FRAME_BYTES] = mv
            return
        x0 = (FB_W - w) // 2
        y0 = (FB_H - h) // 2
        lb = w * FB_BPP
        for row in range(h):
            off = ((y0 + row) * FB_W + x0) * FB_BPP
            src = row * lb
            mm[off:off + lb] = mv[src:src + lb]

    def close(self):
        try:
            self.mm.close()
        except Exception:
            pass
        try:
            os.close(self.fd)
        except Exception:
            pass


def show_message(screen, lines):
    """在 HDMI 上显示居中提示（8x16 ASCII 点阵，放大 scale 倍）。"""
    try:
        screen.fill()
        line_h = 64
        y0 = (FB_H - len(lines) * line_h) // 2
        for i, (txt, scale) in enumerate(lines):
            screen.text_center(txt, y0 + i * line_h, scale)
    except Exception:
        pass


def fbvc_active():
    try:
        r = subprocess.run([SYSTEMCTL, "is-active", FBVC_UNIT],
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=6)
        return r.stdout.decode("utf-8", "replace").strip() == "active"
    except Exception:
        return False


def restore_tty():
    """关闭播放后恢复 fbvc（把 tty1 重新镜像到 HDMI）。"""
    for _ in range(3):
        try:
            subprocess.run([SYSTEMCTL, "start", FBVC_UNIT],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        except Exception:
            pass
        for _ in range(10):
            if fbvc_active():
                return True
            time.sleep(0.2)
    return False


def tail_log(n=300):
    try:
        with open(LOG_FILE, "rb") as f:
            data = f.read()
        text = data.decode("utf-8", "replace").strip()
        # 只取最后几行有意义的错误
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        return " / ".join(lines[-3:])[:n]
    except Exception:
        return ""


def main():
    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    # 父进程（WebUI server）退出时内核给本进程发 SIGTERM，确保恢复 tty
    try:
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        libc.prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG = 1
        if os.getppid() == 1:
            return 1
    except Exception:
        pass

    os.makedirs(RUN_DIR, exist_ok=True)
    try:
        with open(REQ_FILE, "r", encoding="utf-8") as f:
            url = str(json.load(f).get("url", "")).strip()
    except Exception:
        url = ""

    started = time.time()
    state = {
        "state": "starting", "url": url, "pid": os.getpid(), "ffmpeg_pid": 0,
        "message": "正在连接播放地址…", "frames": 0, "fps": 0.0,
        "elapsed": 0, "started_at": started, "tty_restored": False,
        "width": 0, "height": 0,
    }
    write_status(state)

    screen = None
    proc = None
    logf = None
    buf = None
    mv = None
    frames = 0
    t_first = None
    last_report = 0.0
    outcome = "error"
    outcome_msg = "播放器异常退出"

    try:
        screen = Screen()
        show_message(screen, [
            ("HINAS HDMI PLAYER", 3),
            ("CONNECTING ...", 2),
            (url, 1),
        ])
        if not url:
            raise RuntimeError("缺少播放地址")
        if not os.path.exists(FFMPEG):
            raise RuntimeError("未找到解码器 /opt/hinas-player/bin/ffmpeg")

        # 关键优化：软件解码只做「缩小到不超过 1920x1080」+ YUV→BGRA 转换，绝不做 720p→1080p 放大
        # （实测 4xA53 上放大到 1080p 仅 ~11fps；原分辨率转换 720p 可达 ~50fps、1080p ~22fps）。
        # 实际帧按原分辨率居中写入 1920x1080 帧缓冲，周围留黑边；超过 1080p 的源才等比缩小。
        vf = (r"scale=w=min(iw\,1920):h=min(ih\,1080):force_original_aspect_ratio=decrease:"
              r"flags=fast_bilinear,format=bgra")
        cmd = [
            FFMPEG, "-hide_banner", "-loglevel", "info", "-nostats", "-nostdin",
            "-rw_timeout", "20000000", "-re", "-fflags", "+discardcorrupt",
            "-probesize", "2000000", "-analyzeduration", "3000000",
            "-user_agent", "Mozilla/5.0 (Linux; aarch64) hinas-player/1.0",
            "-i", url,
            "-an", "-sn", "-dn",
            "-vf", vf, "-pix_fmt", "bgra", "-f", "rawvideo", "pipe:1",
        ]
        logf = open(LOG_FILE, "wb")
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=logf)
        state["ffmpeg_pid"] = proc.pid

        # 从 ffmpeg 日志解析实际输出分辨率（Output #0 的 rawvideo 行）
        out_w = out_h = 0
        dim_deadline = time.time() + 25
        while time.time() < dim_deadline:
            if proc.poll() is not None:
                break
            try:
                with open(LOG_FILE, "r", encoding="utf-8", errors="replace") as lf:
                    m = re.search(r"Video: rawvideo.*?(\d{2,5})x(\d{2,5})", lf.read(), re.S)
            except Exception:
                m = None
            if m:
                out_w, out_h = int(m.group(1)), int(m.group(2))
                break
            time.sleep(0.1)
        if not out_w or not out_h:
            if proc.poll() is not None:
                detail = tail_log()
                raise RuntimeError("无法播放该地址：%s" % (detail or "解码器提前退出"))
            raise RuntimeError("连接超时：25 秒内未获取到视频画面，请检查网络或播放地址")
        if out_w > FB_W or out_h > FB_H or out_w < 16 or out_h < 16:
            raise RuntimeError("视频输出分辨率异常：%dx%d" % (out_w, out_h))

        frame_bytes = out_w * out_h * FB_BPP
        state["width"] = out_w
        state["height"] = out_h
        screen.fill()
        buf = bytearray(frame_bytes)
        mv = memoryview(buf)
        playing_msg = ("播放中 · 全屏 1920×1080" if (out_w == FB_W and out_h == FB_H)
                       else "播放中 · %d×%d 居中显示" % (out_w, out_h))

        while True:
            got = 0
            while got < frame_bytes:
                r = proc.stdout.readinto(mv[got:])
                if not r:
                    break
                got += r
            if got < frame_bytes:
                break
            screen.blit_center(mv, out_w, out_h)
            frames += 1
            now = time.time()
            if frames == 1:
                t_first = now
                state["state"] = "playing"
                state["message"] = playing_msg
                state["ffmpeg_pid"] = proc.pid
                state["elapsed"] = int(now - started)
                write_status(state)
                last_report = now
            elif now - last_report >= MSG_FPS_LOG_INTERVAL:
                last_report = now
                state["frames"] = frames
                state["fps"] = round(frames / max(0.001, now - t_first), 1)
                state["elapsed"] = int(now - started)
                write_status(state)

        # 输出结束：等待 ffmpeg 退出
        rc = proc.poll()
        if rc is None:
            try:
                rc = proc.wait(timeout=5)
            except Exception:
                rc = proc.poll()
        if rc == 0 and frames > 0:
            outcome = "finished"
            outcome_msg = "播放结束，HDMI 已恢复终端显示"
        elif frames > 0:
            outcome = "error"
            detail = tail_log()
            outcome_msg = "播放中断（解码器退出码 %s）%s" % (rc, ("：" + detail) if detail else "")
        else:
            outcome = "error"
            detail = tail_log()
            outcome_msg = "无法播放该地址：%s" % (detail or "未读取到视频帧（链接无效、超时或非视频）")

    except StopRequest:
        outcome = "stopped"
        outcome_msg = "已停止播放，HDMI 已恢复终端显示"
    except Exception as e:
        outcome = "error"
        outcome_msg = str(e)[:300]
    finally:
        # 清理阶段不再响应信号，避免打断恢复 tty
        try:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            signal.signal(signal.SIGINT, signal.SIG_IGN)
        except Exception:
            pass
        if proc is not None:
            # 关键：先关闭读端管道，让正在阻塞写 pipe 的 ffmpeg 立即收到 EPIPE/SIGPIPE 退出，
            # 否则 ffmpeg 可能卡在写满的管道里直到超时（关闭延迟 3 秒以上）
            try:
                if proc.stdout:
                    proc.stdout.close()
            except Exception:
                pass
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=1.0)
                    except Exception:
                        proc.kill()
                        try:
                            proc.wait(timeout=1.0)
                        except Exception:
                            pass
            except Exception:
                pass
        if logf is not None:
            try:
                logf.close()
            except Exception:
                pass
        if mv is not None:
            try:
                mv.release()
            except Exception:
                pass
        if screen is not None:
            screen.close()
        now = time.time()
        tty_ok = restore_tty()
        state["state"] = outcome
        state["message"] = outcome_msg if tty_ok else (outcome_msg + "（TTY 恢复失败，请检查 fbvc.service）")
        state["frames"] = frames
        if t_first:
            state["fps"] = round(frames / max(0.001, now - t_first), 1)
        state["elapsed"] = int(now - started)
        state["ffmpeg_pid"] = 0
        state["pid"] = 0
        state["tty_restored"] = tty_ok
        write_status(state)
    return 0 if outcome in ("finished", "stopped") else 2


if __name__ == "__main__":
    sys.exit(main())