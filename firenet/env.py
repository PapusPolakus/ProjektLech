"""Proces środowiska: las z pożarem. Udostępnia węzłom odczyty czujników i niszczy węzły objęte ogniem."""
import argparse
import json
import random
import sys
import threading
import time
from collections import deque

from . import common as C
from .forest import BURNED, BURNING, Forest

ARROWS = ["→", "↗", "↑", "↖", "←", "↙", "↓", "↘"]
NODE_GLYPHS = "123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def node_glyph(nid):
    return NODE_GLYPHS[(nid - 1) % len(NODE_GLYPHS)]


class Environment:
    def __init__(self, scen: C.Scenario):
        self.scen = scen
        self.cfg = scen.cfg
        self.rng = random.Random(self.cfg["seed"])
        self.forest = Forest(self.cfg, random.Random(self.cfg["seed"] + 1))
        self.radio = C.Radio(scen, C.ENV_NAME)
        self.log_file = C.Logger("srodowisko", scen)
        self.interactive = sys.stdout.isatty() and not C.os.environ.get("FIRENET_HEADLESS")
        self.events = deque(maxlen=8)
        self.node_status = {nid: {"mode": "?", "battery": None} for nid in scen.node_ids}
        self.destroyed = set()
        self.step_dt = self.cfg["fire"]["step"]
        self.next_step = 0.0
        self.running = True
        self.lock = threading.Lock()
        self.input_closed = threading.Event()
        fire = self.cfg["fire"]
        self.auto_at = fire["auto_ignite_at"]

    def event(self, text, color=""):
        self.events.append((C.fmt_sim_time(self.scen.now()), text, color))
        if self.interactive:
            self.log_file.f.write(f"[{C.fmt_sim_time(self.scen.now())}] {text}\n")
            self.log_file.f.flush()
        else:
            self.log_file(text, color)

    # ------------------------------------------------------------ pożar

    def random_ignition_point(self):
        w, h = self.cfg["area"]
        sink = self.scen.positions[C.SINK_ID]
        while True:
            p = (self.rng.uniform(0.1 * w, 0.9 * w), self.rng.uniform(0.3 * h, 0.95 * h))
            if C.dist(p, sink) > 100:
                return p

    def ignite(self, x=None, y=None):
        if x is None:
            x, y = self.random_ignition_point()
        t = self.scen.now()
        with self.lock:
            first = self.forest.ignition_time is None
            ok = self.forest.ignite(x, y, t)
        if not ok:
            self.event(f"Nie można podpalić ({x:.0f}, {y:.0f}) - komórka już spalona/płonie")
            return
        self.event(f"POŻAR! Zapłon w punkcie ({x:.0f} m, {y:.0f} m)", C.RED + C.BOLD)
        if first:
            # informacja tylko do oceny wyników (czas wykrycia) - nie jest częścią sieci
            self.radio.send_raw(C.SINK_ID, {"type": "IGNITION_INFO", "t": t, "x": x, "y": y})

    def fire_tick(self):
        now = self.scen.now()
        if self.auto_at is not None and now >= self.auto_at and self.forest.ignition_time is None:
            pt = self.cfg["fire"]["ignition_point"]
            self.ignite(*(pt or (None, None)))
            self.auto_at = None
        while now >= self.next_step:
            self.next_step += self.step_dt
            with self.lock:
                if self.forest.burning:
                    self.forest.step()
            self.check_destroyed()

    def check_destroyed(self):
        for nid in self.scen.node_ids:
            if nid in self.destroyed:
                continue
            x, y = self.scen.positions[nid]
            if self.forest.cell_state_at(x, y) in (BURNING, BURNED):
                self.destroyed.add(nid)
                self.node_status[nid]["mode"] = "SPALONY"
                self.radio.send_raw(nid, {"type": "DESTROY"})
                self.event(f"Węzeł {nid} zniszczony przez ogień", C.MAGENTA)

    # ------------------------------------------------------------ komunikaty

    def handle(self, msg):
        kind = msg.get("type")
        if kind == "READ":
            nid = int(msg["id"])
            st = self.node_status.setdefault(nid, {})
            st["mode"] = msg.get("mode", "?")
            st["battery"] = msg.get("battery")
            if nid in self.destroyed:
                self.radio.send_raw(nid, {"type": "DESTROY"})
                return
            x, y = self.scen.positions[nid]
            t = self.scen.now()
            with self.lock:
                temp, co, hum = self.forest.read(x, y, t)
            self.radio.send_raw(nid, {"type": "READING", "t": t, "temp": temp, "co": co, "hum": hum})
        elif kind == "STATUS":
            nid = int(msg["id"])
            self.node_status.setdefault(nid, {})["mode"] = msg.get("mode", "?")
            if msg.get("mode") == "BATERIA":
                self.event(f"Węzeł {nid} wyczerpał baterię", C.DIM)
        elif kind == "IGNITE":
            self.ignite(msg.get("x"), msg.get("y"))
        elif kind == "SHUTDOWN":
            self.running = False

    # ------------------------------------------------------------ konsola

    def command_loop(self):
        while True:
            try:
                line = input()
            except (EOFError, KeyboardInterrupt):
                self.input_closed.set()
                return
            if not self.running:
                self.input_closed.set()
                return
            parts = line.strip().lower().replace(",", " ").split()
            if not parts:
                continue
            cmd = parts[0]
            try:
                if cmd in ("ogien", "ogień", "pozar", "pożar", "fire"):
                    if len(parts) >= 3:
                        self.ignite(float(parts[1]), float(parts[2]))
                    else:
                        self.ignite()
                elif cmd == "wiatr":
                    deg = float(parts[1])
                    strength = float(parts[2]) if len(parts) > 2 else self.forest.wind_strength
                    with self.lock:
                        self.forest.set_wind(deg, strength)
                    self.event(f"Wiatr zmieniony: {deg:.0f}°, siła {strength:.1f}", C.CYAN)
                elif cmd in ("koniec", "q", "quit", "exit"):
                    self.shutdown_all()
                else:
                    self.event("Komendy: ogien [x y] | wiatr <stopnie> [siła] | koniec", C.YELLOW)
            except (ValueError, IndexError):
                self.event("Błędne argumenty. Przykład: ogien 120 250  |  wiatr 90 1.5", C.YELLOW)

    def shutdown_all(self):
        self.event("Zamykanie całej symulacji...", C.YELLOW)
        for nid in [C.SINK_ID] + self.scen.node_ids:
            self.radio.send_raw(nid, {"type": "SHUTDOWN"})
        self.running = False

    def render(self):
        f = self.forest
        now = self.scen.now()
        glyph_at = {}
        for nid, (x, y) in self.scen.positions.items():
            iy, ix = f.cell_of(x, y)
            glyph_at[(iy // 2, ix)] = nid
        blink = int(time.time() * 2) % 2
        out = []
        w, h = self.cfg["area"]
        wind_arrow = ARROWS[int(round(f.wind_deg / 45.0)) % 8]
        status = (f"{C.RED}{C.BOLD}POŻAR TRWA{C.RESET}" if f.burning
                  else (f"{C.DIM}pożar wygasł{C.RESET}" if f.ignition_time is not None
                        else f"{C.GREEN}brak pożaru{C.RESET}"))
        out.append(f"{C.BOLD}ŚRODOWISKO - LAS {w:.0f} m x {h:.0f} m{C.RESET}   czas symulacji "
                   f"{C.BOLD}{C.fmt_sim_time(now)}{C.RESET}  (x{self.scen.time_scale:g})")
        out.append(f"Wiatr {wind_arrow} {f.wind_deg:.0f}° siła {f.wind_strength:.1f}   "
                   f"temp. otoczenia {f.ambient_temp(now):.1f}°C   {status}   "
                   f"obszar objęty ogniem: {f.affected_area_ha():.2f} ha")
        out.append("  N  +" + "-" * f.nx + "+")
        rows = (f.ny + 1) // 2
        for r in range(rows - 1, -1, -1):
            line = []
            for ix in range(f.nx):
                nid = glyph_at.get((r, ix))
                cells = [f.state[iy][ix] for iy in (2 * r, 2 * r + 1) if iy < f.ny]
                if nid is not None:
                    line.append(self.node_char(nid))
                elif BURNING in cells:
                    line.append(f"{C.RED}{C.BOLD}{'#' if blink else '*'}{C.RESET}")
                elif BURNED in cells:
                    line.append(f"{C.DIM},{C.RESET}")
                else:
                    line.append(f"{C.GREEN}.{C.RESET}")
            label = f"{(2 * r + 1) * f.cell:4.0f}" if r % 3 == 0 else "    "
            out.append(f"{label} |" + "".join(line) + "|")
        out.append("     +" + "-" * f.nx + "+")
        out.append(f"      0 m{' ' * (f.nx - 12)}{w:.0f} m")
        out.append(f"Legenda: {C.GREEN}.{C.RESET} las  {C.RED}#{C.RESET} ogień  {C.DIM},{C.RESET} spalone  "
                   f"{C.CYAN}{C.BOLD}B{C.RESET} brama  1-9 węzły "
                   f"({C.GREEN}normalny{C.RESET}/{C.YELLOW}czuwanie{C.RESET}/{C.RED}alarm{C.RESET}/"
                   f"{C.MAGENTA}x spalony{C.RESET})")
        out.append("Ostatnie zdarzenia:")
        for stamp, text, color in list(self.events)[-6:]:
            out.append(f"  {C.DIM}[{stamp}]{C.RESET} {color}{text}{C.RESET}")
        out.append(f"{C.DIM}Komendy: ogien [x y] | wiatr <stopnie> [siła] | koniec{C.RESET}")
        out.append("> ")
        sys.stdout.write("\033[H" + "\n".join(l + "\033[K" for l in out) + "\033[J")
        sys.stdout.flush()

    def node_char(self, nid):
        if nid == C.SINK_ID:
            return f"{C.CYAN}{C.BOLD}B{C.RESET}"
        mode = self.node_status.get(nid, {}).get("mode", "?")
        g = node_glyph(nid)
        if nid in self.destroyed or mode == "SPALONY":
            return f"{C.MAGENTA}{C.BOLD}x{C.RESET}"
        if mode == "BATERIA":
            return f"{C.DIM}{g}{C.RESET}"
        color = {"ALARM": C.BG_RED + C.WHITE + C.BOLD, "CZUWANIE": C.YELLOW + C.BOLD,
                 "NORMALNY": C.GREEN + C.BOLD}.get(mode, C.WHITE)
        return f"{color}{g}{C.RESET}"

    # ------------------------------------------------------------ pętla główna

    def run(self):
        C.wait_for_start(self.scen, None if self.interactive else self.log_file)
        if self.interactive:
            C.clear_screen()
            threading.Thread(target=self.command_loop, daemon=True).start()
        else:
            self.event("Środowisko gotowe")
        last_render = 0.0
        while self.running:
            msg = self.radio.recv()
            if msg:
                self.handle(msg)
            self.fire_tick()
            if self.interactive and time.time() - last_render > 0.5:
                self.render()
                last_render = time.time()
        if self.interactive:
            self.render()
        f = self.forest
        summary = {"sim_time": self.scen.now(), "ignition_time": f.ignition_time,
                   "ignition_point": f.ignition_point, "affected_area_ha": f.affected_area_ha(),
                   "destroyed_nodes": sorted(self.destroyed)}
        (C.RUN_DIR / "srodowisko_podsumowanie.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
        print("\nŚrodowisko zakończyło pracę.")


def main(argv=None):
    ap = argparse.ArgumentParser(description="FireNet - proces środowiska (las + pożar)")
    ap.add_argument("--scenario", default=None)
    args = ap.parse_args(argv)
    scen = C.Scenario(C.load_scenario(args.scenario))
    C.setup_console("FireNet - Srodowisko (las)")
    if sys.platform == "win32":
        C.os.system("mode con: cols=100 lines=40")
    env = Environment(scen)
    try:
        env.run()
    except KeyboardInterrupt:
        pass
    if env.interactive:
        # stdin czyta już wątek komend - czekamy, aż on odczyta Enter
        print("\nNaciśnij Enter, aby zamknąć okno...")
        env.input_closed.wait()
    else:
        C.hold_window()


if __name__ == "__main__":
    main()
