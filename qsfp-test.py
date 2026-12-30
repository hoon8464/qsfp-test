#!/usr/bin/env python3
"""QSFP 케이블 테스트 - DGX Spark / GB10 두 대를 케이블로 직접 연결한 상태에서 사용.

  장비 A:  sudo python3 qsfp-test.py server
  장비 B:  sudo python3 qsfp-test.py client
  한 대만: sudo python3 qsfp-test.py check

테스트용 IP(10.254.200.x, 10.254.201.x)는 실행 중에만 붙였다가 종료할 때 제거합니다.
"""
import argparse
import datetime
import glob
import ipaddress
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time

VERSION = 5
SYS = "/sys/class/net"
PROC = "/proc/sys/net/ipv4/conf"
NETS = ["10.254.200", "10.254.201"]     # 논리 인터페이스(rail)마다 하나씩, /30
CTRL_PORT = 18600                       # 두 장비의 스크립트끼리 대화하는 TCP 포트
PERF_PORT = 18610

# 링크 속도(Gb/s) 에 대한 비율. 200G 이면 175 / 60 Gb/s
PASS_RATIO = 0.875      # 한 방향 합계 합격 기준. 200G 에서 NVIDIA 문서의 실측 예는 189.85
SLOW_RATIO = 0.3        # 이보다 느리면 핫플러그 감속(약 1/8 속도) 의심
WARN_BER = 1e-5         # FEC 보정 전 비트 오류율. RS-FEC 한계는 약 2.4e-4
LATE_NIC_SEC = 300

# 늘어나면 안 되는 카운터: FEC 로도 고치지 못했거나, 링크가 끊긴 경우
BAD = ["rx_crc_errors_phy", "rx_symbol_err_phy", "rx_pcs_symbol_err_phy",
       "rx_in_range_len_errors_phy", "link_down_events_phy"]
CORRECTED = "rx_corrected_bits_phy"
# 판정에는 쓰지 않는 참고용. 신호는 정상인데 전송이 실패할 때 원인을 좁히는 데 쓴다
FLOW = ["rx_discards_phy", "tx_discards_phy", "rx_out_of_buffer", "rx_pause_ctrl_phy", "tx_pause_ctrl_phy"]
RDMA_HW = ["local_ack_timeout_err", "packet_seq_err", "out_of_sequence", "rnr_nak_retry_err",
           "roce_adp_retrans", "out_of_buffer"]
LANES = [f"rx_err_lane_{i}_phy" for i in range(4)]

LOG = None
RESULTS = []


def say(text=""):
    print(text, flush=True)
    if LOG:
        LOG.write(text + "\n")
        LOG.flush()


def report(status, name, detail):
    RESULTS.append(status)
    say(f"  [{status:4}] {name}: {detail}")


def die(text):
    sys.exit(f"\n오류: {text}")


def run(*cmd):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
        return p.returncode, p.stdout + p.stderr
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)


def read(path, default=""):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


# ---------------------------------------------------------------- 인터페이스 찾기

def find_nics():
    """ConnectX 인터페이스 목록. port = PCI function 번호 = 물리 QSFP 포트."""
    nics = []
    for path in sorted(glob.glob(f"{SYS}/*")):
        dev = os.path.realpath(f"{path}/device")
        if os.path.basename(os.path.realpath(f"{dev}/driver")) != "mlx5_core":
            continue
        rdma = sorted(glob.glob(f"{dev}/infiniband/*"))
        pci = os.path.basename(dev)
        if rdma and re.fullmatch(r"[0-9a-f]+:[0-9a-f]+:[0-9a-f]+\.\d", pci):
            nics.append({"if": os.path.basename(path), "rdma": os.path.basename(rdma[0]),
                         "pci": pci, "port": int(pci[-1])})
    return sorted(nics, key=lambda n: n["pci"])


def carrier(nic):
    return read(f"{SYS}/{nic['if']}/carrier") == "1"


def pick_rails(port, undo):
    nics = find_nics()
    if not nics:
        die("ConnectX(mlx5) 네트워크 장치를 찾지 못했습니다.\n"
            "  QSFP 케이블이 양쪽에 꽂혀 있는지 확인하고, 꽂은 채로 재부팅해 보세요.\n"
            "  (DGX Spark 는 케이블이 없으면 장치 자체가 목록에서 사라질 수 있습니다)")
    for n in nics:
        if not int(read(f"{SYS}/{n['if']}/flags", "0x0"), 16) & 1:
            run("ip", "link", "set", n["if"], "up")
            undo.append(["ip", "link", "set", n["if"], "down"])
    for _ in range(20):
        if any(carrier(n) and port in (None, n["port"]) for n in nics):
            time.sleep(1)       # 같은 포트의 나머지 인터페이스가 올라올 시간
            break
        time.sleep(0.5)
    say("QSFP 인터페이스")
    for n in nics:
        say(f"  포트{n['port']}  {n['if']:16} {n['rdma']:14} {n['pci']}  "
            f"{'연결됨' if carrier(n) else '연결 안 됨'}")
    up = sorted({n["port"] for n in nics if carrier(n)})
    if port is None:
        if len(up) > 1:
            die(f"케이블이 여러 포트에 연결되어 있습니다. --port {up[0]} 처럼 하나를 지정하세요.")
        port = up[0] if up else None
    if port not in up:
        die("링크가 올라온 포트가 없습니다. 케이블 양 끝과 상대 장비 전원을 확인하세요.\n"
            "  계속 이러면 케이블을 꽂은 채로 두 장비를 재부팅한 뒤 다시 실행하세요.")
    rails = [n for n in nics if n["port"] == port and carrier(n)]
    return rails[:2]


# ---------------------------------------------------------------- 상태 점검

def counters(nic):
    out = run("ethtool", "-S", nic["if"])[1]
    return {k: int(v) for k, v in re.findall(r"^\s*(\w+_phy): (\d+)", out, re.M)}


def check_node(rails, want):
    """링크/케이블/PCIe 상태. [상태, 항목, 내용] 목록."""
    res = []
    n = rails[0]
    if len(rails) == 2:
        res.append(["PASS", "논리 인터페이스", " + ".join(r["if"] for r in rails)])
    else:
        res.append(["FAIL", "논리 인터페이스", f"{n['if']} 하나만 연결됨 (정상은 2개)"])
    for r in rails:
        speed = int(read(f"{SYS}/{r['if']}/speed", "0") or 0)
        lanes = re.search(r"^\s*Lanes: (\d+)", run("ethtool", r["if"])[1], re.M)
        res.append(["PASS" if speed == want * 1000 else "FAIL", f"링크 속도 {r['if']}",
                    f"{speed // 1000} Gb/s" + (f", 레인 {lanes.group(1)}개" if lanes else "")
                    + ("" if speed == want * 1000 else f" (기준 {want}. 케이블 규격이 다르면 --speed 로 지정)")])
        dev = f"{SYS}/{r['if']}/device"
        gts, width = read(f"{dev}/current_link_speed"), read(f"{dev}/current_link_width")
        ok = gts.startswith("32") and width == "4"
        res.append(["PASS" if ok else "WARN", f"PCIe {r['if']}",
                    f"{gts} x{width}" + ("" if ok else " (정상은 32.0 GT/s x4)")])

    try:
        born = time.time() - os.stat(f"{SYS}/{n['if']}").st_ctime
        late = float(read("/proc/uptime", "0").split()[0]) - born
        if late > LATE_NIC_SEC:
            res.append(["INFO", "핫플러그(추정)", f"부팅 {late / 60:.0f}분 뒤에 NIC 가 나타난 듯함. "
                        "켜진 상태에서 케이블을 꽂았다면 재부팅 필요 (송신이 약 1/8 속도로 떨어짐)"])
    except OSError:
        pass

    out = run("ethtool", "--show-fec", n["if"])[1]
    m = re.search(r"Active FEC encodings?: *(.+)", out)
    res.append(["INFO", "FEC", m.group(1).strip() if m else "읽지 못함"])

    out = run("ethtool", "-m", n["if"])[1]
    info = []
    for label, key in [("제조사", "Vendor name"), ("품번", "Vendor PN"), ("S/N", "Vendor SN"),
                       ("길이", r"(?:Length \(Copper[^)]*\)|Cable assembly length|Length \(Copper or Active cable\))"),
                       ("온도", "Module temperature")]:
        m = re.search(rf"^\s*{key}\s*: *(.+)$", out, re.M)
        if m and m.group(1).strip():
            info.append(f"{label} {m.group(1).strip()}")
    res.append(["INFO", "케이블 정보(EEPROM)", ", ".join(info) or "읽지 못함"])
    return res


def judge_counters(before, after, seconds, speed):
    """테스트 전후 카운터 차이로 케이블 신호 품질 판정."""
    res = []
    have = [k for k in BAD if k in before and k in after]
    delta = {k: after[k] - before[k] for k in have}
    bad = {k: v for k, v in delta.items() if v}
    if not have:
        res.append(["WARN", "오류 카운터", "ethtool 에서 읽지 못함"])
    elif bad:
        res.append(["FAIL", "오류 카운터", ", ".join(f"{k} {v:+d}" for k, v in bad.items())])
    else:
        res.append(["PASS", "오류 카운터", f"증가 없음 ({len(have)}종 확인)"])
    if CORRECTED in before and CORRECTED in after:
        fixed = after[CORRECTED] - before[CORRECTED]
        ber = fixed / (seconds * speed * 1e6)
        lanes = [after[k] - before[k] for k in LANES if k in before and k in after]
        if after[CORRECTED] == 0:       # 아주 깨끗한 것인지, 장비가 기록하지 않는 것인지 구분 불가
            res.append(["INFO", "FEC 보정 전 오류율(BER)", "판정 안 함: 보정 카운터 누적값이 0 "
                        "(장비가 기록하지 않는 것일 수 있음)"])
            return res
        res.append(["PASS" if 0 <= ber < WARN_BER else "WARN", "FEC 보정 전 오류율(BER)",
                    f"{ber:.1e} (보정 {fixed} bit / {seconds:.0f}초"
                    + (f", 레인별 {lanes}" if lanes else "") + ")"])
    else:
        res.append(["INFO", "FEC 보정 전 오류율(BER)", "이 장비에서는 카운터를 읽지 못함"])
    return res


# ---------------------------------------------------------------- 테스트용 IP

class TempNetwork:
    """테스트용 IP 를 붙이고, 끝나면 원래대로 되돌린다."""

    def __init__(self, rails, me, undo):
        self.rails, self.me, self.undo = rails, me, undo
        self.stop = threading.Event()
        self.lost = 0           # 테스트 중 IP 가 지워진 횟수
        self.check_conflict()
        self.pause_nm()
        for r in rails:
            # 두 인터페이스가 같은 선에 물려 있어, 서로의 ARP 에 대신 답하지 않게 한다
            for key, val in (("arp_ignore", "1"), ("arp_announce", "2")):
                path = f"{PROC}/{r['if']}/{key}"
                old = read(path)
                if old and old != val:
                    self.write(path, val)
                    undo.append((path, old))
        for r, net in zip(rails, NETS):
            undo.append(["ip", "addr", "del", f"{net}.{me}/30", "dev", r["if"]])
        self.assign(first=True)
        self.thread = threading.Thread(target=self.keep, daemon=True)
        self.thread.start()

    def pause_nm(self):
        """NetworkManager 는 DHCP 응답이 없으면 45초마다 IP 를 전부 지운다. 테스트 동안만 손을 떼게 한다."""
        if not shutil.which("nmcli"):
            return
        states = dict(x.split(":", 1) for x in
                      run("nmcli", "-t", "-f", "DEVICE,STATE", "device")[1].splitlines() if ":" in x)
        paused = False
        for r in self.rails:
            if states.get(r["if"], "unmanaged") == "unmanaged":
                continue
            self.undo.append(["nmcli", "device", "set", r["if"], "managed", "yes"])
            rc, out = run("nmcli", "device", "set", r["if"], "managed", "no")
            if rc:
                say(f"  주의: NetworkManager 를 멈추지 못했습니다 ({r['if']}): {out.strip()}")
            paused = True
        if not paused:
            return
        time.sleep(2)           # 기존 IP 정리가 끝날 시간
        for r in self.rails:
            run("ip", "link", "set", r["if"], "up")
        for _ in range(40):
            if all(carrier(r) for r in self.rails):
                return
            time.sleep(0.5)
        die("NetworkManager 를 멈춘 뒤 링크가 다시 올라오지 않았습니다. 재부팅 후 다시 시도하세요.")

    @staticmethod
    def write(path, val):
        with open(path, "w") as f:
            f.write(val)

    def check_conflict(self):
        try:
            routes = json.loads(run("ip", "-j", "-4", "route")[1] or "[]")
        except ValueError:
            return
        mine = {r["if"] for r in self.rails}
        for rt in routes:
            if rt.get("dst") == "default":
                continue
            dst = ipaddress.ip_network(rt["dst"], strict=False)
            for net in NETS:
                test = ipaddress.ip_network(f"{net}.0/30")
                if dst.overlaps(test) and not (dst == test and rt.get("dev") in mine):
                    die(f"테스트용 IP 대역 {test} 이(가) 기존 네트워크 {dst} ({rt.get('dev')}) 와 겹칩니다.\n"
                        "  스크립트 위쪽 NETS 값을 두 장비 모두 같은 다른 대역으로 바꾸세요.")

    def assign(self, first=False):
        for r, net in zip(self.rails, NETS):
            rc, out = run("ip", "addr", "replace", f"{net}.{self.me}/30", "dev", r["if"])
            if first and rc:
                die(f"{r['if']} 에 IP 를 붙이지 못했습니다: {out.strip()}")

    def keep(self):     # 다른 프로그램이 IP 를 지우면 기록하고 다시 붙인다
        while not self.stop.wait(1):
            for r, net in zip(self.rails, NETS):
                rc, out = run("ip", "-4", "-o", "addr", "show", "dev", r["if"])
                if rc or f" {net}.{self.me}/30 " not in out:
                    self.lost += 1
                    self.assign()

    def close(self):
        self.stop.set()
        self.thread.join(timeout=5)


def cleanup(undo):
    for item in reversed(undo):
        if isinstance(item, tuple):
            try:
                TempNetwork.write(*item)
            except OSError:
                pass
        else:
            run(*item)
    undo.clear()


# ---------------------------------------------------------------- RDMA 대역폭

class Node:
    """한 장비에서 하는 일. client 는 직접, 상대 장비 것은 TCP 로 호출한다."""

    def __init__(self, rails, me, net):
        self.rails, self.me, self.net = rails, me, net
        self.procs = []

    def info(self, want=200):
        return {"version": VERSION, "host": socket.gethostname(), "rails": len(self.rails),
                "checks": check_node(self.rails, int(want)),
                "speed": int(read(f"{SYS}/{self.rails[0]['if']}/speed", "0") or 0)}

    def lost(self):
        return self.net.lost

    def count(self):
        return counters(self.rails[0])

    def flow(self):
        """rail 별 패킷 폐기/재전송 카운터."""
        res = {}
        for i, n in enumerate(self.rails):
            out = run("ethtool", "-S", n["if"])[1]
            for k, v in re.findall(r"^\s*(\w+): (\d+)", out, re.M):
                if k in FLOW:
                    res[f"rail{i} {k}"] = int(v)
            for k in RDMA_HW:
                v = read(f"{SYS}/{n['if']}/device/infiniband/{n['rdma']}/ports/1/hw_counters/{k}")
                if v.isdigit():
                    res[f"rail{i} {k}"] = int(v)
        return res

    def start(self, role, rails, seconds, both, base):
        """ib_write_bw 를 rail 마다 하나씩 동시에 실행. 데이터는 send -> recv 로 흐른다."""
        self.kill()
        peer = 3 - self.me
        for i in range(int(rails)):
            cmd = ["ib_write_bw", "-R", "-F", "-d", self.rails[i]["rdma"], "-i", "1",
                   "-p", str(int(base) + i), "-s", "65536", "-q", "4", "-D", str(int(seconds)),
                   "--report_gbits"]
            if both:
                cmd.append("-b")
            if role == "send":
                cmd.append(f"{NETS[i]}.{peer}")
            self.procs.append(subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                               stderr=subprocess.PIPE, text=True))
        self.started = time.time()
        return True

    def wait(self, seconds):
        """rail 마다 [Gb/s, 오류 메시지, 실행된 시간(초)]."""
        limit = int(seconds) + 20
        ended = {}
        while len(ended) < len(self.procs) and time.time() - self.started < limit:
            for i, p in enumerate(self.procs):
                if i not in ended and p.poll() is not None:
                    ended[i] = time.time() - self.started
            time.sleep(0.2)
        res = []
        for i, p in enumerate(self.procs):
            if i not in ended:
                p.kill()
            out, err = p.communicate()
            rows = re.findall(r"^\s*65536\s+\d+\s+[\d.]+\s+([\d.]+)\s+[\d.]+", out, re.M)
            if i in ended and p.returncode == 0 and rows:
                res.append([float(rows[-1]), "", ended[i]])
                continue
            why = f"종료 코드 {p.returncode}" if i in ended else "시간 초과(응답 없음)"
            # 오류 내용은 stderr 에 있다. 표준 출력은 비어 있을 때만 참고용으로 붙인다
            lines = [x.strip() for x in (err.strip() or out).splitlines() if x.strip(" -")]
            if rows:
                why += f" / 데이터 전송은 {rows[-1]} Gb/s 로 끝났고 마무리 단계에서 실패"
            res.append([0.0, " / ".join([why] + lines[-6:]), ended.get(i, limit)])
        self.procs = []
        return res

    def kill(self):
        """남은 프로세스를 끝낸다. rail 마다 그 전의 상태를 돌려준다."""
        res = []
        for p in self.procs:
            code = p.poll()
            if code is None:
                p.kill()
            err = [x.strip() for x in p.communicate()[1].splitlines() if x.strip(" -")]
            res.append(" / ".join(["계속 실행 중이었음" if code is None else f"종료 코드 {code}"] + err[-4:]))
        self.procs = []
        return res


OPS = ("info", "count", "flow", "lost", "start", "wait", "kill")


class Remote:
    def __init__(self, sock):
        self.f = sock.makefile("rw", encoding="utf-8")

    def __getattr__(self, op):
        def call(*args):
            self.f.write(json.dumps([op, args]) + "\n")
            self.f.flush()
            line = self.f.readline()
            if not line:
                raise ConnectionError("상대 장비와 연결이 끊어졌습니다")
            ok, value = json.loads(line)
            if not ok:
                raise RuntimeError(f"상대 장비 오류: {value}")
            return value
        return call


def serve(node):
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((f"{NETS[0]}.{node.me}", CTRL_PORT))   # QSFP 케이블 쪽에서만 접속 가능
    srv.listen(1)
    say("\n대기 중입니다. 상대 장비에서 실행하세요:  sudo python3 qsfp-test.py client")
    say("끝내려면 Ctrl+C")
    while True:
        sock, addr = srv.accept()
        sock.settimeout(3600 * 24)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 20)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 5)
        say(f"\n{time.strftime('%H:%M:%S')} 테스트 시작 ({addr[0]})")
        try:
            with sock, sock.makefile("rw", encoding="utf-8") as f:
                for line in f:
                    try:
                        op, args = json.loads(line)
                        if op not in OPS:
                            raise ValueError(f"알 수 없는 명령 {op}")
                        answer = [True, getattr(node, op)(*args)]
                    except Exception as e:      # 상대에게 알려주고 계속 대기
                        answer = [False, f"{type(e).__name__}: {e}"]
                    f.write(json.dumps(answer) + "\n")
                    f.flush()
        except OSError as e:
            say(f"  연결 끊김: {e}")
        node.kill()
        say(f"{time.strftime('%H:%M:%S')} 테스트 끝. 결과는 client 화면에 있습니다. 다시 대기 중 (Ctrl+C 로 종료)")


def connect():
    addr = (f"{NETS[0]}.1", CTRL_PORT)
    say(f"\nserver({addr[0]}) 에 연결 중...")
    err = None
    for _ in range(15):
        try:
            sock = socket.create_connection(addr, timeout=2)
            sock.settimeout(None)
            return Remote(sock)
        except OSError as e:
            err = e
            time.sleep(1)
    die(f"server 에 연결하지 못했습니다 ({err}).\n"
        "  1) 상대 장비에서 'sudo python3 qsfp-test.py server' 가 대기 중인지\n"
        f"  2) 상대 장비 방화벽(sudo ufw status)이 TCP {CTRL_PORT} 을 막지 않는지 확인하세요.")


def bandwidth(sender, receiver, rails, seconds, both, base):
    for attempt in range(2):
        port = base + attempt * 2
        receiver.start("recv", rails, seconds, both, port)
        time.sleep(2)           # 수신 쪽이 준비될 시간
        sender.start("send", rails, seconds, both, port)
        res = sender.wait(seconds)
        if any(err for _, err, _ in res):
            time.sleep(1)       # 수신 쪽이 스스로 끝날 시간
        rx = receiver.kill()
        # 시작하자마자 전부 실패한 경우만 다시 시도. 도중에 끊긴 것은 케이블 문제일 수 있어 그대로 보고한다
        if attempt or not all(err and sec < 5 for _, err, sec in res):
            break
        say(f"  시작 실패, 한 번 다시 시도합니다: {res[0][1]}")
    return res, rx


def client(node, args):
    peer = connect()
    here = node.info(args.speed)
    try:
        there = peer.info(args.speed)
    except RuntimeError:        # 옛 버전은 속도 인자를 모른다
        there = {"version": None}
    if there["version"] != VERSION:
        die("두 장비의 스크립트 버전이 다릅니다. 양쪽 모두 새로 받아 주세요.")
    names = {"local": f"client {here['host']}", "peer": f"server {there['host']}"}

    say("\n[1] 링크와 케이블 상태")
    for who, info in (("local", here), ("peer", there)):
        say(f" {names[who]}")
        for r in info["checks"]:
            report(*r)

    rails = min(here["rails"], there["rails"])
    t0 = time.time()
    before = node.count(), peer.count()
    lost = node.lost(), peer.lost()

    say(f"\n[2] ping (rail {rails}개)")
    for i in range(rails):
        out = run("ping", "-c", "200", "-i", "0.01", "-W", "1", "-s", "1400", "-M", "do",
                  f"{NETS[i]}.{3 - node.me}")[1]
        loss = re.search(r"([\d.]+)% packet loss", out)
        rtt = re.search(r"= [\d.]+/([\d.]+)/", out)
        loss = float(loss.group(1)) if loss else 100.0
        report("PASS" if loss == 0 else "FAIL", f"{NETS[i]}.{3 - node.me}",
               f"손실 {loss:g}%" + (f", 평균 왕복 {rtt.group(1)} ms" if rtt else ""))

    say(f"\n[3] RDMA 대역폭 (항목당 {args.time}초, rail {rails}개 동시)")
    slow = []
    limit = args.speed * PASS_RATIO
    tests = [("client → server", node, peer, False, names["local"]),
             ("server → client", peer, node, False, names["peer"]),
             ("양방향 동시", node, peer, True, None)]
    for k, (name, tx, rx, both, tx_name) in enumerate(tests):
        flow = node.flow(), peer.flow()
        res, rx_state = bandwidth(tx, rx, rails, args.time, both, PERF_PORT + k * 10)
        total = sum(g for g, _, _ in res)
        errs = [(i, e, sec) for i, (_, e, sec) in enumerate(res) if e]
        detail = f"{total:.1f} Gb/s (" + " + ".join(f"{g:.1f}" for g, _, _ in res) + ")"
        if errs:
            for i, e, sec in errs:
                report("FAIL", f"{name} rail{i}", f"{sec:.0f}초 뒤 중단: {e}")
                report("INFO", f"{name} rail{i} 수신 쪽", rx_state[i])
            for who, old, new in (("local", flow[0], node.flow()), ("peer", flow[1], peer.flow())):
                diff = [f"{k} +{new[k] - old[k]}" for k in new if new[k] != old.get(k, new[k])]
                report("INFO", f"재전송/폐기 카운터 {names[who]}", ", ".join(diff) or "변화 없음")
        elif both:
            report("INFO", name, detail + " 송수신 합계, 부하용이라 판정 안 함")
        else:
            report("PASS" if total >= limit else "FAIL", name,
                   detail + f", 기준 {limit:g} 이상")
            if total < args.speed * SLOW_RATIO:
                slow.append(tx_name)

    say("\n[4] 테스트 중 신호 품질 (각 장비가 받은 쪽 기준)")
    after = node.count(), peer.count()
    seconds = time.time() - t0
    for who, info, b, a in (("local", here, before[0], after[0]), ("peer", there, before[1], after[1])):
        say(f" {names[who]}")
        for r in judge_counters(b, a, seconds, info["speed"] or args.speed * 1000):
            report(*r)
    lost = {"local": node.lost() - lost[0], "peer": peer.lost() - lost[1]}
    for who, n in lost.items():
        if n:
            report("WARN", f"테스트용 IP {names[who]}", f"테스트 중 {n}번 지워짐")
    if any(lost.values()):
        say("\n※ 다른 프로그램이 테스트용 IP 를 지웠습니다. 위에 FAIL 이 있다면 케이블 문제가 아닐 수 있습니다.")

    if slow:
        say("\n※ 링크는 연결됐는데 속도가 크게 낮습니다. 케이블 불량보다 핫플러그 감속일 가능성이 있습니다.")
        say(f"  송신 쪽이 원인입니다: {', '.join(slow)}")
        say("  케이블을 꽂은 채로 두 장비를 모두 재부팅한 뒤 다시 테스트하세요. 그래도 같으면 케이블을 의심하세요.")
    return finish()


def finish():
    fails, warns = RESULTS.count("FAIL"), RESULTS.count("WARN")
    verdict = "FAIL" if fails else "WARN" if warns else "PASS"
    say(f"\n=== 최종 결과: {verdict} (FAIL {fails}, WARN {warns}) ===")
    return 1 if fails else 0


# ---------------------------------------------------------------- 시작

def main():
    global LOG
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=["server", "client", "check"])
    ap.add_argument("-t", "--time", type=int, default=10, metavar="초",
                    help="대역폭 항목당 시간 (기본 10초, 항목 3개). client 에서만 지정")
    ap.add_argument("--port", type=int, choices=[0, 1], help="케이블을 두 개 꽂았을 때 테스트할 QSFP 포트")
    ap.add_argument("--speed", type=int, choices=[100, 200], default=200,
                    help="케이블의 링크 속도 Gb/s (기본 200). client 와 check 에서만 지정")
    args = ap.parse_args()
    if args.time < 3:
        ap.error("--time 은 3 이상이어야 합니다")
    if os.geteuid() != 0:
        die("sudo 로 실행하세요.")
    need = {"ip": "iproute2", "ethtool": "ethtool"}
    if args.mode != "check":
        need.update({"ib_write_bw": "perftest", "ping": "iputils-ping"})
    missing = sorted({pkg for cmd, pkg in need.items() if not shutil.which(cmd)})
    if missing:
        die("필요한 프로그램이 없습니다. 먼저 설치하세요:\n  sudo apt install -y " + " ".join(missing))

    signal.signal(signal.SIGINT, signal.default_int_handler)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    signal.signal(signal.SIGHUP, lambda *_: sys.exit(129))
    if args.mode != "server":
        name = f"qsfp-test-{datetime.datetime.now():%Y%m%d-%H%M%S}.log"
        LOG = open(name, "w", encoding="utf-8")
    undo, net, node = [], None, None
    code = 1
    try:
        rails = pick_rails(args.port, undo)
        if args.mode == "check":
            say()
            for r in check_node(rails, args.speed):
                report(*r)
            code = finish()
        else:
            me = 1 if args.mode == "server" else 2
            net = TempNetwork(rails, me, undo)
            node = Node(rails, me, net)
            if args.mode == "server":
                serve(node)
            code = client(node, args)
    except KeyboardInterrupt:
        say("\n중단했습니다.")
        code = 130
    except (ConnectionError, RuntimeError) as e:
        say(f"\n오류: {e}")
    finally:
        for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):    # 정리 도중 중단 방지
            signal.signal(s, signal.SIG_IGN)
        if node:
            node.kill()
        if net:
            net.close()
        cleanup(undo)
        if LOG:
            print(f"로그: {os.path.abspath(LOG.name)}")
            LOG.close()
    return code


if __name__ == "__main__":
    sys.exit(main())
