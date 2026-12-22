"""Model lasu: pożar jako automat komórkowy z wiatrem oraz pola temperatury, CO i wilgotności."""
import math
import random

UNBURNED, BURNING, BURNED = 0, 1, 2

_NEIGHBORS = [(-1, -1), (-1, 0), (-1, 1), (0, -1), (0, 1), (1, -1), (1, 0), (1, 1)]


class Forest:
    def __init__(self, cfg, rng=None):
        self.cfg = cfg
        self.fire = cfg["fire"]
        self.sens = cfg["sensors"]
        self.rng = rng or random.Random()
        self.cell = cfg["cell_size"]
        self.nx = int(round(cfg["area"][0] / self.cell))
        self.ny = int(round(cfg["area"][1] / self.cell))
        self.state = [[UNBURNED] * self.nx for _ in range(self.ny)]   # [iy][ix], iy rośnie na północ
        self.timer = [[0] * self.nx for _ in range(self.ny)]
        self.burning = set()
        self.ignition_time = None
        self.ignition_point = None
        self.set_wind(self.fire["wind_dir_deg"], self.fire["wind_strength"])

    def set_wind(self, deg, strength):
        self.wind_deg = deg
        self.wind_strength = strength
        a = math.radians(deg)
        self.wind = (math.cos(a), math.sin(a))
        self.spread_p = {}
        for dy, dx in _NEIGHBORS:
            d = math.hypot(dx, dy)
            align = (dx * self.wind[0] + dy * self.wind[1]) / d
            p = self.fire["spread_prob"] * math.exp(strength * align) / d
            self.spread_p[(dy, dx)] = min(p, 1.0)

    def cell_of(self, x, y):
        ix = min(max(int(x / self.cell), 0), self.nx - 1)
        iy = min(max(int(y / self.cell), 0), self.ny - 1)
        return iy, ix

    def center(self, iy, ix):
        return ((ix + 0.5) * self.cell, (iy + 0.5) * self.cell)

    def ignite(self, x, y, t):
        iy, ix = self.cell_of(x, y)
        if self.state[iy][ix] != UNBURNED:
            return False
        self.state[iy][ix] = BURNING
        self.timer[iy][ix] = self.fire["burn_steps"]
        self.burning.add((iy, ix))
        if self.ignition_time is None:
            self.ignition_time = t
            self.ignition_point = (x, y)
        return True

    def step(self):
        new = set()
        for iy, ix in self.burning:
            for (dy, dx), p in self.spread_p.items():
                y, x = iy + dy, ix + dx
                if 0 <= y < self.ny and 0 <= x < self.nx and self.state[y][x] == UNBURNED \
                        and (y, x) not in new and self.rng.random() < p:
                    new.add((y, x))
        done = set()
        for iy, ix in self.burning:
            self.timer[iy][ix] -= 1
            if self.timer[iy][ix] <= 0:
                self.state[iy][ix] = BURNED
                done.add((iy, ix))
        self.burning -= done
        for iy, ix in new:
            self.state[iy][ix] = BURNING
            self.timer[iy][ix] = self.fire["burn_steps"]
        self.burning |= new

    def cell_state_at(self, x, y):
        iy, ix = self.cell_of(x, y)
        return self.state[iy][ix]

    def affected_area_ha(self):
        n = sum(row.count(BURNING) + row.count(BURNED) for row in self.state)
        return n * self.cell ** 2 / 1e4

    def ambient_temp(self, t):
        s = self.sens
        hour = (s["start_hour"] + t / 3600.0) % 24.0
        # maksimum ok. 15:00, minimum ok. 3:00
        return s["ambient_mean"] + s["ambient_amplitude"] * math.sin(2 * math.pi * (hour - 9.0) / 24.0)

    def fire_fields(self, x, y):
        """Przyrost temperatury i stężenie CO od wszystkich płonących komórek w punkcie (x, y)."""
        s = self.sens
        heat = 0.0
        co = 0.0
        ws = min(self.wind_strength, 1.0)
        for iy, ix in self.burning:
            cx, cy = self.center(iy, ix)
            dx, dy = x - cx, y - cy
            d = math.hypot(dx, dy)
            heat += s["heat_amplitude"] * math.exp(-d / s["heat_length"])
            cos = (dx * self.wind[0] + dy * self.wind[1]) / d if d > 0 else 1.0
            plume = (1.0 - ws) + ws * (0.3 + 1.7 * max(cos, 0.0))
            co += s["co_per_cell"] * math.exp(-d / s["co_length"]) * plume
        return heat, co

    def read(self, x, y, t):
        """Odczyt czujników węzła: (temperatura °C, CO ppm, wilgotność %)."""
        s = self.sens
        heat, co_fire = self.fire_fields(x, y)
        temp = self.ambient_temp(t) + heat + self.rng.gauss(0, s["temp_noise"])
        if self.rng.random() < s["glitch_prob"]:
            temp += s["glitch_magnitude"]
        co = max(s["co_background"] + co_fire + self.rng.gauss(0, s["co_noise"]), 0.0)
        hum = min(max(s["humidity_base"] - 1.5 * heat + self.rng.gauss(0, 1.0), 2.0), 100.0)
        return round(temp, 2), round(co, 2), round(hum, 1)
