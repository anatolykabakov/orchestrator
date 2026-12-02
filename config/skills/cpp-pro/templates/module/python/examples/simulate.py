"""Пример использования модуля из Python: тот же сценарий, что examples/simulate.cpp, но порты (часы и приёмник
поз) реализованы на Python — так модуль подключают к анализу бегов, подбору параметров и реплею.

Сборка: conan build conan -o build_python_bindings=True
Запуск:  PYTHONPATH=build/Release/python python3 python/examples/simulate.py [config/module.json]
"""

import math
import random
import sys

import module_py


class SimClock(module_py.Clock):
    """Часы симуляции: «сейчас» — время последнего события."""

    def __init__(self):
        super().__init__()
        self.now = 0

    def now_us(self):
        return self.now


class Recorder(module_py.PoseSink):
    """Приёмник: копит опубликованные позы (дальше — matplotlib, pandas, сравнение с бегом)."""

    def __init__(self):
        super().__init__()
        self.poses = []

    def publish(self, pose):
        self.poses.append((pose.timestamp_us, pose.x, pose.y))


def truth_at(t):
    """Истина: разгон по X первые 5 с, затем дуга."""
    if t < 5.0:
        return 0.5 * t * t, 0.0, t, 0.0, 1.0, 0.0
    w, r, a = 0.2, 5.0 / 0.2, 0.2 * (t - 5.0)
    return (
        12.5 + r * math.sin(a),
        r * (1 - math.cos(a)),
        5 * math.cos(a),
        5 * math.sin(a),
        -5 * w * math.sin(a),
        5 * w * math.cos(a),
    )


def main():
    params = module_py.load_params(sys.argv[1]) if len(sys.argv) > 1 else module_py.KfParams()
    clock, recorder = SimClock(), Recorder()
    service = module_py.LocalizationService(params, clock, recorder)
    rnd = random.Random(42)

    max_error = 0.0
    for step in range(0, 3001):  # 30 с с шагом 10 мс
        t_us = step * 10_000
        clock.now = t_us
        x, y, vx, vy, ax, ay = truth_at(t_us / 1e6)
        service.add_imu(module_py.ImuSample(t_us, ax + rnd.gauss(0, 0.1), ay + rnd.gauss(0, 0.1)))
        if step % 2 == 0:
            service.add_odometry(module_py.Odometry(t_us, vx + rnd.gauss(0, 0.1), vy + rnd.gauss(0, 0.1)))
        if step % 100 == 0:
            service.add_gnss(module_py.GnssFix(t_us, x + rnd.gauss(0, 1), y + rnd.gauss(0, 1), variance=1.0))
        pose = service.current_pose()
        if pose is not None and t_us > 2_000_000:
            max_error = max(max_error, math.hypot(pose.x - x, pose.y - y))

    print(f"поз опубликовано: {len(recorder.poses)}")
    print(f"конец: {service.current_pose()}")
    print(f"максимальная ошибка позиции после 2 с: {max_error:.2f} м")
    return 0 if max_error < 3.0 else 1


if __name__ == "__main__":
    sys.exit(main())
