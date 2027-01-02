# Hardware Engineering Skills

**Your AI agent checks a circuit board with calculations, not opinions.**

[![CI](https://github.com/bytarik/hardware-engineering-skills/actions/workflows/ci.yml/badge.svg)](https://github.com/bytarik/hardware-engineering-skills/actions/workflows/ci.yml)
![Python 3.10+, no packages to install](https://img.shields.io/badge/python-3.10%2B%20stdlib--only-green.svg)
![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)
[![Listed in Awesome Agent Skills](https://sagargupta.online/awesome-skills/badge.svg)](https://github.com/Sagargupta16/awesome-skills)

Ask an AI model to review a schematic and it will say something plausible. With `pcb-design` it reads your KiCad files and finds wiring mistakes straight away. With the limits from the datasheets it also calculates voltages, currents, and heat, and shows the number that breaks a limit. What it could not check, it says.

```bash
npx skills add bytarik/hardware-engineering-skills
```

Then tell your agent: *"Use pcb-design to review this KiCad board."*

It works with Claude Code, Codex, Gemini CLI, and other agents that read [Agent Skills](https://agentskills.io). [Other ways to install](docs/details.md#other-ways-to-install)

## See it work

The [example board](examples/load-switch) turns 12-24 V into 5 V, switches a radio on and off, and drives an infrared LED. Three resistors have the wrong value: `R3` and `R4` are swapped, and `R6` is too small. KiCad's electrical rules check cannot see that, because every wire is in the right place.

![Three faults found on the example board: a transistor that stays off, an LED with too much current, and a resistor that gets too hot](docs/example.svg)

To try this example without installing anything:

```bash
git clone https://github.com/bytarik/hardware-engineering-skills && cd hardware-engineering-skills
python3 skills/pcb-design/scripts/board_graph.py check examples/load-switch/board-graph.json examples/load-switch/netlist.xml
```

<details>
<summary>What the command prints (shortened)</summary>

```text
VIOLATION [gate-drive]    Q1 gets 0.44 to 0.49 V between gate and source through R4, below its 1.3 V threshold; it stays off
VIOLATION [led-peak]      D2 pulse current through R6: 0.872 A > 0.5 A (174%)
VIOLATION [resistor-heat] R6 in the LED string: 0.358 W > 0.25 W (143%)
REVIEW    [fmea-fb-open-overvoltage] single fault (R1 open or R2 short) drives +5V toward 24.5 V -> exceeds C2 (10V cap), C3 (10V cap)
GRAPH VERDICT (rc=1): violations=3 | review=10
```

`VIOLATION` is a broken limit, `REVIEW` a question for you, `MISSING` something it could not check.

</details>

Without [ngspice](https://ngspice.sourceforge.io), which comes with KiCad, add `--allow-no-spice`. Swap `R3` and `R4`, make `R6` 15 ohm, and the three violations are gone. Some `REVIEW` lines stay: they are questions a person has to answer.

## What to ask

| You have | Tell your agent | You get |
|---|---|---|
| A KiCad project, finished or half drawn | *"Review this board."* | Wiring mistakes, ERC, DRC, decoupling, and a list of what nobody checked |
| A regulator, motor stage, or power switch | *"Calculate the power blocks."* | Voltages, currents, and heat, and how close each is to its limit |
| One question | *"Is this 0.3 mm via enough for 5 A?"* | One calculation |
| A new revision | *"Compare this revision with the old one."* | Every changed part, connection, and track. With a list of the planned changes, also what was not planned |
| Files for the factory | *"Check my Gerber, BOM, and CPL files before I order."* | Gerbers that do not match the board, missing parts, open vias in pads |
| An idea for a board | *"Design a board that ..."* | A plan, a checked schematic and layout, and a bring-up list |
| A product, not only a board | *"Use hardware-product-engineering to ..."* | Market, parts cost, margin, rules that apply, firmware and factory checks |

Prefer the command line? `python3 skills/pcb-design/scripts/run_checks.py <project folder>` checks a whole project without an agent. It also notices design rules that were switched off: on an older version of a [public battery board](docs/details.md#the-second-drc), KiCad reported nothing, and the second look found copper 0.1 mm from a hole that had shorted 3.3 V to ground for one user. [All scripts](docs/details.md#scripts-of-pcb-design)

## How good is it?

It was measured blind. AI models that knew nothing about the tool were asked for realistic design faults. The code was frozen before that, and every miss was counted. This is how it did on the first try on three new boards:

| Board | Datasheet limits entered by | Faults found | False violations without a fault |
|---|---|---|---|
| 24 V controller, 144 parts (round 4) | the agent that designed the board | 8 of 20 (40 %) | 0 |
| Motor driver, 90 parts (round 6) | the developer of the tool | 15 of 20 (75 %) | 0 |
| 12 V power distribution, 414 parts (round 7) | the developer of the tool | 15 of 18 (83 %) | 1, and 2 more until 8 unreadable part values were rewritten by hand |

**Expect something in this range on your first board, and the lower end if you enter few limits.** The rounds differ in the board, in who entered the limits, and in the faults that were picked, so do not read the rising numbers as progress. In round 7 the developer had also stored 94 hand calculations as formulas, and 8 of the 15 faults were found only through them. Of the fault kinds that no earlier round had contained, round 6 found 3 of 7.

**It misses faults, and a clean result is not a guarantee.** It does not judge comparator polarity, AC-coupling values, or control-loop stability.

**False alarms:** on 82 public designs the wiring rules print 22 violation lines. About half of them look like real faults of those boards, such as a crossed USB pair. The rules were tuned on these designs, so expect more on yours.

Round 7 tested version 1.3.1. Its three misses and its false alarm are corrected in 1.4.0, which has not had a blind round of its own. All rounds and every miss: [BLIND-TRIALS.md](BLIND-TRIALS.md). The second skill, `hardware-product-engineering`, has not been measured.

## Three rules it follows

1. **Not checked is not passed.** If a limit is missing, the answer is `MISSING` and exit code 2, never "looks good".
2. **First each regulator and switch, then the whole board,** at the lowest and the highest input voltage.
3. **Nobody approves their own work.** A critical board needs a second reader, a person or a fresh agent session, and written evidence.

## Is it the right tool for you?

| You want | Use |
|---|---|
| Your board checked against the limits of its datasheets, with a list of what was not checked and a measured hit rate | This one |
| An automatic review with little to enter: built-in regulator tables, SPICE, EMC rules, distributor searches, a GitHub Action | [kicad-happy](https://github.com/aklofas/kicad-happy) |
| An agent that draws and moves things inside the open program | A KiCad server such as [KiCAD-MCP-Server](https://github.com/mixelpixx/KiCAD-MCP-Server) |

You can use them side by side. The weak point of this one: the full calculation needs limits from the datasheets, and it gets better with every hand calculation you store beside them. Your agent can enter both, but that takes time, and you should check them.

## What you need

- **Python 3.10 or newer.** Nothing to `pip install`. Tested on Linux, macOS, and Windows.
- **ngspice** for a second opinion on the calculations. It comes with KiCad and is optional.
- **KiCad 5 to 10 files** are read directly. ERC and DRC need KiCad 9 or 10, not older than the project.
- **EasyEDA Pro and Altium:** the calculators and guides work. The wiring checks work if you can export a netlist as KiCad XML.

## What is inside

| Skill | Use it for |
|---|---|
| [`pcb-design`](skills/pcb-design/SKILL.md) `1.4.0` | Reviewing or designing a board |
| [`hardware-product-engineering`](skills/hardware-product-engineering/SKILL.md) `1.0.1` | Turning a board into a product you can sell |

More: [scripts, phases, standards, manual install](docs/details.md) · [all commands](skills/pcb-design/references/09-commands.md) · [blind trials](BLIND-TRIALS.md)

## Safety

This is a check before you build, not a certificate. Mains, high voltage, batteries, medical, automotive, and other safety-critical hardware still need a qualified engineer, laboratory tests, and the approvals of your country.

## Help

Did it miss a fault or raise a false alarm? [Open an issue](https://github.com/bytarik/hardware-engineering-skills/issues) with the netlist or a small part of it. A missed fault is the most useful thing you can send.

## License

[MIT](LICENSE). In plain words: you may use, change, share, and sell it, at work too. Keep the copyright and license text in every copy of the code. There is no warranty, and the authors are not liable. This is a summary; the [license text](LICENSE) is what counts.
