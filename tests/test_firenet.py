import json
import random

from firenet import common as C
from firenet import launcher
from firenet.forest import BURNING, UNBURNED, Forest


def make_forest(**fire):
    cfg = C.deep_merge(C.DEFAULTS, {"fire": fire})
    return Forest(cfg, random.Random(1))


def test_fire_spreads_downwind():
    f = make_forest(wind_dir_deg=0.0, wind_strength=1.5)
    f.ignite(200, 150, 0)
    for _ in range(40):
        f.step()
    cells = [(iy, ix) for iy in range(f.ny) for ix in range(f.nx) if f.state[iy][ix] != UNBURNED]
    mean_x = sum(ix for _, ix in cells) / len(cells) * f.cell
    assert len(cells) > 20
    assert mean_x > 220


def test_sensor_reacts_to_fire():
    f = make_forest()
    f.sens["glitch_prob"] = 0.0
    calm_t, calm_co, _ = f.read(200, 150, 0)
    f.ignite(200, 150, 0)
    for _ in range(10):
        f.step()
    hot_t, hot_co, hot_h = f.read(205, 155, 100)
    assert hot_t > calm_t + 50
    assert hot_co > calm_co
    assert f.cell_state_at(200, 150) in (BURNING, 2)


def test_topology_is_connected_and_prr_model():
    cfg = C.make_scenario(8, seed=3)
    scen = C.Scenario(cfg)
    seen, stack = {C.SINK_ID}, [C.SINK_ID]
    while stack:
        for nb in scen.neighbors(stack.pop()):
            if nb not in seen:
                seen.add(nb)
                stack.append(nb)
    assert seen == set(scen.positions)
    a, b = scen.node_ids[:2]
    assert 0.0 <= scen.prr(a, b) <= 1.0
    scen.positions[99] = (scen.positions[a][0] + 10, scen.positions[a][1])
    assert scen.prr(a, 99) == 1.0


def test_energy_model_grows_with_distance():
    e = C.EnergyModel(C.DEFAULTS)
    assert e.tx(100) > e.tx(10) > e.rx() > 0


def test_end_to_end_detection(tmp_path):
    launcher.main(["--tryb", "bez-okien", "--seed", "1", "--skala", "40", "--zaplon", "60",
                   "--punkt", "200", "200", "--czas", "25"])
    summary = json.loads((C.RUN_DIR / "brama_podsumowanie.json").read_text(encoding="utf-8"))
    assert summary["alarm"] is not None
    assert summary["detection_delay"] is not None and summary["detection_delay"] > 0
    assert summary["pdr"] > 0.8
    for nid in summary["nodes"]:
        log = (C.RUN_DIR / "logs" / f"wezel_{int(nid):02d}.out").read_text(encoding="utf-8")
        assert "Traceback" not in log
