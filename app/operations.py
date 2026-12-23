"""Модель операции развёртывания и академические формулы оценки.

Соответствуют формулам, введённым в главе 1 ВКР:
  1) SLR / восходящий ранг — Топчуоглу и др., 2002 (HEFT);
  2) E[T_i] = (tau_i + p_i * r_i) / (1 - p_i) — Триведи / Касанова;
  3) P_success — марковская модель надёжности;
  4) P_miss = 1 - coverage — тройка Хора {P} S {Q}.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field


@dataclass
class Operation:
    key: str                       # уникальный идентификатор (web-01.vm, ...)
    name: str                      # человекочитаемое имя
    activity: str                  # имя activity-функции Temporal
    params: dict = field(default_factory=dict)
    compensation: str | None = None  # имя компенсирующей activity (saga)
    depends_on: list = field(default_factory=list)
    tau: float = 60.0              # медианная длительность, с
    p: float = 0.05                # априорная вероятность сбоя
    r: float = 0.0                 # стоимость повтора, с (0 => повтор целиком)
    precond: str = ""              # предусловие (тройка Хора)
    coverage: float | None = None  # эмпирическое покрытие предусловия

    def expected_duration(self) -> float:
        """Формула (1.2): E[T_i] = (tau_i + p_i * r_i) / (1 - p_i).

        tau_i — медианная длительность успешного выполнения, p_i — вероятность
        сбоя, r_i — стоимость повтора после сбоя (по умолчанию r_i = tau_i).
        """
        r = self.r if self.r > 0 else self.tau
        if self.p >= 1.0:
            return float("inf")
        return (self.tau + self.p * r) / (1.0 - self.p)


def p_success(lam: float, mu: float, t: float) -> float:
    """Вероятность безотказной работы на окне t (марковская модель).

    Двухуровневое упрощение трёхуровневой модели главы 1
    (работает / восстановление):

        P_success(t) = mu/(lam+mu) + lam/(lam+mu) * exp(-(lam+mu) t)

    lam — интенсивность отказов, mu — интенсивность восстановления.
    """
    if lam <= 0:
        return 1.0
    k = lam + mu
    return mu / k + (lam / k) * math.exp(-k * t)


def p_miss(coverage: float) -> float:
    """Формула (1.4): P_miss = 1 - coverage.

    coverage — эмпирическая доля прогонов, в которых предусловие P
    операции было выполнено (тройка Хора {P} S {Q}).
    """
    return max(0.0, min(1.0, 1.0 - coverage))
