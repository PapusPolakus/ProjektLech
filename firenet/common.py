"""Wspólne elementy: scenariusz, zegar symulacji, model radia i energii, komunikacja UDP, konsola."""
import json
import math
import os
import random
import socket
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUN_DIR = Path(os.environ.get("FIRENET_RUN_DIR", ROOT / "run"))
SCENARIO_FILE = RUN_DIR / "scenario.json"

SINK_ID = 0
ENV_NAME = "env"

DEFAULTS = {
    "time_scale": 10.0,          # ile sekund symulacji mija w 1 s rzeczywistej
    "area": [400.0, 300.0],      # m (szerokość, wysokość)
    "cell_size": 10.0,           # m
    "comm_range": 130.0,         # m
    "reliable_fraction": 0.7,    # do 0.7*R pakiet dochodzi zawsze
    "edge_prr": 0.6,             # skuteczność dostarczenia na granicy zasięgu
    "sink_pos": [200.0, 0.0],
    "host": "127.0.0.1",
    "base_port": 47000,
    "fire": {
        "auto_ignite_at": 300.0,  # s symulacji; null = tylko ręcznie
        "ignition_point": None,   # [x, y]; null = losowo
        "wind_dir_deg": 60.0,     # kierunek, w który wieje wiatr (0 = wschód, 90 = północ)
        "wind_strength": 1.0,
        "spread_prob": 0.03,      # p. zapłonu sąsiedniej komórki na krok, bez wiatru
        "burn_steps": 30,
        "step": 10.0,             # s symulacji na krok automatu
    },
    "sensors": {
        "ambient_mean": 15.0,
        "ambient_amplitude": 8.0,
        "start_hour": 13.0,
        "temp_noise": 0.5,
        "heat_amplitude": 300.0,
        "heat_length": 15.0,
        "co_background": 0.3,
        "co_noise": 0.3,
        "co_per_cell": 2.0,
        "co_length": 60.0,
        "humidity_base": 65.0,
        "glitch_prob": 0.002,
        "glitch_magnitude": 30.0,
    },
    "node": {
        "battery": 10.0,          # J (przeskalowana bateria)
        "period": 60.0,           # s symulacji, pomiar w trybie normalnym
        "fast_period": 10.0,      # s symulacji, pomiar w trybie czuwania
        "alert_hold": 600.0,      # s symulacji, czas trwania czuwania
        "soft_temp_delta": 4.0,   # °C, miękki próg -> czuwanie
        "soft_co": 3.0,           # ppm
        "temp_delta_alarm": 12.0, # °C ponad linię bazową -> przekroczenie
        "co_alarm": 15.0,         # ppm -> przekroczenie
        "confirm_samples": 2,     # tyle kolejnych przekroczeń = alarm
        "baseline_alpha": 0.1,
        "beacon_period": 60.0,    # s symulacji, co ile brama rozsyła beacon
        "ack_timeout": 0.4,       # s rzeczywiste
        "max_retries": 3,
        "parent_timeout": 200.0,  # s symulacji bez beaconu -> sąsiad nieaktualny
    },
    "energy": {
        "packet_bits": 400,
        "e_elec": 50e-9,
        "eps_amp": 100e-12,
        "e_sense": 1e-4,
        "p_sleep": 30e-6,
    },
}


def deep_merge(base, extra):
    out = dict(base)
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def dist(a, b):
    return math.hypot(a[0] - b[0], a[1] - b[1])


def generate_positions(n, cfg, rng):
    """Węzły na lekko zaburzonej siatce; losuje ponownie, aż sieć jest spójna z bramą."""
    w, h = cfg["area"]
    sink = cfg["sink_pos"]
    cols = max(1, round(math.sqrt(n * w / h)))
    rows = math.ceil(n / cols)
    for _ in range(2000):
        cells = [(c, r) for r in range(rows) for c in range(cols)]
        rng.shuffle(cells)
        pts = []
        for c, r in sorted(cells[:n], key=lambda cr: (cr[1], cr[0])):
            cx = (c + 0.5) * w / cols + rng.uniform(-0.3, 0.3) * w / cols
            cy = (r + 0.5) * h / rows + rng.uniform(-0.3, 0.3) * h / rows
            pts.append([round(min(max(cx, 5), w - 5), 1), round(min(max(cy, 5), h - 5), 1)])
        allp = [sink] + pts
        seen, stack = {0}, [0]
        while stack:
            u = stack.pop()
            for v in range(len(allp)):
                if v not in seen and dist(allp[u], allp[v]) <= cfg["comm_range"]:
                    seen.add(v)
                    stack.append(v)
        if len(seen) == len(allp):
            return pts
    raise RuntimeError("Nie udało się wylosować spójnej topologii - zwiększ comm_range")


def make_scenario(n_nodes, seed=None, overrides=None, start_delay=3.0):
    cfg = deep_merge(DEFAULTS, overrides)
    rng = random.Random(seed)
    nodes = generate_positions(n_nodes, cfg, rng)
    cfg["nodes"] = {str(i + 1): p for i, p in enumerate(nodes)}
    cfg["seed"] = seed if seed is not None else rng.randrange(1 << 30)
    cfg["start_epoch"] = time.time() + start_delay
    return cfg


def save_scenario(cfg, path=SCENARIO_FILE):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


def load_scenario(path=None):
    p = Path(path) if path else SCENARIO_FILE
    return json.loads(p.read_text(encoding="utf-8"))


class Scenario:
    """Widok scenariusza wspólny dla wszystkich procesów."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.time_scale = cfg["time_scale"]
        self.start_epoch = cfg["start_epoch"]
        self.host = cfg["host"]
        self.base_port = cfg["base_port"]
        self.positions = {SINK_ID: tuple(cfg["sink_pos"])}
        for k, p in cfg["nodes"].items():
            self.positions[int(k)] = tuple(p)
        self.node_ids = sorted(i for i in self.positions if i != SINK_ID)
        self.comm_range = cfg["comm_range"]

    def now(self):
        return (time.time() - self.start_epoch) * self.time_scale

    def real_delay(self, sim_seconds):
        return sim_seconds / self.time_scale

    def addr(self, who):
        if who == ENV_NAME:
            return (self.host, self.base_port)
        return (self.host, self.base_port + 1 + int(who))

    def neighbors(self, node_id):
        p = self.positions[node_id]
        return [j for j, q in self.positions.items()
                if j != node_id and dist(p, q) <= self.comm_range]

    def distance(self, a, b):
        return dist(self.positions[a], self.positions[b])

    def prr(self, a, b):
        """Prawdopodobieństwo poprawnego odbioru pakietu na łączu a->b."""
        d = self.distance(a, b)
        r = self.comm_range
        rel = self.cfg["reliable_fraction"] * r
        if d > r:
            return 0.0
        if d <= rel:
            return 1.0
        return 1.0 - (1.0 - self.cfg["edge_prr"]) * (d - rel) / (r - rel)


class EnergyModel:
    """Model radia pierwszego rzędu (Heinzelman i in., LEACH)."""

    def __init__(self, cfg):
        e = cfg["energy"]
        self.k = e["packet_bits"]
        self.e_elec = e["e_elec"]
        self.eps = e["eps_amp"]
        self.e_sense = e["e_sense"]
        self.p_sleep = e["p_sleep"]

    def tx(self, d):
        return self.k * (self.e_elec + self.eps * d * d)

    def rx(self):
        return self.k * self.e_elec


class Radio:
    """Gniazdo UDP procesu. Utrata pakietów zależna od odległości jest losowana po stronie nadawcy."""

    def __init__(self, scen: Scenario, me, rng=None):
        self.scen = scen
        self.me = me
        self.rng = rng or random.Random()
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        if sys.platform != "win32":
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(scen.addr(me))
        self.sock.settimeout(0.05)

    def send_raw(self, who, msg):
        try:
            self.sock.sendto(json.dumps(msg).encode("utf-8"), self.scen.addr(who))
        except OSError:
            pass

    def send_radio(self, to, msg):
        """Transmisja radiowa do sąsiada; zwraca False, gdy pakiet zginął w eterze."""
        if self.rng.random() >= self.scen.prr(self.me, to):
            return False
        self.send_raw(to, msg)
        return True

    def recv(self):
        try:
            data, _ = self.sock.recvfrom(65535)
        except (socket.timeout, BlockingIOError):
            return None
        except ConnectionResetError:
            # Windows zgłasza ICMP "port unreachable" przy kolejnym recvfrom
            return None
        try:
            return json.loads(data.decode("utf-8"))
        except ValueError:
            return None


# ---------------------------------------------------------------- konsola

RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"
RED = "\033[31m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
BLUE = "\033[34m"
MAGENTA = "\033[35m"
CYAN = "\033[36m"
WHITE = "\033[37m"
BG_RED = "\033[41m"


def setup_console(title):
    if sys.platform == "win32":
        os.system("")  # włącza obsługę sekwencji ANSI w cmd.exe
        os.system(f"title {title}")
    elif sys.stdout.isatty():
        sys.stdout.write(f"\033]0;{title}\007")
    try:
        sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
    except (AttributeError, ValueError):
        pass


def clear_screen():
    sys.stdout.write("\033[H\033[2J")


def fmt_sim_time(t):
    sign = "-" if t < 0 else ""
    t = abs(int(t))
    return f"{sign}{t // 3600:02d}:{t % 3600 // 60:02d}:{t % 60:02d}"


class Logger:
    """Wypisuje na konsolę i dopisuje do run/logs/<nazwa>.log."""

    def __init__(self, name, scen: Scenario):
        self.scen = scen
        (RUN_DIR / "logs").mkdir(parents=True, exist_ok=True)
        self.f = open(RUN_DIR / "logs" / f"{name}.log", "a", encoding="utf-8")

    def __call__(self, text, color=""):
        stamp = fmt_sim_time(self.scen.now())
        line = f"[{stamp}] {text}"
        print(f"{DIM}[{stamp}]{RESET} {color}{text}{RESET}", flush=True)
        self.f.write(line + "\n")
        self.f.flush()


def wait_for_start(scen: Scenario, log=None):
    delay = scen.start_epoch - time.time()
    if delay > 0:
        if log:
            log(f"Start symulacji za {delay:.1f} s...")
        time.sleep(delay)


def hold_window():
    """Po zakończeniu procesu zostawia okno otwarte, żeby dało się przeczytać logi."""
    if os.environ.get("FIRENET_HEADLESS"):
        return
    try:
        input("\nNaciśnij Enter, aby zamknąć okno...")
    except (EOFError, KeyboardInterrupt):
        pass
