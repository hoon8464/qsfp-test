# qsfp-test

DGX Spark / GB10 장비 두 대를 QSFP 케이블로 직접 연결하고, 케이블이 정상인지 확인하는 스크립트.

## 사용법

> **케이블을 꽂은 뒤 두 장비를 모두 재부팅하고 시작하세요. 케이블을 바꿀 때마다 마찬가지입니다.**
> 켜진 상태에서 꽂으면 링크는 200G 로 보여도 송신 속도가 약 1/8 로 떨어질 수 있습니다
> ([NVIDIA 문서](https://github.com/NVIDIA/dgx-spark-playbooks/blob/main/nvidia/playbook-hpc-sdk/assets/reference/manual-configuration.md)).

두 장비 모두:

```bash
sudo apt install -y perftest ethtool
wget https://raw.githubusercontent.com/hoon8464/qsfp-test/main/qsfp-test.py
```

장비 A (먼저 실행, 대기):

```bash
sudo python3 qsfp-test.py server
```

장비 B (약 1분, 결과가 여기에 나옴):

```bash
sudo python3 qsfp-test.py client
```

| 옵션 | 뜻 |
|---|---|
| `check` | 한 장비의 링크/케이블 상태만 확인 |
| `client -t 600` | 대역폭 항목당 600초 (총 30분) 장시간 테스트 |
| `client --speed 100` | 100G 로 연결되는 케이블(200G → 2x100G 분기 케이블의 한 가닥 등). 기준이 87.5 Gb/s 로 바뀜 |
| `--port 0` / `--port 1` | 케이블을 두 개 꽂았을 때 포트 선택 |

결과는 실행한 폴더에 `qsfp-test-날짜-시간.log` 로도 저장됩니다.

## 확인 항목

| 항목 | PASS 기준 |
|---|---|
| 링크 속도 | 200 Gb/s (`--speed 100` 이면 100) |
| PCIe | 32.0 GT/s x4 (아니면 WARN) |
| ping | 손실 0% |
| RDMA 대역폭 (방향별) | 링크 속도의 87.5% = 175 Gb/s 이상 (NVIDIA 문서의 실측 예: 189.85) |
| 오류 카운터 | 테스트 중 증가 0 |
| FEC 보정 전 오류율 | 1e-5 미만 (아니면 WARN). 카운터 누적값이 0이면 판정하지 않고 INFO |

87.5% 와 1e-5 는 이 스크립트에서 정한 기준이며 `qsfp-test.py` 위쪽에서 바꿀 수 있습니다.

## 시스템에 하는 변경

실행 중에만 QSFP 인터페이스에 `10.254.200.x`, `10.254.201.x` IP 를 붙이고 ARP 설정을 바꿉니다.
테스트하는 포트는 그동안 NetworkManager 관리에서 빼 둡니다 (DHCP 응답이 없으면 45초마다 IP 를 지워 테스트를 방해함).
**그 포트에 NetworkManager 로 설정한 IP 가 있으면 테스트하는 동안 끊깁니다.** 다른 포트와 일반 LAN 은 그대로입니다.
종료하면(Ctrl+C 포함) 원래대로 되돌립니다. 설정 파일은 바꾸지 않습니다.
