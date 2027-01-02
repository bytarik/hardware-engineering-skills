# Blind trials of the board graph

How well does `board_graph.py` find design faults that its author did not choose? These are the raw results, misses included.

## Method

- **Boards:** two real designs. *Vehicle*: 18-56 V battery, two 25 A motor bridges, three regulators, CAN, brake chopper, several hundred parts. *Sensor*: USB 5 V, one buck regulator, radio module, radar, infrared transmitter. They are private, so parts are described here instead of named.
- **Pickers:** two different AI models (A and B, see the table), each in a fresh session. They got a parts, net, and track list and the request to pick ten realistic design faults per board. They were not told that a tool exists or what it looks at.
- **Order:** the code was frozen (SHA-256) and the scoring rule written before any fault was seen. Each fault was applied alone and the run compared with the untouched board.
- **Found** means a new `VIOLATION` on the right part for the right physical reason. A `REVIEW` line or a `MISSING` does not count.
- **Scoring** was checked line by line by the second model; its corrections lowered round 1 from 20 to 19 and round 3 from 15 to 14 (right alarm, wrong reason).
- **Left out:** faults that do no harm. Round 1: a moved part that lost its tracks. Rounds 2 and 3: three phase outputs reduced to one or two vias, where an unbroken pour on the same layer carries the current.

## Results

| Round | Picked by | Found | Partly (`MISSING`) | Hint (`REVIEW`) | Missed | Counted |
|---|---|---|---|---|---|---|
| 1 | A and B | 19 (49 %) | 0 | 5 | 15 | 39 |
| 2 | A and B | 26 (68 %) | 1 | 4 | 7 | 38 |
| 3 | B | 14 (74 %) | 0 | 1 | 4 | 19 |
| 4, **another board** | B | 8 (40 %) | 1 | 0 | 11 | 20 |
| 5, same board as 4 | B | 17 (85 %) | 1 | 0 | 2 | 20 |

**Rounds 4 and 5** use the 24 V field controller described [below](#a-new-board-designed-with-the-skill) (144 parts, four layers). Its description was written by the agent that designed it, not by the authors of the tool. Round 4 is the most honest number on this page: on a new board with somebody else's description, fewer than half of the faults were found. Most misses had one cause. What the designer had calculated by hand (input thresholds, measuring ranges, a current limit set by a resistor, ripple injection) was in a text file, so no check repeated it when a part changed. Since then such calculations are stored as [`formulas`](skills/pcb-design/assets/board-graph-schema.md#the-designers-own-numbers-formulas), next to supply ranges, bus addresses, and reset levels.

For round 5 the description was completed from the datasheets (24 formulas, 10 supply ranges) by someone who had seen the faults of round 4, and the picker, a fresh session, chose mostly the same kinds again: 14 of its 20 were of kinds round 4 had contained, and one more had come up in a review. Of the 5 kinds that round 4 had not contained, it found **3**; with five faults, one more or less is 20 %. So the step from 40 % to 85 % has three causes that cannot be told apart: new rules, a more complete description, and a picker who likes the same faults. In round 5 the placement check of capacitors ran too, in round 4 it did not; no fault of round 5 depended on it.

The untouched boards produced no false violation in any round. One violation on the vehicle board is real: the current-limit resistor of a power switch was chosen from the typical curve (1.16 A planned, 1.09 A guaranteed).

Between the rounds the gaps were closed and limits from the datasheets were added to the two board descriptions, so a fault of a kind seen before is easier. Counting only kinds of faults that round 1 did not contain, round 2 found **7 of 11**. In round 3, 16 of the 19 faults were of kinds seen before, and **1 of the 3** new kinds was found. Round 3 was not planned: a second run of picker B was opened only after the rules of round 2 were finished, which makes it a fair test of them, but a small one.

## What was missed since round 2

| Fault | Round | Why |
|---|---|---|
| Freewheel diode of an output the wrong way round; 5 V protection diode on an RS-485 line that goes to 12 V | 5 | Both parts stood in a block "not calculated, because ...". Rules added after the round |
| One via left for a 4.5 A rail | 4, 5 | `MISSING`: the copper solver finds no connection and says so; DRC reports the open net |
| Gate Zener diode removed; input FET with 315 mOhm in a `series` block; typed current limit beside its resistor; ADC input above its supply; 5 V chip on 3.3 V; address clash on I2C; digital-input threshold; measuring shunt; ripple capacitor; pull-up instead of pull-down on a driver enable | 4 | Silent in round 4. Each has a rule or a formula now |
| Input capacitor of the regulator moved 25 mm away | 4 | Silent in the board graph. A loop of more than 30 mm is a `REVIEW` now, and `pcb_audit.py decoupling` measures the distance |
| Comparator inputs swapped; brake threshold moved below the battery voltage | 2; 3 | No rule knows the intended polarity. A threshold is checked only when `trip_v` and `trips` are given for the pin, and they were not |
| Ripple-injection capacitor of a constant-on-time regulator removed | 3 | Loop stability is not calculated; it is listed as an open question |
| AC-coupling capacitor of a gate drive far too small; its DC-restore diode removed | 2; 3 | Transient gate drive is not modelled |
| Input switch MOSFET with source and drain swapped | 2 | It was described as a `series` part, where a forward body diode may be intended. Describe it as a `switch` |
| Flyback diode removed from a coil that leaves the board | 2, 3 | `REVIEW` only: the tool cannot know that the connector carries a coil |
| Hot loop enlarged by moving the input capacitors 28 mm | 2 | `REVIEW` only: the edge time of the switch was assumed, and an assumption alone never makes a violation |
| Air temperature above the rating of several parts | 2 | Rule added after round 2, works when `ta_max` is given |
| Gate divider resistors swapped (picked by both); bootstrap capacitor to ground | 2 | Rule added after round 2; round 3 contained neither |
| Charge-pump capacitor to ground | 2, 3 | Rule added after round 2. In round 3 it fired but measured from the wrong supply pin; corrected since |
| A power net drawn 0.10 to 0.15 mm wide | 2 | Two errors corrected after round 2; found in round 3 |

## A public board against its own history

The [LibreSolar BMS C1](https://github.com/LibreSolar/bms-c1) is a tested 16-cell, 100 A battery board: about 210 parts, 4 layers, 5 sheets, CERN-OHL-W. Its issue list says what really went wrong, which makes it an answer key. Of nine reports, **3 were found before reading them, 3 only by rules that were added after reading, and 3 not at all.** The findings on the current version (v0.4.2, commit `7c2dcc1`) were written down **before** the README, test report, and issues were read. This is one board, and not a fourth blind round: the tool was corrected on it, mostly false alarms.

| Reported by its users or maker | Result |
|---|---|
| [Voltage spikes destroy the buck converter](https://github.com/LibreSolar/bms-c1/issues/68) | **Found before reading:** the TVS clamps at 113 V, above the converter (85 V) and the MOSFETs (80 V) |
| [Battery voltage too close to ground](https://github.com/LibreSolar/bms-c1/issues/10) | **Found before reading:** five net pairs at 67 V or more, 0.21 to 0.35 mm apart; a correction made later added a sixth |
| [87 to 91 C at 100 A without heat sink](https://github.com/LibreSolar/bms-c1/issues/42), 66 to 67 C above the room | **Calculated before reading:** MOSFETs 45 C (average one) to 64 C (busiest one) above the air, from the datasheet's test-board value. The agreement is partly luck: the FETs do not heat each other in this calculation, and the busiest one is assumed to carry 1.2 times its share |
| [Locating hole of the USB socket shorts 3.3 V to ground](https://github.com/LibreSolar/bms-c1/issues/55) (v0.4.0) | KiCad's DRC does not mention it, the rule was 0. Found by the second DRC with that rule back on, **added after** reading the issue |
| [MOSFET with the wrong pin order](https://github.com/LibreSolar/bms-c1/issues/36) (v0.3.1) | Found by the rule for transistor packages, **added after** reading. It reports the old version and is silent on the corrected one |
| [Copper thickness in the note differs from the stackup](https://github.com/LibreSolar/bms-c1/issues/47) | Found by the project scan, **added after** reading |
| [Is the reverse-polarity diode the wrong way round?](https://github.com/LibreSolar/bms-c1/issues/40) | **Not found.** Nothing calculates this part; it is only listed as not calculated |
| [Pulse current of a small diode](https://github.com/LibreSolar/bms-c1/issues/33) | **Not found**, same reason |
| [An unneeded diode](https://github.com/LibreSolar/bms-c1/issues/69) | **Not found**, same reason |

The tool also reported two push-pull outputs on one CAN receive line. The schematic notes that only one of the two transceivers is fitted, but neither is marked so. Its first run on this board raised 17 violations, and **10 of them were judged false** and corrected. A stricter review of those corrections brought two lines back, so nine are reported today: the clamp, the two outputs, six spacings, and one via on the 100 A path, calculated at 41 C above the air with a limit of 40 C. That last one is a borderline result of a simple model, not a proven fault.

## A new board designed with the skill

An agent that knew nothing of this project got a one-page wish list (24 V field controller: four 1 A outputs, digital and 4-20 mA inputs, CAN, RS-485, USB-C) and a frozen copy of the skill, and was asked for a blunt log. Result after about 40 minutes: 143 parts, four layers, ERC 0, DRC 0, nothing unrouted. The board has not been built.

- **Mistakes it caught:** 3.9 V fault signals on pins that stand 3.6 V, a clamp that protected nothing, too little headroom for 3.3 V on USB power, an output capacitor that was too small, surge clamps on one via or none, open vias in soldered pads, a 24 V track too close, and four wrong assumptions about parts.
- **False alarms:** four, all one cause. The logic input of a high-side switch was taken for its supply pin.
- **Missed, found by a second reader:** `DE` and `RE` of the RS-485 chip joined without a resistor, so the bus driver is undefined during reset. The pin ledger had a correct quote for each pin and the wrong conclusion for the pair.

The false alarm and the miss are corrected and have tests. The same agent then revised the board with the corrected skill. Looking for more faults of that kind, it found one that no script here could see: the boot program of the microcontroller drives one pin high, and that pin switched an output on. (Such pins are now listed for the reader; what the boot program does with them still has to be looked up.) Revision 0.2 moves it and adds the missing resistor: 144 parts, ERC 0, DRC 0, and no copper changed outside the plan. The agent also fed the change check four wrong revisions. Two got through, a resistor to the wrong rail and a resistor of the wrong value; a plan can now say both (`expect`).

One board by one agent is an example, not a measurement.

## Limits of this test

- Three boards, 136 counted faults, and pickers that are AI models rather than engineers with field returns. The same model families were used while developing the checks, so they may share blind spots.
- The board descriptions were filled in carefully. With empty limits the tool answers `MISSING`, not a verdict.
- A later version is not automatically better: repeat the test after changing rules, with new faults.

## Run it on your own board

1. Get `check` to return 0 or only known findings on the untouched board.
2. Ask someone who does not know the rules for ten faults. Change the netlist or a copy of the layout, one fault at a time.
3. Compare the new lines with the untouched run, and write down the misses too. An [issue](https://github.com/bytarik/hardware-engineering-skills/issues) with a missed fault helps most.
