"""Uruchamia środowisko, bramę i węzły - każdy jako osobny proces we własnej konsoli."""
import argparse
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import time

from . import common as C

PY = sys.executable


def process_list(scen_cfg):
    procs = [("srodowisko", "Srodowisko (las)", ["srodowisko.py"], (100, 34)),
             ("brama", "Brama", ["brama.py"], (100, 30))]
    for nid in sorted(int(k) for k in scen_cfg["nodes"]):
        procs.append((f"wezel_{nid:02d}", f"Wezel {nid}", ["wezel.py", "--id", str(nid)], (104, 14)))
    return procs


def cmd_for(script_args):
    return [PY, str(C.ROOT / script_args[0])] + script_args[1:]


def detect_terminal():
    for name in ("gnome-terminal", "konsole", "xfce4-terminal", "mate-terminal", "xterm", "x-terminal-emulator"):
        if shutil.which(name):
            return name
    return None


def spawn_window(title, cmd, size, index, terminal):
    cols, rows = size
    if sys.platform == "win32":
        return subprocess.Popen(cmd, cwd=C.ROOT, creationflags=subprocess.CREATE_NEW_CONSOLE)
    if sys.platform == "darwin":
        line = f"cd {shlex.quote(str(C.ROOT))}; " + " ".join(shlex.quote(c) for c in cmd)
        script = f'tell application "Terminal" to do script "{line}"'
        return subprocess.Popen(["osascript", "-e", script])
    if terminal == "gnome-terminal":
        args = ["gnome-terminal", f"--title={title}", f"--geometry={cols}x{rows}", "--"] + cmd
    elif terminal == "konsole":
        args = ["konsole", "-p", f"tabtitle={title}", "--separate", "-e"] + cmd
    elif terminal in ("xfce4-terminal", "mate-terminal"):
        args = [terminal, f"--title={title}", f"--geometry={cols}x{rows}", "-x"] + cmd
    elif terminal == "xterm":
        # okna węzłów układane w siatkę obok środowiska i bramy
        if index == 0:
            geo = f"{cols}x{rows}+0+0"
        elif index == 1:
            geo = f"{cols}x{rows}+0+560"
        else:
            k = index - 2
            geo = f"{cols}x{rows}+{620 + (k % 2) * 650}+{(k // 2) * 230}"
        args = ["xterm", "-T", title, "-fa", "Monospace", "-fs", "8", "-bg", "black", "-fg", "white",
                "-geometry", geo, "-e"] + cmd
    else:
        args = [terminal, "-e"] + cmd
    return subprocess.Popen(args, cwd=C.ROOT, start_new_session=True)


def spawn_tmux(procs, session):
    if not shutil.which("tmux"):
        sys.exit("tmux nie jest zainstalowany")
    subprocess.run(["tmux", "kill-session", "-t", session], stderr=subprocess.DEVNULL)

    def sh(script_args):
        return " ".join(shlex.quote(c) for c in cmd_for(script_args))

    name, _, args, _ = procs[0]
    subprocess.run(["tmux", "new-session", "-d", "-s", session, "-n", name, "-x", "220", "-y", "50",
                    "-c", str(C.ROOT), sh(args)], check=True)
    name, _, args, _ = procs[1]
    subprocess.run(["tmux", "new-window", "-t", session, "-n", name, "-c", str(C.ROOT), sh(args)], check=True)
    nodes = procs[2:]
    subprocess.run(["tmux", "new-window", "-t", session, "-n", "wezly", "-c", str(C.ROOT),
                    sh(nodes[0][2])], check=True)
    for _, _, args, _ in nodes[1:]:
        subprocess.run(["tmux", "split-window", "-t", f"{session}:wezly", "-c", str(C.ROOT), sh(args)], check=True)
        subprocess.run(["tmux", "select-layout", "-t", f"{session}:wezly", "tiled"], check=True)
    subprocess.run(["tmux", "select-window", "-t", f"{session}:0"])


def shutdown_all(scen_cfg):
    scen = C.Scenario(scen_cfg)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    msg = json.dumps({"type": "SHUTDOWN"}).encode()
    for who in [C.ENV_NAME, C.SINK_ID] + scen.node_ids:
        try:
            s.sendto(msg, scen.addr(who))
        except OSError:
            pass
    s.close()


def send_ignite(scen_cfg, x=None, y=None):
    scen = C.Scenario(scen_cfg)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.sendto(json.dumps({"type": "IGNITE", "x": x, "y": y}).encode(), scen.addr(C.ENV_NAME))
    s.close()


def main(argv=None):
    ap = argparse.ArgumentParser(description="FireNet - uruchomienie symulacji sieci sensorycznej w konsolach")
    ap.add_argument("--wezly", type=int, default=8, help="liczba węzłów (domyślnie 8)")
    ap.add_argument("--seed", type=int, default=None, help="ziarno losowania topologii i pożaru")
    ap.add_argument("--skala", type=float, default=None, help="przyspieszenie czasu (domyślnie x10)")
    ap.add_argument("--zaplon", type=float, default=None,
                    help="czas automatycznego zapłonu w s symulacji (domyślnie 300); -1 = tylko ręcznie")
    ap.add_argument("--punkt", type=float, nargs=2, metavar=("X", "Y"), default=None, help="miejsce zapłonu w m")
    ap.add_argument("--wiatr", type=float, default=None, help="kierunek wiatru w stopniach (0 = wschód)")
    ap.add_argument("--bateria", type=float, default=None, help="pojemność baterii węzła w J")
    ap.add_argument("--tryb", choices=["okna", "tmux", "bez-okien"], default="okna",
                    help="okna = osobne okna terminala, tmux = sesja tmux, bez-okien = logi do plików")
    ap.add_argument("--terminal", default=None, help="wymuś emulator terminala (Linux), np. xterm")
    ap.add_argument("--czas", type=float, default=None,
                    help="po ilu sekundach rzeczywistych zakończyć symulację (domyślnie: na żądanie)")
    args = ap.parse_args(argv)

    overrides = {"fire": {}, "node": {}}
    if args.skala:
        overrides["time_scale"] = args.skala
    if args.zaplon is not None:
        overrides["fire"]["auto_ignite_at"] = None if args.zaplon < 0 else args.zaplon
    if args.punkt:
        overrides["fire"]["ignition_point"] = list(args.punkt)
    if args.wiatr is not None:
        overrides["fire"]["wind_dir_deg"] = args.wiatr
    if args.bateria:
        overrides["node"]["battery"] = args.bateria

    terminal = None
    if args.tryb == "okna" and sys.platform.startswith("linux"):
        terminal = args.terminal or detect_terminal()
        if terminal is None:
            print("Nie znaleziono emulatora terminala - używam tmux.")
            args.tryb = "tmux"

    start_delay = {"okna": 6.0, "tmux": 3.0, "bez-okien": 2.0}[args.tryb]
    cfg = C.make_scenario(args.wezly, args.seed, overrides, start_delay=start_delay)
    if (C.RUN_DIR / "logs").exists():
        shutil.rmtree(C.RUN_DIR / "logs")
    (C.RUN_DIR / "brama_podsumowanie.json").unlink(missing_ok=True)
    C.save_scenario(cfg)
    procs = process_list(cfg)

    C.setup_console("FireNet - Sterowanie")
    print(f"{C.BOLD}FireNet - symulacja sieci sensorycznej do wykrywania pożarów lasu{C.RESET}")
    print(f"Scenariusz: {len(cfg['nodes'])} węzłów, las {cfg['area'][0]:.0f}x{cfg['area'][1]:.0f} m, "
          f"zasięg radia {cfg['comm_range']:.0f} m, czas x{cfg['time_scale']:g}, ziarno {cfg['seed']}")
    for nid, p in cfg["nodes"].items():
        print(f"  węzeł {nid:>2}: ({p[0]:6.1f}, {p[1]:6.1f})")

    children = []
    if args.tryb == "okna":
        for i, (_, title, sargs, size) in enumerate(procs):
            children.append(spawn_window(f"FireNet - {title}", cmd_for(sargs), size, i, terminal))
            time.sleep(0.15)
        print(f"Otwarto {len(procs)} okien konsoli.")
    elif args.tryb == "tmux":
        spawn_tmux(procs, "firenet")
        print("Uruchomiono sesję tmux 'firenet'. Podgląd: tmux attach -t firenet "
              "(okna: 0 środowisko, 1 brama, 2 węzły; przełączanie Ctrl-b n)")
    else:
        (C.RUN_DIR / "logs").mkdir(parents=True, exist_ok=True)
        env = dict(os.environ, FIRENET_HEADLESS="1", PYTHONUNBUFFERED="1")
        for name, _, sargs, _ in procs:
            out = open(C.RUN_DIR / "logs" / f"{name}.out", "w", encoding="utf-8")
            children.append(subprocess.Popen(cmd_for(sargs), cwd=C.ROOT, env=env, stdout=out,
                                             stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL))
        print(f"Uruchomiono {len(procs)} procesów w tle, logi w {C.RUN_DIR / 'logs'}")

    try:
        if args.czas is not None:
            time.sleep(args.czas + start_delay)
        else:
            print("\nKomendy: ogien [x y] - podpal las | koniec - zamknij wszystko")
            while True:
                line = input("> ").strip().lower().split()
                if not line:
                    continue
                if line[0] in ("koniec", "q", "quit", "exit"):
                    break
                if line[0] in ("ogien", "ogień", "pozar", "pożar"):
                    if len(line) >= 3:
                        send_ignite(cfg, float(line[1]), float(line[2]))
                    else:
                        send_ignite(cfg)
    except (KeyboardInterrupt, EOFError, ValueError):
        pass
    shutdown_all(cfg)
    if args.tryb == "bez-okien":
        for p in children:
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()
    summary_file = C.RUN_DIR / "brama_podsumowanie.json"
    time.sleep(0.5)
    if summary_file.exists():
        s = json.loads(summary_file.read_text(encoding="utf-8"))
        print_summary(s)


def print_summary(s):
    print(f"\n{C.BOLD}Podsumowanie (z bramy){C.RESET}")
    if s.get("ignition"):
        ig = s["ignition"]
        print(f"  zapłon:            {C.fmt_sim_time(ig['t'])} w ({ig['x']:.0f}, {ig['y']:.0f})")
    if s.get("alarm"):
        print(f"  alarm w bramie:    {C.fmt_sim_time(s['alarm']['t'])}, pierwszy węzeł {s['alarm']['node']}")
    if s.get("detection_delay") is not None:
        print(f"  czas wykrycia:     {s['detection_delay']:.0f} s symulacji")
    if s.get("fire_estimate"):
        fx, fy = s["fire_estimate"]
        print(f"  szacowane ognisko: ({fx:.0f}, {fy:.0f})")
    if s.get("pdr") is not None:
        print(f"  PDR:               {s['pdr']:.1%} ({s['reports_received']}/{s['reports_expected']})")
    if s.get("mean_latency") is not None:
        print(f"  śr. opóźnienie:    {s['mean_latency']:.2f} s symulacji")


if __name__ == "__main__":
    main()
