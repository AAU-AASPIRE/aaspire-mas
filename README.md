<img src=".github/icon.png" alt="" width="96" align="right">

# aaspire-mas
The multi-agent orchestrator of the line: product, order and resource agents that bid for process steps using the AASs' capabilities, on a small runtime of its own (`aaspire_mas`: agents, behaviours, conversations, a clock that can run simulated time, tracing; in-process or over Zenoh).

| Agent | What it does |
| --- | --- |
| Order agent | Takes an order (an `order` message, or `POST /orders`; from the line's order manager, aaspire-tools' `modorder`, with the order's and its Process AAS's ids, which then asks `GET /orders/state` and may `POST /orders/end`) and starts a product agent per unit |
| Product agent | Follows its product's recipe: a call for proposals per step to the resource agents, chooses, has the product carried there (the shuttles bid too), accepts, waits for the result |
| Resource agent | One per module and shuttle, from its AAS: proposes for the capabilities it offers, and where a skill is missing plans one (modplan) and creates it online (modsync) before it runs the step |

The resource agents run a skill over the module's OPC UA server ([modlink](https://github.com/AAU-AASPIRE/aaspire-tools),
`--executor opcua`), through the AAS server and the DMP (`--executor dmp`), or simulated.

A unit whose inspection did not pass drops its remaining steps and looks for the capability `Rejecting` (the rejecting module);
its AAS says NOK. To see it: `--reject-every N` in simulation, or the inspection module's skills `FailNext` and `FailEvery`,
run between two units through the gateway (`POST /line/skill`).

With `--records <folder>` (and `--mongo`) an order that ends leaves its batch record there: one AASX file with the order's and
its units' AASs and the inspection images in it, and the same as a page to read. Later or by hand:
`python -m aaspire_mas.batch_record <order AAS ID> --mongo <url>`.

```powershell
python -m pip install -e ".[test]"
python -m aaspire_mas --aas http://localhost:8081 --mqtt localhost:1883     # an agent per module, started on the AAS server's events; Zenoh on :7447
python -m pytest                                                            # with the aseptic line and the tools beside this repository
```

The broker runs in the lab stack ([deploy](https://github.com/AAU-AASPIRE/deploy), `aas/`).

**The planned line on the planar table** (`aaspire_mas.baby`): the same agents on the lab's 3 × 4 table, one
filler and two stoppering modules. A product agent asks the resource agents for quotes of its next step, books
the module that has it done first (by priority) and plans the one after it when that is done; a transport agent has the table route their shuttles (planar-controller's
planner), and each unit is carried from dock to dock on its shuttle. One resource agent per module
holds its module while it is ready and runs its skills over OPC UA (`baby/module_resource.py`). Each unit
has its own minimal AAS, derived from its product type and referring to its batch (`units.py`); the agents
speak as their AAS IDs in the I4.0 frame of VDI/VDE 2193-1.

```powershell
python -m aaspire_mas.baby --table lab --units 6                                   # the negotiation alone, simulated time
python -m aaspire_mas.baby.planned_line --units 6 --shuttles 3                     # carried by the table, simulated
python -m aaspire_mas.baby.planned_line --table sim --driver pmc --units 6 --shuttles 3 --live   # on Planar Motor's PMC or its simulator
python -m aaspire_mas.baby.planned_line --fault stopper-1@30:20             # D6: a module aborts 30 s in, recovered 20 s later
python -m aaspire_mas.baby.planned_bench [label]                                   # the scenarios, 5 runs each, to planned-bench.jsonl
python -m aaspire_mas.gateway --connect tcp/localhost:7447 --http 8096             # the line's state, unit mode and commands for the web UI
python -m aaspire_mas.gateway --http 8096 --orchestrator bt --controller http://localhost:8090 --orders http://localhost:8098 \
    --store http://localhost:7878 --aas http://localhost:8081                      # the same for the behaviour tree's line, without agents
```

The studies of the agents, made once for a paper or a decision, are beside the package: `python studies/<name>.py --help`.

The gateway is the line's PackML state machine (start, hold, unhold, stop, abort, reset; `mode`: Production,
Maintenance, Manual, while Stopped or Aborted). It passes each command to the agents as a person's order
(`control/<agent>`); each resource agent stops its module, sets its mode or recovers it, the transport agent
does the same for the table, and their states come back on `resource/<agent>/state`. The stop is strict: the
line is Stopped only once every machine shows Stopped, else it is aborted. The commands and their orders are
in `aaspire_mas/gateway.py`. With `--keys <file>` an order needs a person's key and is journaled in that person's name
(`python -m aaspire_mas.keys keys.json add <name>` makes one); reading and an abort need none.

A step that was begun and whose end nobody saw (the module lost or aborted, its agent crashed) is not done again: the vial
goes to quarantine, and its shuttle stays at the dock until the module is at rest. Each module's agent occupies its module
while it runs the line (`--executor opcua`; `opcua-step` occupies it for each step alone).

One orchestrator is in charge at a time, the agents (`mas`) or the behaviour tree (`bt`), switched while the line is Idle or
Stopped. Under `bt` the same commands go to bt-controller and the order manager, and the line's state and its machines are read
there and in the state store (`aaspire_mas/behaviour_tree.py`); no agent has to run.

The web UI's simulation runs its lines on these agents: `python -m aaspire_mas.simulation --http 8097` takes a line and
gives its runs back (`POST /simulate/runs`), each in simulated time on planar-controller's simulated table
(`aaspire_mas/baby/simulate.py`). It is a program of its own: it joins no router and reaches no module. A run can also be
watched as it is computed (`/simulate/live`, `aaspire_mas/baby/live.py`): at the wall clock's pace, while a person
unplugs a module, plugs it in elsewhere, resets it or adds one.

A module unplugged from the line (its AAS's `Registration`, written by deploy's registration service) keeps its
resource agent, which quotes Unavailable and stands nowhere on the table. Plugged in again, or new to a running
line, it takes work after a person's `recover` (`python -m aaspire_mas.governance <agent> recover --by <name>`),
since a Reset homes its axes. The rules are in `aaspire_mas/protocols/modules.py`, a batch with a module
unplugged in `tests/test_disconnected.py`.

The agents of an AAS server's line run on the planar table with `python -m aaspire_mas --aas <server> --table auto
[--driver pmc]` (`aaspire_mas/line/__main__.py`). With `--table auto` the table's route layout (the docks and the waiting places) is made from where
the modules' AASs place them, and made again while the line runs when a module stands somewhere new: the steps at the
docks end, the shuttles stop for a moment and go on in the new layout. To see the layout for the modules as they stand
now, and what is not good about it (reads only):

```powershell
python -m aaspire_mas.line.table --aas http://localhost:8081 --shuttles 3
```

`--without Stoppering` makes a run without a module that is on the network but not to be used (under repair, say): it gets
no agent and no dock, and nothing of the line resets it. Without this the agents bring every connected module to Execute.

Two small cases to look at slowly (one vial at two modules; two vials with a stoppering module to choose), every message
with its key and values, what each agent decided and the shuttles' ways, recorded from these agents in simulated time. The
web UI's *Agents (MAS)* page plays it:

```powershell
python -m aaspire_mas.line.story --out story.json
```

A live run is stopped by a file named `stop` in its `--out` folder, never by killing it (the PMC would keep
its connection open).
One package, `aaspire_mas`: the runtime, `aaspire_mas.protocols` and the line's agents in `aaspire_mas.line`. Part of [AASPIRE](https://github.com/AAU-AASPIRE/aaspire).
