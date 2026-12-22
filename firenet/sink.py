"""Proces bramy (stacji bazowej): beacony routingu, odbiór raportów, ACK, wykrywanie alarmu i statystyki."""
import argparse
import json
import sys
import time
from collections import deque

from . import common as C


class Sink:
    def __init__(self, scen: C.Scenario):
        self.scen = scen
        self.cfg = scen.cfg["node"]
        self.radio = C.Radio(scen, C.SINK_ID)
        self.log_file = C.Logger("brama", scen)
        self.interactive = sys.stdout.isatty() and not C.os.environ.get("FIRENET_HEADLESS")
        self.events = deque(maxlen=10)
        self.running = True
        self.beacon_seq = 0
        self.next_beacon = 0.0
        self.nodes = {nid: {"last": None, "max_seq": 0, "received": 0, "data": None,
                            "latency_sum": 0.0} for nid in scen.node_ids}
        self.seen = set()
        self.alarm = None              # pierwszy alarm: dict
        self.alarmed_nodes = {}
        self.alarm_onsets = []         # każde przejście węzła w stan alarmu
        self.ignition = None
        self.reported_lost = set()

    def event(self, text, color=""):
        self.events.append((C.fmt_sim_time(self.scen.now()), text, color))
        if self.interactive:
            self.log_file.f.write(f"[{C.fmt_sim_time(self.scen.now())}] {text}\n")
            self.log_file.f.flush()
        else:
            self.log_file(text, color)

    def send_beacon(self):
        for nb in self.scen.neighbors(C.SINK_ID):
            self.radio.send_radio(nb, {"type": "BEACON", "src": C.SINK_ID, "hops": 0, "seq": self.beacon_seq})
        self.beacon_seq += 1

    def on_data(self, msg):
        sender = int(msg["sender"])
        self.radio.send_radio(sender, {"type": "ACK", "origin": msg["origin"], "seq": msg["seq"]})
        key = (msg["origin"], msg["seq"])
        if key in self.seen:
            return
        self.seen.add(key)
        now = self.scen.now()
        nid = int(msg["origin"])
        st = self.nodes.setdefault(nid, {"last": None, "max_seq": 0, "received": 0, "data": None,
                                         "latency_sum": 0.0})
        st["received"] += 1
        st["max_seq"] = max(st["max_seq"], msg["seq"])
        latency = max(now - msg["t_gen"], 0.0)
        st["latency_sum"] += latency
        if st["data"] is None or msg["seq"] >= st["data"]["seq"]:
            st["data"] = msg
            st["last"] = now
        if nid in self.reported_lost:
            self.reported_lost.discard(nid)
            self.event(f"Węzeł {nid} znów w kontakcie", C.GREEN)
        if msg.get("alarm"):
            if not st.get("in_alarm"):
                self.alarm_onsets.append({"t": now, "node": nid})
            st["in_alarm"] = True
            self.on_alarm(msg, now)
        elif msg["seq"] >= st["max_seq"]:
            st["in_alarm"] = False

    def on_alarm(self, msg, now):
        nid = int(msg["origin"])
        new_node = nid not in self.alarmed_nodes
        self.alarmed_nodes[nid] = msg
        if self.alarm is None:
            self.alarm = {"t": now, "node": nid, "pos": self.scen.positions[nid],
                          "hops": len(msg.get("path", [])), "temp": msg["temp"], "co": msg["co"]}
            self.event("=" * 52, C.BG_RED + C.WHITE + C.BOLD)
            self.event(f"  ALARM POŻAROWY! Zgłosił węzeł {nid} w ({self.alarm['pos'][0]:.0f} m, "
                       f"{self.alarm['pos'][1]:.0f} m)", C.BG_RED + C.WHITE + C.BOLD)
            if self.ignition:
                self.event(f"  Czas wykrycia od zapłonu: {now - self.ignition['t']:.0f} s symulacji",
                           C.BG_RED + C.WHITE + C.BOLD)
            self.event("=" * 52, C.BG_RED + C.WHITE + C.BOLD)
        elif new_node:
            self.event(f"Kolejny węzeł potwierdza pożar: {nid}  (łącznie {len(self.alarmed_nodes)})", C.RED)
        self.write_summary()

    def fire_estimate(self):
        if not self.alarmed_nodes:
            return None
        wsum = x = y = 0.0
        for nid, m in self.alarmed_nodes.items():
            w = max(m["co"], 0.1) + max(m["temp"] - 30, 0)
            px, py = self.scen.positions[nid]
            x += w * px
            y += w * py
            wsum += w
        return x / wsum, y / wsum

    def check_lost(self):
        now = self.scen.now()
        limit = 3 * self.cfg["period"] + 30
        for nid, st in self.nodes.items():
            if st["last"] is not None and now - st["last"] > limit and nid not in self.reported_lost:
                self.reported_lost.add(nid)
                self.event(f"Brak raportów od węzła {nid} od {now - st['last']:.0f} s", C.YELLOW)

    def summary(self):
        total_rx = sum(s["received"] for s in self.nodes.values())
        total_gen = sum(s["max_seq"] for s in self.nodes.values())
        lat = sum(s["latency_sum"] for s in self.nodes.values())
        out = {
            "sim_time": self.scen.now(),
            "ignition": self.ignition,
            "alarm": self.alarm,
            "detection_delay": (self.alarm["t"] - self.ignition["t"]) if self.alarm and self.ignition else None,
            "alarmed_nodes": sorted(self.alarmed_nodes),
            "alarm_onsets": self.alarm_onsets,
            "fire_estimate": self.fire_estimate(),
            "reports_received": total_rx,
            "reports_expected": total_gen,
            "pdr": total_rx / total_gen if total_gen else None,
            "mean_latency": lat / total_rx if total_rx else None,
            "lost_nodes": sorted(self.reported_lost),
            "nodes": {str(k): {"received": v["received"], "max_seq": v["max_seq"],
                               "battery": v["data"]["battery"] if v["data"] else None,
                               "mode": v["data"]["mode"] if v["data"] else None}
                      for k, v in self.nodes.items()},
        }
        return out

    def write_summary(self):
        (C.RUN_DIR / "brama_podsumowanie.json").write_text(
            json.dumps(self.summary(), indent=2, ensure_ascii=False), encoding="utf-8")

    def render(self):
        now = self.scen.now()
        out = [f"{C.BOLD}BRAMA (STACJA BAZOWA) FireNet{C.RESET}   pozycja ({self.scen.positions[0][0]:.0f} m, "
               f"{self.scen.positions[0][1]:.0f} m)   czas {C.BOLD}{C.fmt_sim_time(now)}{C.RESET}"]
        if self.alarm:
            est = self.fire_estimate()
            delay = (f"   wykryto po {self.alarm['t'] - self.ignition['t']:.0f} s od zapłonu"
                     if self.ignition else "")
            out.append(f"{C.BG_RED}{C.WHITE}{C.BOLD}  ALARM POŻAROWY  {C.RESET} {C.RED}{C.BOLD}od "
                       f"{C.fmt_sim_time(self.alarm['t'])}, pierwszy: węzeł {self.alarm['node']}{delay}{C.RESET}")
            out.append(f"   szacowane ognisko ok. ({est[0]:.0f} m, {est[1]:.0f} m), "
                       f"węzły w alarmie: {', '.join(map(str, sorted(self.alarmed_nodes)))}")
        else:
            out.append(f"{C.GREEN}{C.BOLD}Stan: brak alarmu{C.RESET}")
            out.append("")
        out.append("")
        out.append(f"{C.BOLD}{'węzeł':>5} {'pozycja':>11} {'skoki':>5} {'tryb':>9} {'T [°C]':>7} "
                   f"{'CO[ppm]':>7} {'RH[%]':>6} {'bat[%]':>6} {'ost.':>6} {'PDR':>5}{C.RESET}")
        for nid in sorted(self.nodes):
            st = self.nodes[nid]
            px, py = self.scen.positions[nid]
            d = st["data"]
            if d is None:
                out.append(f"{nid:>5} {f'({px:.0f},{py:.0f})':>11} {C.DIM}{'oczekiwanie na pierwszy raport':>45}{C.RESET}")
                continue
            age = now - st["last"]
            pdr = st["received"] / st["max_seq"] if st["max_seq"] else 0
            mode = d["mode"]
            color = {"ALARM": C.RED + C.BOLD, "CZUWANIE": C.YELLOW}.get(mode, "")
            if nid in self.reported_lost:
                color, mode = C.DIM, "BRAK KONT."
            out.append(f"{color}{nid:>5} {f'({px:.0f},{py:.0f})':>11} {len(d.get('path', [])):>5} {mode:>9} "
                       f"{d['temp']:>7.1f} {d['co']:>7.1f} {d['hum']:>6.1f} {d['battery']:>6.1f} "
                       f"{age:>5.0f}s {pdr:>5.0%}{C.RESET}")
        s = self.summary()
        out.append("")
        pdr = f"{s['pdr']:.1%}" if s["pdr"] is not None else "-"
        lat = f"{s['mean_latency']:.1f} s" if s["mean_latency"] is not None else "-"
        out.append(f"Odebrane raporty: {s['reports_received']}/{s['reports_expected']}  PDR {pdr}  "
                   f"śr. opóźnienie {lat}   beacon #{self.beacon_seq}")
        out.append("Zdarzenia:")
        for stamp, text, color in list(self.events)[-8:]:
            out.append(f"  {C.DIM}[{stamp}]{C.RESET} {color}{text}{C.RESET}")
        sys.stdout.write("\033[H" + "\n".join(l + "\033[K" for l in out) + "\033[J")
        sys.stdout.flush()

    def run(self):
        C.wait_for_start(self.scen, None if self.interactive else self.log_file)
        if self.interactive:
            C.clear_screen()
        self.event(f"Brama uruchomiona. Sąsiedzi w zasięgu: "
                   f"{', '.join(map(str, self.scen.neighbors(C.SINK_ID))) or 'brak'}")
        last_render = last_summary = 0.0
        while self.running:
            msg = self.radio.recv()
            if msg:
                kind = msg.get("type")
                if kind == "DATA":
                    self.on_data(msg)
                elif kind == "IGNITION_INFO":
                    self.ignition = {"t": msg["t"], "x": msg["x"], "y": msg["y"]}
                    self.event(f"(ocena) Środowisko zgłasza zapłon o {C.fmt_sim_time(msg['t'])} "
                               f"w ({msg['x']:.0f}, {msg['y']:.0f})", C.DIM)
                elif kind == "SHUTDOWN":
                    self.running = False
            now = self.scen.now()
            if now >= self.next_beacon:
                self.send_beacon()
                self.next_beacon += self.cfg["beacon_period"]
            self.check_lost()
            if self.interactive and time.time() - last_render > 0.5:
                self.render()
                last_render = time.time()
            if time.time() - last_summary > 2.0:
                self.write_summary()
                last_summary = time.time()
        self.write_summary()
        if self.interactive:
            self.render()
        s = self.summary()
        print(f"\nPodsumowanie zapisano w {C.RUN_DIR / 'brama_podsumowanie.json'}")
        if s["detection_delay"] is not None:
            print(f"Czas wykrycia pożaru: {s['detection_delay']:.0f} s symulacji")


def main(argv=None):
    ap = argparse.ArgumentParser(description="FireNet - proces bramy (stacji bazowej)")
    ap.add_argument("--scenario", default=None)
    args = ap.parse_args(argv)
    scen = C.Scenario(C.load_scenario(args.scenario))
    C.setup_console("FireNet - Brama")
    if sys.platform == "win32":
        C.os.system("mode con: cols=100 lines=35")
    try:
        Sink(scen).run()
    except KeyboardInterrupt:
        pass
    C.hold_window()


if __name__ == "__main__":
    main()
