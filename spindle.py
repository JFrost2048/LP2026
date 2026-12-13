"""Local service for the BCM12 transistor. PCM-timed DMA leaves audio PWM alone."""
import ctypes
import os
import socket
import signal

pin = 12
lib = ctypes.CDLL('/usr/local/lib/lp-pigpio.so.1')


def check(rc):
    if rc < 0:
        raise RuntimeError(f'pigpio {rc}')
    return rc


def shutdown(*_):
    raise SystemExit


signal.signal(signal.SIGTERM, shutdown)
check(lib.gpioCfgInterfaces(1 | 2 | 8))  # no pipe, network or notification interfaces
check(lib.gpioCfgSetInternals(lib.gpioCfgGetInternals() | 1024))
check(lib.gpioCfgClock(1, 1, 0))  # 1 us, PCM
check(lib.gpioInitialise())
try:
    check(lib.gpioWrite(pin, 0))
    check(lib.gpioSetPWMrange(pin, 100))
    if check(lib.gpioSetPWMfrequency(pin, 20000)) != 20000 or lib.gpioGetPWMrealRange(pin) != 50:
        raise RuntimeError("20 kHz unavailable")
    path = '/run/lp-speed/control'
    if os.path.exists(path):
        os.unlink(path)
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(path)
        os.chmod(path, 0o660)
        listener.listen(2)
        while True:
            conn, _ = listener.accept()
            with conn:
                try:
                    conn.settimeout(1.5)
                    previous = 0
                    while data := conn.recv(1):
                        duty = data[0]
                        if duty > 100 or duty % 2:
                            break
                        if duty != previous:
                            check(lib.gpioPWM(pin, duty))
                            previous = duty
                        conn.sendall(data)
                except OSError:
                    pass
                finally:
                    check(lib.gpioWrite(pin, 0))
finally:
    lib.gpioWrite(pin, 0)
    lib.gpioTerminate()
