#!/usr/bin/env python3
"""LP deck controller. All motion goes through a single worker."""
import http.server
import json
import math
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import uuid
from array import array
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parent
LIB = ROOT / 'lp_tracks'
HZ = 48000
UP, DOWN = 1350, 1600
LP = 100 / 3
CLOCK = time.monotonic
AXIS_JOBS = ('jog','hold','home','goto','cut')
MAX_TIME = 1800
AUDIO = ['aplay', '-q', '-D', 'plughw:CARD=Headphones,DEV=0', '-t', 'raw',
         '-f', 'S16_LE', '-r', str(HZ), '-c', '2', '--buffer-time=80000']


def require(ok, msg):
    if not ok:
        raise ValueError(msg)


def number(x, low, high):
    require(type(x) in (float, int) and low <= x <= high, f'{low} ~ {high} 사이 숫자를 입력하세요.')
    return x


def integer(x, low, high):
    require(type(x) is int, '정수로 입력하세요.')
    return number(x, low, high)


def target(j):
    require(j['rpm'] in (33, LP), '회전수 선택을 확인하세요.')
    return j['rpm']


def duty(j):
    d = integer(j['duty'], 2, 100)
    require(d % 2 == 0, '출력은 2% 단위입니다.')
    return d


def library():
    return [json.loads(p.read_text('utf8')) for p in sorted(LIB.glob('*.json'), key=os.path.getmtime)]


def import_song(src, name):
    require(shutil.disk_usage(LIB).free > 700_000_000, '저장 공간 부족')
    key = uuid.uuid4().hex
    pcm = LIB / (key + '.pcm')
    meta = pcm.with_suffix('.json')
    try:
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-protocol_whitelist', 'file',
                        '-format_whitelist', 'mp3,wav,flac', '-i', str(src), '-map', '0:a:0', '-vn',
                        '-t', str(MAX_TIME + 1), '-ar', str(HZ), '-ac', '2', '-f', 's16le', str(pcm)],
                       timeout=150, check=True, stderr=subprocess.DEVNULL)
        frames = pcm.stat().st_size // 4
        require(HZ <= frames <= HZ * MAX_TIME, '곡 길이는 1초부터 30분까지 지원합니다.')
        info = dict(id=key, name=name[:120], frames=frames)
        tmp = pcm.with_suffix('.tmp')
        tmp.write_text(json.dumps(info), 'utf8')
        tmp.replace(meta)
        return info
    except Exception:
        pcm.unlink(missing_ok=True)
        raise


def playlist(j):
    ids = j['ids']
    require(isinstance(ids, list) and 1 <= len(ids) <= 40, '곡을 1~40개 선택하세요.')
    index = {s['id']: s for s in library()}
    tracks = [index[k] for k in ids]
    for s in tracks:
        s['file'] = LIB / (s['id'] + '.pcm')
        require(s['file'].stat().st_size == s['frames'] * 4, '곡 파일을 다시 등록하세요.')
    return tracks


def plan(j, tracks, span, mm):
    rpm = target(j)
    pitch = number(j['pitch'], .01, 2)
    start = number(j['start'], 0, 1000)
    end = number(j['end'], 0, 1000) if j['end'] is not None else mm
    gap = number(j['gap'], 0, 30)
    lead = round(HZ * 60 / rpm)
    pause = round(gap * HZ)
    sample = j.get('sample', j.get('trial', False))
    require(type(sample) is bool, '녹음 방식을 확인하세요.')
    remaining = HZ*30 if sample else HZ*(MAX_TIME+1)
    fade = False
    items = [(None, lead)]
    for i, tr in enumerate(tracks):
        if sample and (not remaining or (i and remaining <= pause)):
            break
        if i:
            items.append((None, pause))
            remaining -= pause
        frames = min(remaining, tr['frames']) if sample else tr['frames']
        items.append((tr['file'], frames))
        fade = frames < tr['frames']
        remaining -= frames
    items.append((None, lead))
    seconds = sum(f for _, f in items) / HZ
    require(seconds <= MAX_TIME + 4, '곡과 간격 합계가 30분을 초과합니다.')
    rev = seconds * rpm / 60
    travel = rev * pitch
    out = dict(seconds=seconds, program=seconds-2*lead/HZ, sample=sample, fade=fade,
               songs=sum(1 for path,_ in items if path), travel=travel, turns=rev, finish=start+travel,
               speed=pitch*rpm, limit=end, fits=False, gap=gap)
    if span and mm:
        ppm = abs(span) / mm
        first = round(start * ppm)
        count = round(travel * ppm)
        last = first + count
        fits = (0 <= start < end <= mm and start+travel <= end and
                last <= abs(span) and last <= end*ppm + 1e-7 and count >= 1)
        out.update(fits=fits, first=first, steps=count, pps=count/seconds,
                   actualEnd=last/ppm, maxPitch=max(0, end-start)/rev)
    return out, items


class Cancel(Exception):
    pass


def fade_tail(data):
    # 48 kHz stereo signed 16-bit PCM on Raspberry Pi. Fade the final block.
    samples = array('h', data)
    frames = len(samples)//2
    for i in range(frames):
        gain = (frames-i-1)/max(1,frames-1)
        samples[2*i] = round(samples[2*i]*gain)
        samples[2*i+1] = round(samples[2*i+1]*gain)
    return samples.tobytes()


def playback_position(pid, device=Path('/proc/asound/Headphones/pcm0p')):
    """Return the ALSA frame counter for this player, not another stream."""
    for path in device.glob('sub*/status'):
        try:
            fields = {k.strip(): v.strip() for line in path.read_text().splitlines()
                      if ':' in line for k,v in [line.split(':',1)]}
            if fields.get('owner_pid')==str(pid) and fields.get('state')=='RUNNING':
                return int(fields['hw_ptr'])
        except (OSError, KeyError, ValueError):
            pass
    return None


class Drive:
    def __init__(self):
        import lgpio as gpio
        self.g = gpio
        self.h = gpio.gpiochip_open(0)
        for pin in (18, 23, 5):
            gpio.gpio_claim_output(self.h, pin, 0)
        self.sock = None
        self.last = 0

    def spin(self, value):
        if value:
            if self.sock is None:
                self.sock = socket.socket(socket.AF_UNIX)
                self.sock.settimeout(.4)
                self.sock.connect('/run/lp-speed/control')
            data = bytes([value])
            self.sock.sendall(data)
            require(self.sock.recv(1) == data, '스핀들 응답 없음')
            self.last = CLOCK()
        elif self.sock:
            self.sock.close()
            self.sock = None

    def servo(self, us):
        self.g.tx_servo(self.h, 5, us, 50)
        if not us:
            self.g.gpio_write(self.h, 5, 0)

    def direction(self, positive):
        self.g.gpio_write(self.h, 23, int(positive))

    def pulses(self, count, seconds):
        period = round(seconds * 1e6 / count)
        self.g.tx_pulse(self.h, 18, period//2, period-period//2, 0, count)

    def busy(self):
        return self.g.tx_busy(self.h, 18, self.g.TX_PWM)

    def halt(self):
        self.g.tx_pulse(self.h, 18, 0, 0)
        self.g.gpio_write(self.h, 18, 0)


class Deck:
    def __init__(self, hw, axis_file=None, boot=None):
        self.hw = hw
        self.lock = threading.RLock()
        self.cancel = threading.Event()
        self.slow_stop = threading.Event()
        self.instance = uuid.uuid4().hex
        self.rev = int(self.instance[:12], 16)
        self.pos = self.span = self.mm = self.work = None
        self.axis_file = axis_file
        self.boot = boot
        self.last_pos = None
        self.measuring = False
        self.hold_id = None
        self.release = threading.Event()
        self.tested = self.cal = self.trial = None
        self.job = self.error = ''
        self.audio = ''
        self.phase = '대기'
        self.output = self.tone = self.elapsed = self.total = 0
        self.last_view = CLOCK()
        self.pending = False
        if axis_file and axis_file.exists():
            self.load_axis()

    def load_axis(self):
        try:
            data = json.loads(self.axis_file.read_text(encoding='utf8'))
            require(data['version'] == 1 and data['origin'] == 0, '잘못된 좌표 설정')
            span, mm, work, pos = (data[k] for k in ('span','mm','work','pos'))
            if span is None:
                require(mm is None and work is None, '가동거리 누락')
            else:
                integer(span, -100000000, 100000000)
                number(mm, .1, 1000)
                require(1 <= abs(span)/mm <= 100000, '가동거리 오류')
                if work is not None:
                    require(number(work, 0, mm) < mm and round(work*abs(span)/mm)<abs(span), '시작점 오류')
            if pos is not None:
                require(type(pos) is int and (span is None or 0 <= pos/span <= 1), '좌표 오류')
            self.span, self.mm, self.work = span, mm, work
            self.last_pos = pos
            if self.boot and data.get('boot') == self.boot:
                self.pos = pos
        except (ValueError, OSError, KeyError, TypeError, OverflowError):
            self.error = '저장된 축 설정을 읽을 수 없습니다. 원점과 가동거리를 확인하세요.'

    def save_axis(self, moving=False):
        # Invalidate only the live position before issuing pulses. One write per
        # motion boundary, never per jog packet or browser poll.
        pos = None if moving or self.measuring else self.pos
        if self.axis_file:
            data = dict(version=1, origin=0, span=self.span, mm=self.mm, work=self.work,
                        pos=pos, boot=self.boot)
            tmp = self.axis_file.with_suffix('.tmp')
            with tmp.open('w', encoding='utf8') as f:
                json.dump(data, f, allow_nan=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.axis_file)
            if os.name == 'posix':
                fd = os.open(self.axis_file.parent, os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        self.last_pos = pos

    def bounded(self):
        return self.span is not None and self.pos is not None and not self.measuring

    def snapshot(self):
        with self.lock:
            return dict(pos=self.pos, span=self.span, mm=self.mm, work=self.work, rev=self.rev, phase=self.phase,
                        instance=self.instance, lastPos=self.last_pos, measuring=self.measuring, audio=self.audio,
                        job=self.job, output=self.output, tone=self.tone, error=self.error,
                        elapsed=self.elapsed, total=self.total, tested=self.tested, cal=self.cal, trial=self.trial)

    def check(self):
        if self.cancel.is_set():
            raise Cancel()
        if self.output and CLOCK()-self.hw.last > .25:
            self.hw.spin(self.output)

    def wait(self, seconds):
        deadline = CLOCK()+seconds
        while True:
            self.check()
            left = deadline-CLOCK()
            if left <= 0:
                return
            self.cancel.wait(min(.05, left))

    def spin(self, power):
        self.check()
        self.hw.spin(power)
        self.output = power

    def ramp(self, power):
        delta = 2 if power > self.output else -2
        for d in range(self.output+delta, power+delta, delta):
            self.spin(d)
            self.wait(.045)

    def tone_to(self, us, seconds=1):
        self.check()
        self.hw.servo(us)
        self.tone = us
        self.wait(seconds)

    def begin_move(self, delta, seconds):
        self.check()
        if self.bounded():
            require(0 <= (self.pos+delta)/self.span <= 1, '설정한 가동영역을 벗어납니다.')
        self.hw.direction(delta > 0)
        self.wait(.025)
        self.pending = True
        self.hw.pulses(abs(delta), seconds)

    def finish_move(self, delta):
        if self.pos is not None:
            self.pos += delta
        self.pending = False

    def hold(self, direction, rate):
        # No pulses until the browser acknowledges the new session.
        self.hw.direction(direction > 0)
        self.wait(.025)
        while not self.confirmed and not self.release.is_set() and CLOCK() < self.deadline:
            self.wait(.005)
        while self.confirmed and not self.release.is_set() and CLOCK() < self.deadline:
            self.check()
            n = max(1, round(rate * .02))
            if self.bounded():
                edge = self.span if self.span * direction > 0 else 0
                n = min(n, abs(edge-self.pos))
                if not n:
                    return
            # Finish the short packet on release so the pulse count stays known.
            started = CLOCK()
            self.pending = True
            self.hw.pulses(n, min(n/rate, .02))
            while self.hw.busy():
                self.check()
                require(CLOCK()-started < .25, '조그 출력 시간 초과')
                self.cancel.wait(.0005)
            self.finish_move(n * direction)
            until = started + n/rate
            while not self.release.is_set() and CLOCK() < min(until, self.deadline):
                self.check()
                self.release.wait(min(.01, max(0, until-CLOCK())))

    def move(self, delta, rate):
        if not delta:
            return
        duration = abs(delta) / rate
        self.begin_move(delta, duration)
        started = CLOCK()
        while self.hw.busy():
            require(CLOCK()-started < duration*1.05+1, '축 이동 시간 초과')
            self.wait(.01)
        self.check()
        self.finish_move(delta)

    def play(self, items, delta=0, sample=False, fade=False):
        # Stream one continuous PCM signal, with silence at both ends of a cut.
        self.total = sum(f for _, f in items)/HZ
        names = {t['id']: t['name'] for t in library()}
        mode = ('시험 녹음' if sample else '전체 녹음') if delta else (
            '스핀들 소리 확인' if self.job == 'soundcheck' else '미리 듣기')
        proc = subprocess.Popen(AUDIO, stdin=subprocess.PIPE, bufsize=0)
        print('audio opened',mode,proc.pid,self.total,flush=True)
        self.audio = '3.5 mm 출력 준비 중'
        track = ''
        complete = False
        confirmed = None
        previous_ptr = None
        peak = 0
        probe_at = 0
        try:
            os.set_blocking(proc.stdin.fileno(), False)
            if delta:
                self.begin_move(delta, self.total)
            started = CLOCK()
            self.phase = mode+' · 저속 이송' if delta else mode
            def poll():
                nonlocal probe_at,confirmed,previous_ptr,peak
                self.check()
                elapsed = CLOCK()-started
                if track and elapsed >= probe_at:
                    ptr = playback_position(proc.pid)
                    if previous_ptr is not None:
                        running = ptr is not None and ptr != previous_ptr
                        level = f'{20*math.log10(peak/32768):.0f} dBFS' if peak else '무음'
                        label = '3.5 mm 재생 중' if running else '3.5 mm 재생 미확인'
                        self.audio = f'{label} · {track} · 음원 피크 {level}'
                        if running != confirmed:
                            print('audio ALSA',label,mode,proc.pid,previous_ptr,ptr,level,flush=True)
                        confirmed = running
                        peak = 0
                    elif ptr is None:
                        self.audio = '3.5 mm 재생 미확인 · '+track
                    previous_ptr = ptr
                    probe_at = elapsed + (.5 if confirmed else .15)
                self.elapsed = min(elapsed, self.total)
                require(elapsed < self.total + 1.2, '오디오 시간 초과')
                if delta and elapsed < self.total-.4:
                    require(self.hw.busy(), '이송 신호 조기 종료')
            for idx,(path, frames) in enumerate(items):
                if not frames:
                    continue
                track = names.get(path.stem, path.stem) if path else ''
                if not path:
                    self.audio = '무음 · '+('시작 홈' if not idx else '마무리 홈' if idx==len(items)-1 else '곡 사이')
                else:
                    confirmed = previous_ptr = None
                    peak = 0
                    probe_at = CLOCK()-started+.18
                file = path.open('rb') if path else None
                try:
                    first = True
                    while frames:
                        size = min(2400, frames)
                        if fade and idx==len(items)-2 and 2400 < frames < 4800:
                            size = frames-2400
                        data = file.read(size*4) if file else bytes(size*4)
                        require(len(data) == size*4, '오디오 읽기 실패')
                        frames -= size
                        if fade and idx==len(items)-2 and not frames:
                            data = fade_tail(data)
                        if track:
                            peak = max(peak, max(map(abs, memoryview(data).cast('h'))))
                        while data:
                            poll()
                            n = proc.stdin.write(data)
                            if n:
                                if track and first:
                                    self.audio = '재생 데이터 전송 중 · '+track
                                    print('audio track',mode,proc.pid,repr(track),flush=True)
                                    first = False
                                data = data[n:]
                            else:
                                self.wait(.008)
                finally:
                    if file:
                        file.close()
            proc.stdin.close()
            while proc.poll() is None:
                poll()
                self.wait(.01)
            require(proc.returncode == 0 and CLOCK()-started >= self.total-.4, '오디오 출력 오류')
            if delta:
                while self.hw.busy():
                    poll()
                    self.wait(.01)
                self.finish_move(delta)
            self.elapsed = self.total
            complete = True
        finally:
            if proc.poll() is None:
                # Stop the axis before allowing aplay time to release the device.
                try:
                    if self.pending:
                        self.hw.halt()
                finally:
                    proc.terminate()
                    try:
                        proc.wait(timeout=.15)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=1)
            proc.stdin.close()
            self.audio = mode+(' · 재생 완료' if complete else ' · 재생 중단')
            print('audio end',mode,proc.pid,proc.returncode,self.audio,round(self.elapsed,2),flush=True)

    def run(self, j, p, items):
        self.phase = '스핀들 가속 · 미보정 시험' if j.get('trial') else '스핀들 가속 · 보정값 기준'
        self.ramp(j['duty'])
        self.wait(j['settle'])
        self.phase = '톤 업'
        self.tone_to(UP)
        sign = 1 if self.span > 0 else -1
        self.phase = '작업 시작점 이동'
        self.move(sign*p['first'] - self.pos, j['rate'])
        self.phase = '톤 다운'
        self.tone_to(DOWN, 0)
        self.play(items, sign*p['steps'], p['sample'], p['fade'])
        self.phase = '톤 업'
        self.tone_to(UP)
        self.phase = '가동 원점 복귀'
        self.move(-self.pos, j['rate'])
        if j['keep']:
            self.save_axis()
            self.phase = '녹음 완료 · 회전 유지'
            while CLOCK()-self.last_view < 30 and not self.slow_stop.is_set():
                self.wait(.15)
        self.phase = '완만한 감속'
        self.ramp(0)

    def worker(self, op, j, args):
        msg = '완료'
        try:
            if op == 'jog':
                self.phase = '축 조그'
                self.move(*args)
            elif op == 'hold':
                self.phase = '누름 조그'
                self.hold(*args)
            elif op == 'tone':
                self.phase = '톤 조정'
                self.tone_to(j['us'], 2)
            elif op == 'preview':
                self.play(args)
            elif op == 'soundcheck':
                self.phase = '소리 확인 · 스핀들 가속'
                self.ramp(j['duty'])
                self.wait(2)
                self.play(args,fade=True)
                self.phase = '소리 확인 · 감속'
                self.ramp(0)
            elif op == 'test':
                self.phase = '속도 보정 · 가속'
                self.ramp(j['duty'])
                self.phase = '회전 시간 측정 가능'
                self.wait(j['duration'])
                self.phase = '완만한 감속'
                self.ramp(0)
                self.tested = j['duty']
            elif op in ('home','goto'):
                self.phase = '톤 업 · 원점 복귀' if op=='home' else '톤 업 · 작업 시작점 이동'
                self.tone_to(UP)
                dest = 0 if op=='home' else round(self.span*self.work/self.mm)
                self.move(dest-self.pos, j['rate'])
            elif op == 'cut':
                print('cut start',args[0]['sample'],args[0]['seconds'],flush=True)
                self.run(j, *args)
        except Cancel:
            msg = '정지됨'
        except Exception as ex:
            msg = '작업 오류'
            self.error = str(ex)
            print('job error',op,self.phase,repr(ex),flush=True)
        finally:
            def attempt(fn, *a):
                try:
                    fn(*a)
                except Exception as e:
                    self.error += ' / ' + str(e)
            if self.pending:
                attempt(self.hw.halt)
                self.pos = None
                self.measuring = False
                self.pending = False
            attempt(self.hw.spin, 0)
            self.output = 0
            if op == 'cut' and msg != '완료' and self.tone != UP:
                self.phase = '중단 · 톤 업'
                attempt(self.hw.servo, UP)
                self.tone = UP
                time.sleep(1)
            if op in ('tone','cut','home','goto'):
                attempt(self.hw.servo, 0)
            with self.lock:
                if op in AXIS_JOBS:
                    attempt(self.save_axis)
                self.job = ''
                self.hold_id = None
                self.phase = '오류 · 장비 확인' if self.error else msg
                self.rev += 1

    def command(self, op, j):
        with self.lock:
            if op == 'stop':
                self.cancel.set()
                self.release.set()
                return
            if op in ('renew','release'):
                if self.job != 'hold' or j.get('id') != self.hold_id:
                    return {'active': False}
                if op == 'release' or self.release.is_set() or CLOCK() >= self.deadline:
                    self.release.set()
                    return {'active': False}
                self.deadline = CLOCK() + .25
                self.confirmed = True
                return {'active': True}
            if op == 'view':
                self.last_view = CLOCK()
                return
            if op == 'slow':
                require(self.job == 'cut' and self.phase == '녹음 완료 · 회전 유지', '녹음 완료 후 사용할 수 있습니다.')
                self.slow_stop.set()
                return
            if op == 'plan':
                return plan(j, playlist(j), self.span, self.mm)[0]
            require(not self.job, '동작 중입니다. 정지 후 다시 시도하세요.')
            require(j.get('rev') == self.rev, '상태가 변경됐습니다. 값을 확인하고 다시 시도하세요.')
            args = None
            before = self.pos, self.mm, self.span, self.work, self.measuring
            if op == 'zero':
                require(self.pos is None, '먼저 현재 좌표를 해제하세요.')
                self.pos = 0
            elif op == 'clear':
                self.pos = None
                self.measuring = False
            elif op == 'locate':
                require(self.span and self.pos is None, '현재 위치를 확인하세요.')
                self.pos = round(number(j['mm'], 0, self.mm)*self.span/self.mm)
            elif op == 'measure':
                require(self.bounded() and self.pos == 0, '원점에서만 가동거리를 다시 측정할 수 있습니다.')
                self.measuring = True
            elif op == 'work':
                require(self.span, '가동영역을 먼저 지정하세요.')
                requested = j.get('mm')
                require(not self.measuring and (requested is not None or self.pos is not None), '현재 위치를 확인하세요.')
                steps = abs(self.pos) if requested is None else round(number(requested,0,self.mm)*abs(self.span)/self.mm)
                require(steps < abs(self.span), '가동 끝에서는 녹음을 시작할 수 없습니다.')
                self.work = self.mm * steps / abs(self.span)
            elif op == 'limit':
                require(self.pos and (self.span is None or self.measuring), '원점 지정 후 반대쪽 끝으로 조그하세요.')
                mm = number(j['mm'], .1, 1000)
                require(1 <= abs(self.pos)/mm <= 100000, '펄스 수와 거리를 확인하세요.')
                if self.work is not None:
                    require(round(self.work*abs(self.pos)/mm)<abs(self.pos), '기존 작업 시작점이 새 가동영역을 벗어납니다. 시작점을 먼저 수정하세요.')
                self.mm, self.span = mm, self.pos
                self.measuring = False
            elif op == 'trial':
                require(self.tested == duty(j), '최근 시험한 출력만 사용할 수 있습니다.')
                self.trial = dict(duty=j['duty'], rpm=target(j), estimate=number(j['estimate'],1,200))
            elif op == 'cal':
                rpm = target(j)
                measured = number(j['measured'], 1, 200)
                require(duty(j) == self.tested, '같은 출력으로 시험 회전을 완료하세요.')
                require(abs(measured-rpm) <= .5, '목표와 0.5 RPM 이상 차이납니다. 출력을 조정하고 다시 측정하세요.')
                self.cal = dict(duty=j['duty'], rpm=rpm, measured=measured)
                self.trial = None
            elif op == 'jog':
                delta = integer(j['delta'], -2000, 2000)
                require(delta, '펄스 수를 확인하세요.')
                if self.bounded():
                    require(0 <= (self.pos+delta)/self.span <= 1, '가동영역 밖입니다.')
                args = (delta, integer(j['rate'], 1, 2000))
            elif op == 'hold':
                direction = integer(j['dir'], -1, 1)
                require(direction, '방향 오류')
                if self.bounded():
                    require(0 <= (self.pos+direction)/self.span <= 1, '가동영역 끝입니다.')
                args = (direction, integer(j['rate'], 1, 500))
                self.release.clear()
                self.confirmed = False
                self.hold_id = uuid.uuid4().hex
                self.deadline = CLOCK() + .6
            elif op in ('home','goto'):
                require(self.bounded(), '현재 축 위치를 먼저 확인하세요.')
                require(op == 'home' or self.work is not None, '작업 시작점을 먼저 저장하세요.')
                integer(j['rate'], 1, 500)
            elif op == 'tone':
                integer(j['us'], 1300, 1700)
            elif op == 'preview':
                args = [(t['file'], t['frames']) for t in playlist(j)]
                require(sum(n for _, n in args) <= HZ*MAX_TIME, '30분 이내로 선택하세요.')
            elif op == 'soundcheck':
                require(j.get('raised') is True, '톤이 올라가 있는지 확인하세요.')
                duty(j)
                song = playlist(j)[0]
                lead = round(HZ * 60 / target(j))
                args = [(None,lead),(song['file'],min(song['frames'],8*HZ)),(None,lead)]
            elif op == 'test':
                duty(j)
                integer(j['duration'], 3, 90)
                self.tested = self.cal = self.trial = None
            elif op == 'cut':
                require(self.bounded(), '현재 축 위치를 먼저 확인하세요.')
                require(self.work is not None and self.work == j['start'], '작업 시작점을 먼저 저장하세요.')
                args = plan(j, playlist(j), self.span, self.mm)
                p = args[0]
                require(p['fits'], '작업영역을 벗어납니다.')
                require(1 <= p['pps'] <= 500, '이송이 1~500 펄스/초를 벗어납니다. 분해능과 피치를 확인하세요.')
                if j.get('trial') is True:
                    require(self.trial and self.trial['duty'] == self.tested == duty(j)
                            and self.trial['rpm'] == target(j), '최근 시험 설정을 확인하세요.')
                else:
                    require(self.cal and self.cal['duty'] == duty(j) and self.cal['rpm'] == target(j), '회전수를 보정하세요.')
                integer(j['rate'], 1, 500)
                integer(j['settle'], 2, 30)
                require(type(j['keep']) is bool and j['ready'] is True, '시작 전 장비 상태를 확인하세요.')
            else:
                raise ValueError('알 수 없는 요청')
            if op in ('zero','locate','measure','clear','limit','work'):
                try:
                    self.save_axis()
                except OSError as e:
                    self.pos, self.mm, self.span, self.work, self.measuring = before
                    raise ValueError('축 설정 저장 실패 · 저장 공간을 확인하세요.') from e
            if op in AXIS_JOBS:
                try:
                    self.save_axis(moving=True)
                except OSError as e:
                    raise ValueError('축 상태를 저장하지 못해 이동하지 않았습니다.') from e
            if op == 'cut':
                self.trial = None
            self.rev += 1
            self.error = ''
            self.phase = '대기'
            if op in ('zero','locate','measure','limit','clear','cal','work','trial'):
                return
            self.cancel.clear()
            self.slow_stop.clear()
            self.job = op
            if op in ('cut','preview','soundcheck'):
                self.audio = '곡 재생 대기'
            self.elapsed = self.total = 0
            self.last_view = CLOCK()
            threading.Thread(target=self.worker, args=(op, j, args), daemon=True).start()
            if op == 'hold':
                return {'id':self.hold_id}


upload_lock = threading.Lock()


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, obj, code=200, html=False):
        data = obj if html else json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type', ('text/html' if html else 'application/json')+'; charset=utf-8')
        self.send_header('Cache-Control','no-store')
        self.send_header('Referrer-Policy','no-referrer')
        self.send_header('X-Frame-Options','DENY')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path in (base, base+'/'):
            self.reply((ROOT/'deck.html').read_bytes(), html=True)
        elif self.path == base+'/status':
            self.reply(deck.snapshot())
        elif self.path == base+'/tracks':
            self.reply(library())
        else:
            self.send_error(404)

    def upload(self, length):
        require(0 < length <= 150_000_000, '파일당 최대 150 MB입니다.')
        name = unquote(self.headers.get('X-Song',''))
        require(name.lower().endswith(('.mp3','.wav','.flac')), 'MP3 · WAV · FLAC 파일을 선택하세요.')
        require(upload_lock.acquire(False), '다른 곡을 불러오는 중입니다.')
        try:
            with tempfile.NamedTemporaryFile(dir=LIB, suffix=Path(name).suffix) as tmp:
                while length:
                    buf = self.rfile.read(min(131072, length))
                    require(buf, '파일 전송 중단')
                    tmp.write(buf)
                    length -= len(buf)
                tmp.flush()
                return import_song(tmp.name, name)
        finally:
            upload_lock.release()

    def do_POST(self):
        if not self.path.startswith(base+'/') or self.headers.get('X-Deck') != '1':
            self.send_error(403)
            return
        self.connection.settimeout(20)
        op = self.path[len(base)+1:]
        try:
            n = int(self.headers.get('Content-Length','0'))
            if op == 'upload':
                data = self.upload(n)
            else:
                require(0 < n <= 8192, '요청 크기 오류')
                j = json.loads(self.rfile.read(n))
                require(isinstance(j, dict), '입력 오류')
                data = deck.command(op, j)
            self.reply(data if data is not None else deck.snapshot())
        except (KeyError, TypeError, ValueError, OverflowError, OSError, subprocess.SubprocessError) as e:
            self.reply({'message': str(e) if isinstance(e,ValueError) else '입력값이나 오디오 파일을 확인하세요.'}, 400)


if __name__ == '__main__':
    base = '/' + os.environ['STEPPER_TOKEN']
    LIB.mkdir(exist_ok=True)
    boot_id = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    deck = Deck(Drive(), ROOT / 'lp-axis.json', boot_id)
    # A live upgrade may additionally transfer the idle UI and calibration state.
    handoff = ROOT / '.lp-idle-upgrade'
    if handoff.exists():
        raw = handoff.read_bytes()
        handoff.unlink()
        saved = json.loads(raw)
        if (saved['boot'] == Path('/proc/sys/kernel/random/boot_id').read_text()
                and 0 <= CLOCK()-saved['at'] < 12 and not saved['job'] and not saved['output']):
            for key in ('tone','tested','cal','trial'):
                setattr(deck,key,saved.get(key))
            if saved.get('span') and not saved.get('measuring'):
                for key in ('pos','span','mm','work'):
                    setattr(deck,key,saved[key])
                deck.save_axis()
    http.server.ThreadingHTTPServer(('0.0.0.0', 8766), Handler).serve_forever()
