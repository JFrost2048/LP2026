# LP2026

라즈베리파이 4에서 LP 커팅 장치의 이송축, 스핀들, 톤 서보와 3.5mm 오디오 출력을 제어하는 웹 앱입니다.

| 파일 | 역할 |
| --- | --- |
| `stepper_web.py` | 웹 서버, 작업영역 저장, 이송 계산, 녹음 큐와 오디오 재생 |
| `deck.html` | 조그, 작업 시작점 설정, 회전수 보정, 음원 관리와 녹음 화면 |
| `spindle.py` | BCM 12의 20 kHz PWM과 로컬 제어 소켓 |
| `lp-control.service`, `lp-speed.service` | 부팅 시 실행할 systemd 서비스 |
| `test_deck.py` | 실제 GPIO와 오디오 출력을 사용하지 않는 모의 테스트 |

## 장치 설정

| 기능 | BCM GPIO | 설정 |
| --- | --- | --- |
| DM542 이송축 | 18, 23 | 펄스, 방향 |
| 스핀들 | 12 | 트랜지스터를 거쳐 속도 제어, 출력 2% 단위 |
| SG90 | 5 | 톤 업 1350 µs, 톤 다운 1600 µs |

기존 장비의 가동거리는 150 mm이며 안쪽 방향은 −12,000펄스입니다. 원점은 0 mm, 작업 시작점은 55.25 mm입니다. 새 장비에서는 방향과 실제 거리를 다시 측정하세요. 원점 센서와 회전수 피드백이 없으므로 화면의 위치와 회전수는 실측값과 다를 수 있습니다.

## 테스트

```sh
python3 -m unittest -v test_deck
```

## 새 라즈베리파이에 설치

기준 환경은 Raspberry Pi 4, Debian 13 계열 Raspberry Pi OS, Python 3.13, `pi` 계정입니다. 설치 중에는 모터와 앰프 전원을 분리하세요. 아래 명령은 프로젝트 루트에서 실행합니다.

1. `python3-lgpio`, `alsa-utils`, `ffmpeg`, `git`, `build-essential`을 설치합니다. `pinctrl`과 `aplay -l`의 Headphones 장치가 필요합니다.
2. [pigpio](https://github.com/joan2937/pigpio) 라이브러리를 빌드하고 각 서비스를 설치합니다.

```sh
git clone https://github.com/joan2937/pigpio.git pigpio-src
git -C pigpio-src checkout c33738a320a3e28824af7807edafda440952c05d
(cd pigpio-src && cc -fPIC -O2 -shared -Wl,-soname,lp-pigpio.so.1 -o lp-pigpio.so.1 pigpio.c command.c -lpthread -lrt -lm)
sudo install -m 0755 pigpio-src/lp-pigpio.so.1 /usr/local/lib/lp-pigpio.so.1
sudo install -m 0644 spindle.py /usr/local/lib/lp-spindle.py
sudo install -o pi -g pi -m 0644 stepper_web.py deck.html /home/pi/
sudo install -m 0644 lp-control.service lp-speed.service /etc/systemd/system/
```

3. 새 설치에서는 다음 명령으로 토큰 파일을 한 번 만듭니다. 기존 장비를 이전할 때는 접속 주소를 유지하려면 기존 `STEPPER_TOKEN`을 사용합니다. 저장소의 서비스 파일은 이 값을 `/etc/lp-control.env`에서 읽습니다.

```sh
sudo python3 - <<'PY'
import os, secrets
with os.fdopen(os.open('/etc/lp-control.env', os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), 'w') as f:
    print('STEPPER_TOKEN=' + secrets.token_urlsafe(24), file=f)
PY
sudo systemctl daemon-reload
sudo systemctl enable --now lp-speed.service lp-control.service
systemctl is-active lp-speed.service lp-control.service
```

4. 신뢰할 수 있는 내부망에서 `http://<파이 주소>:8766/<STEPPER_TOKEN>/`을 엽니다. URL 자체가 제어 권한을 제공하므로 외부에 공개하지 마세요.

## 작업 순서

톤을 올려 원점과 가동거리를 맞추고 작업 시작점을 별도로 저장합니다. 스핀들 회전수를 측정한 뒤 음원을 큐에 추가합니다. 시험 녹음은 큐 앞부분을 최대 30초 재생하며 시작과 끝에 각각 무음 한 바퀴를 추가합니다. 녹음이 끝나면 톤을 올리고 원점으로 복귀합니다.

설정은 `/home/pi/lp-axis.json`, 변환된 음원은 `/home/pi/lp_tracks/`에 보관합니다. 재부팅이나 이동 중단 후에는 현재 축 위치를 직접 확인하세요. 브라우저를 닫아도 진행 중인 녹음은 계속됩니다. 웹의 전체 정지는 전원을 차단하지 않습니다.

## 오디오 진단

미리 듣기와 시험 녹음에서 소리가 다르면 톤이 올라간 상태에서 **스핀들 회전 중 8초 듣기**로 비교할 수 있습니다. `journalctl -u lp-control -f`에서 곡 데이터 전송과 ALSA 재생 진행을 확인할 수 있습니다. 앰프와 익사이터의 실제 출력은 별도 확인이 필요합니다.
