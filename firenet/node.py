"""Proces węzła sensorycznego: pomiary, detekcja pożaru, tryb adaptacyjny, routing wieloskokowy z ARQ."""
import argparse
import json
import random
import time
from collections import OrderedDict

from . import common as C


class Node:
    def __init__(self, scen: C.Scenario, nid: int):
        self.scen = scen
        self.id = nid
        self.cfg = scen.cfg["node"]
        self.rng = random.Random(scen.cfg["seed"] * 1000 + nid)
        self.radio = C.Radio(scen, nid, self.rng)
        self.energy_model = C.EnergyModel(scen.cfg)
        self.log = C.Logger(f"wezel_{nid:02d}", scen)
        self.pos = scen.positions[nid]
        self.neighbors = scen.neighbors(nid)

        self.battery_init = self.cfg["battery"]
        self.energy = self.battery_init
        self.alive = True
        self.running = True
        self.end_reason = "shutdown"

        self.table = {}               # sąsiad -> {"hops", "last", "fails"}
        self.beacon_seq = -1
        self.beacon_due = None
        self.parent = None

        self.mode = "NORMALNY"
        self.alert_until = -1.0
        self.baseline = None
        self.over_count = 0
        self.alarm = False
        self.next_sample = self.rng.uniform(0, self.cfg["period"])
        self.waiting_reading = None   # czas wysłania zapytania do środowiska

        self.seq = 0
        self.pending = OrderedDict()  # (origin, seq) -> wpis transmisji oczekującej na ACK
        self.seen = OrderedDict()     # deduplikacja przekazywanych pakietów
        self.stats = {"sent": 0, "forwarded": 0, "dropped": 0, "retx": 0}
        self.last_tick = None

    # ------------------------------------------------------------ energia

    def spend(self, joules):
        self.energy -= joules

    def battery_pct(self):
        return max(self.energy, 0.0) / self.battery_init * 100.0

    def broadcast(self, msg):
        self.spend(self.energy_model.tx(self.scen.comm_range))
        for nb in self.neighbors:
            self.radio.send_radio(nb, msg)

    def unicast(self, to, msg):
        self.spend(self.energy_model.tx(self.scen.distance(self.id, to)))
        return self.radio.send_radio(to, msg)

    # ------------------------------------------------------------ routing

    def choose_parent(self, exclude=()):
        now = self.scen.now()
        best, best_key = None, None
        for nb, e in self.table.items():
            if nb in exclude or e["fails"] >= 2 or now - e["last"] > self.cfg["parent_timeout"]:
                continue
            key = (e["hops"], self.scen.distance(self.id, nb))
            if best_key is None or key < best_key:
                best, best_key = nb, key
        return best

    def my_hops(self):
        p = self.choose_parent()
        return None if p is None else self.table[p]["hops"] + 1

    def update_parent(self):
        new = self.choose_parent()
        if new != self.parent:
            if new is None:
                self.log(f"Utracono trasę do bramy (rodzic {self.parent} niedostępny)", C.YELLOW)
            else:
                hops = self.table[new]["hops"] + 1
                via = "bezpośrednio do bramy" if new == C.SINK_ID else f"przez węzeł {new}"
                self.log(f"Nowa trasa: {via} ({hops} skok{'i' if 1 < hops < 5 else 'ów' if hops >= 5 else ''})",
                         C.CYAN)
            self.parent = new

    def on_beacon(self, msg):
        self.spend(self.energy_model.rx())
        src = int(msg["src"])
        e = self.table.setdefault(src, {"hops": msg["hops"], "last": 0.0, "fails": 0})
        e.update(hops=msg["hops"], last=self.scen.now(), fails=0)
        if msg["seq"] > self.beacon_seq:
            self.beacon_seq = msg["seq"]
            self.beacon_due = time.time() + self.rng.uniform(0.05, 0.3)
        self.update_parent()

    def send_beacon(self):
        self.beacon_due = None
        hops = self.my_hops()
        if hops is None:
            return
        self.broadcast({"type": "BEACON", "src": self.id, "hops": hops, "seq": self.beacon_seq})

    def route(self, pkt, exclude=()):
        key = (pkt["origin"], pkt["seq"])
        path = set(pkt.get("path", []))
        to = self.choose_parent(exclude=set(exclude) | path)
        entry = self.pending.get(key) or {"pkt": pkt, "tries": 0, "reroutes": 0, "excluded": set(exclude)}
        entry.update(to=to, deadline=time.time() + self.cfg["ack_timeout"])
        self.pending[key] = entry
        if to is None:
            entry["deadline"] = time.time() + self.scen.real_delay(15.0)
            return
        out = dict(pkt, sender=self.id)
        self.unicast(to, out)

    def on_ack(self, msg):
        self.spend(self.energy_model.rx())
        key = (msg["origin"], msg["seq"])
        entry = self.pending.pop(key, None)
        if entry and entry["to"] in self.table:
            self.table[entry["to"]]["fails"] = 0

    def check_pending(self):
        now = time.time()
        for key, entry in list(self.pending.items()):
            if now < entry["deadline"]:
                continue
            pkt = entry["pkt"]
            who = "własny raport" if pkt["origin"] == self.id else f"raport węzła {pkt['origin']}"
            if entry["to"] is None:
                entry["reroutes"] += 1
                if entry["reroutes"] > 6:
                    self.pending.pop(key)
                    self.stats["dropped"] += 1
                    self.log(f"Brak trasy - porzucam {who} #{pkt['seq']}", C.RED)
                else:
                    self.route(pkt, entry["excluded"])
                continue
            entry["tries"] += 1
            if entry["tries"] <= self.cfg["max_retries"]:
                self.stats["retx"] += 1
                entry["deadline"] = now + self.cfg["ack_timeout"]
                self.unicast(entry["to"], dict(pkt, sender=self.id))
                continue
            bad = entry["to"]
            if bad in self.table:
                self.table[bad]["fails"] += 1
            self.log(f"Brak ACK od {('bramy' if bad == C.SINK_ID else f'węzła {bad}')} po "
                     f"{self.cfg['max_retries'] + 1} próbach - szukam innej trasy", C.YELLOW)
            entry["excluded"].add(bad)
            entry["tries"] = 0
            entry["reroutes"] += 1
            self.update_parent()
            if entry["reroutes"] > 3:
                self.pending.pop(key)
                self.stats["dropped"] += 1
                self.log(f"Porzucam {who} #{pkt['seq']}", C.RED)
            else:
                self.route(pkt, entry["excluded"])

    def on_data(self, msg):
        self.spend(self.energy_model.rx())
        sender = int(msg["sender"])
        self.unicast(sender, {"type": "ACK", "origin": msg["origin"], "seq": msg["seq"]})
        key = (msg["origin"], msg["seq"])
        if key in self.seen or msg["origin"] == self.id:
            return
        self.seen[key] = True
        while len(self.seen) > 500:
            self.seen.popitem(last=False)
        pkt = {k: v for k, v in msg.items() if k != "sender"}
        pkt["path"] = list(pkt.get("path", [])) + [self.id]
        self.stats["forwarded"] += 1
        self.route(pkt, exclude={sender})
        to = self.pending[key]["to"]
        color = C.RED + C.BOLD if pkt.get("alarm") else C.DIM
        tag = "ALARM " if pkt.get("alarm") else ""
        target = "brama" if to == C.SINK_ID else ("brak trasy - bufor" if to is None else f"węzeł {to}")
        self.log(f"Przekazuję {tag}raport węzła {pkt['origin']} (#{pkt['seq']}) od {sender} -> {target}", color)

    # ------------------------------------------------------------ pomiary i detekcja

    def period(self):
        return self.cfg["fast_period"] if self.mode in ("CZUWANIE", "ALARM") else self.cfg["period"]

    def request_reading(self):
        self.spend(self.energy_model.e_sense)
        self.waiting_reading = time.time()
        self.radio.send_raw(C.ENV_NAME, {"type": "READ", "id": self.id, "mode": self.mode,
                                         "battery": round(self.battery_pct(), 1)})

    def on_reading(self, msg):
        self.waiting_reading = None
        now = self.scen.now()
        temp, co, hum = msg["temp"], msg["co"], msg["hum"]
        if self.baseline is None:
            self.baseline = temp
        delta = temp - self.baseline
        exceed = delta > self.cfg["temp_delta_alarm"] or co > self.cfg["co_alarm"]
        soft = delta > self.cfg["soft_temp_delta"] or co > self.cfg["soft_co"]
        if not soft:
            a = self.cfg["baseline_alpha"]
            self.baseline = (1 - a) * self.baseline + a * temp
        self.over_count = self.over_count + 1 if exceed else 0
        was_alarm = self.alarm
        self.alarm = self.over_count >= self.cfg["confirm_samples"]

        if self.alarm:
            if not was_alarm:
                self.log(f"!!! ALARM POŻAROWY !!! T={temp:.1f}°C (+{delta:.1f}) CO={co:.1f} ppm "
                         f"- potwierdzone {self.over_count} pomiarami", C.BG_RED + C.WHITE + C.BOLD)
            self.mode = "ALARM"
            self.alert_until = now + self.cfg["alert_hold"]
        elif soft or exceed:
            if self.mode == "NORMALNY":
                self.log(f"Anomalia (T +{delta:.1f}°C, CO {co:.1f} ppm) - tryb CZUWANIA, budzę sąsiadów",
                         C.YELLOW + C.BOLD)
                self.broadcast({"type": "WAKE", "src": self.id})
            self.mode = "CZUWANIE"
            self.alert_until = now + self.cfg["alert_hold"]
        elif now > self.alert_until and self.mode != "NORMALNY":
            self.log("Brak anomalii - powrót do trybu NORMALNEGO", C.GREEN)
            self.mode = "NORMALNY"

        self.seq += 1
        pkt = {"type": "DATA", "origin": self.id, "seq": self.seq, "t_gen": now,
               "temp": temp, "co": co, "hum": hum, "alarm": self.alarm, "mode": self.mode,
               "battery": round(self.battery_pct(), 1), "path": [self.id]}
        self.stats["sent"] += 1
        hops = self.my_hops()
        color = {"ALARM": C.RED + C.BOLD, "CZUWANIE": C.YELLOW}.get(self.mode, "")
        route = f"->{'brama' if self.parent == C.SINK_ID else self.parent} ({hops} sk.)" \
            if self.parent is not None else "BRAK TRASY"
        self.log(f"#{self.seq:<3} T={temp:5.1f}°C (baza {self.baseline:4.1f}) CO={co:5.1f}ppm "
                 f"RH={hum:3.0f}% {self.mode:9s} {route:13s} bat {self.battery_pct():5.1f}%", color)
        self.route(pkt)
        self.next_sample = now + self.period()

    def on_wake(self, msg):
        self.spend(self.energy_model.rx())
        now = self.scen.now()
        if self.mode == "NORMALNY":
            self.log(f"Wybudzony przez węzeł {msg['src']} - tryb CZUWANIA (pomiar co "
                     f"{self.cfg['fast_period']:.0f} s)", C.YELLOW)
            self.mode = "CZUWANIE"
            self.next_sample = min(self.next_sample, now + self.rng.uniform(0, self.cfg["fast_period"]))
        self.alert_until = max(self.alert_until, now + self.cfg["alert_hold"])

    # ------------------------------------------------------------ pętla główna

    def die(self, reason):
        self.alive = False
        self.running = False
        self.end_reason = reason
        if reason == "fire":
            self.log("##########################################", C.MAGENTA + C.BOLD)
            self.log("#  WĘZEŁ ZNISZCZONY PRZEZ OGIEŃ          #", C.MAGENTA + C.BOLD)
            self.log("##########################################", C.MAGENTA + C.BOLD)
        else:
            self.log("Bateria wyczerpana - węzeł wyłącza się", C.DIM)
            self.radio.send_raw(C.ENV_NAME, {"type": "STATUS", "id": self.id, "mode": "BATERIA"})

    def run(self):
        C.wait_for_start(self.scen, self.log)
        nbs = ", ".join("brama" if n == C.SINK_ID else str(n) for n in self.neighbors) or "brak"
        self.log(f"Węzeł {self.id} uruchomiony w ({self.pos[0]:.0f} m, {self.pos[1]:.0f} m). "
                 f"Sąsiedzi w zasięgu radia: {nbs}", C.BOLD)
        self.last_tick = self.scen.now()
        while self.running:
            msg = self.radio.recv()
            if msg:
                kind = msg.get("type")
                if kind == "READING":
                    self.on_reading(msg)
                elif kind == "BEACON":
                    self.on_beacon(msg)
                elif kind == "DATA":
                    self.on_data(msg)
                elif kind == "ACK":
                    self.on_ack(msg)
                elif kind == "WAKE":
                    self.on_wake(msg)
                elif kind == "DESTROY":
                    self.die("fire")
                    break
                elif kind == "SHUTDOWN":
                    self.log("Koniec symulacji.")
                    break
            now = self.scen.now()
            self.spend(self.energy_model.p_sleep * max(now - self.last_tick, 0.0))
            self.last_tick = now
            if self.energy <= 0:
                self.die("battery")
                break
            if self.beacon_due is not None and time.time() >= self.beacon_due:
                self.send_beacon()
            if self.waiting_reading is None and now >= self.next_sample:
                self.request_reading()
            elif self.waiting_reading is not None and time.time() - self.waiting_reading > 2.0:
                self.log("Brak odpowiedzi środowiska (czy proces środowiska działa?)", C.YELLOW)
                self.waiting_reading = None
                self.next_sample = now + self.period()
            self.check_pending()
        s = self.stats
        self.log(f"Statystyki: wysłane {s['sent']}, przekazane {s['forwarded']}, retransmisje {s['retx']}, "
                 f"porzucone {s['dropped']}, bateria {self.battery_pct():.1f}%")
        end = {"id": self.id, "end_time": self.scen.now(), "energy_used": self.battery_init - max(self.energy, 0.0),
               "battery_pct": round(self.battery_pct(), 2), "alive": self.alive, "end_reason": self.end_reason,
               **s}
        (C.RUN_DIR / "logs" / f"wezel_{self.id:02d}_stat.json").write_text(json.dumps(end), encoding="utf-8")


def main(argv=None):
    ap = argparse.ArgumentParser(description="FireNet - proces węzła sensorycznego")
    ap.add_argument("--id", type=int, required=True)
    ap.add_argument("--scenario", default=None)
    args = ap.parse_args(argv)
    scen = C.Scenario(C.load_scenario(args.scenario))
    C.setup_console(f"FireNet - Wezel {args.id}")
    try:
        Node(scen, args.id).run()
    except KeyboardInterrupt:
        pass
    C.hold_window()


if __name__ == "__main__":
    main()
