# Blind trials of the board graph

How well does `board_graph.py` find design faults that its author did not choose? These are the raw results, misses included.

## Method

- **Boards:** two real designs in rounds 1 to 3, three more [later](#results). *Vehicle*: 18-56 V battery, two 25 A motor bridges, three regulators, CAN, brake chopper, several hundred parts. *Sensor*: USB 5 V, one buck regulator, radio module, radar, infrared transmitter. They are private, so parts are described here instead of named.
- **Pickers:** two different AI models (A and B, see the table), each in a fresh session. They got a parts, net, and track list (from round 4 on also the supply range and the loads) and the request to pick ten realistic design faults per board. They were not told that a tool exists or what it looks at.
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
| 6, **another new board, public** | B | 15 (75 %) | 1 | 0 | 4 | 20 |
| 7, **a third new board, public** | B | 15 (83 %) | 0 | 0 | 3 | 18 |

**Rounds 4 and 5** use the 24 V field controller described [below](#a-new-board-designed-with-the-skill) (144 parts, four layers). Its description was written by the agent that designed it, not by the authors of the tool. Round 4 is the most honest number on this page: on a new board with somebody else's description, fewer than half of the faults were found. Most misses had one cause. What the designer had calculated by hand (input thresholds, measuring ranges, a current limit set by a resistor, ripple injection) was in a text file, so no check repeated it when a part changed. Since then such calculations are stored as [`formulas`](skills/pcb-design/assets/board-graph-schema.md#the-designers-own-numbers-formulas), next to supply ranges, bus addresses, and reset levels.

For round 5 the description was completed from the datasheets (24 formulas, 10 supply ranges) by someone who had seen the faults of round 4, and the picker, a fresh session, chose mostly the same kinds again: 14 of its 20 were of kinds round 4 had contained, and one more had come up in a review. Of the 5 kinds that round 4 had not contained, it found **3**; with five faults, one more or less is 20 %. So the step from 40 % to 85 % has three causes that cannot be told apart: new rules, a more complete description, and a picker who likes the same faults. In round 5 the placement check of capacitors ran too, in round 4 it did not; no fault of round 5 depended on it.

**Round 6** uses a public motor driver for field-oriented control: 90 fitted parts, four layers, KiCad 10, never used before. Its description (limits, 20 formulas, 7 reset levels) was written from the datasheets **by the developer of the tool**, before any fault was picked; then description and code were frozen and the one run was scored. So 75 % is what the tool finds when somebody who knows it well describes the board with care. In round 4 somebody else did that, and it was 40 %. Two of the 15 (a missing gain resistor, a wrong current-sense filter) were found only because the description had a formula for them. Seven faults were of kinds that no earlier round on any board had contained, and **3 of the 7** were found, fewer than the half that had been set as the goal. One catch is thinner than it looks: gate resistors that were far too large were found by the heat of the slow edges, not by the dead time they also exceed.

**Round 7** uses a public 12 V power distribution board: 414 parts, four layers, KiCad 10, a four-switch buck-boost converter and ten protected outputs. The code was the published version 1.3.1. The description (97 parts with limits, 94 formulas) was again written from datasheets by the developer of the tool, before any fault was picked; the load currents are assumptions, because the project states none, and the picker was told them. Read the 83 % with care:

- **8 of the 15 were found only by a stored formula,** 7 by a rule. Earlier descriptions had 20 to 24 formulas, this one 94. Somebody who stores fewer finds fewer faults. Two kinds that no earlier round had contained, a missing compensation resistor and a fault timer that is far too long, are among the 8.
- **One alarm does not count:** a regulator input moved from 5 V to 12 V was reported as "not on the rail it is described on", not as an overvoltage. It is scored as missed.
- **The rules added after round 6 are still not tested.** Nobody picked a reversed capacitor, crossed SPI lines, or a distant crystal. An overloaded shunt was picked and found, but one with two connections, which had worked before.
- **Two picks were left out as harmless:** tracks of 0.25 mm on a net whose tracks were 0.2 mm wide before, and vias removed. In both nets an unbroken pour on one layer carries the current, which was confirmed from the pads and layers, not only by the tool. The list given to the picker said that pours exist, but not how they run.
- **Eight part values had to be rewritten first** (`1.5 Milliohm`, `10pf`, part numbers instead of values). With the original text the tool read `1.5 Milliohm` as 1.5 megaohm and printed two false violations.
- **On the board without a fault** it printed one false violation (two pads that share the name `REF**`) and one that looks real: the surge clamp lets 29 V through to 25 V capacitors.

Version 1.4.0 corrects what this round showed: the three misses, the false alarm, and the part values it could not read. With a description that uses the new fields, two of the three misses are violations on the same board, and the third is called an overvoltage. That is a repair, not a score. No blind round has been run on 1.4.0.

The untouched boards of rounds 1 to 6 produced no false violation. One violation on the vehicle board is real: the current-limit resistor of a power switch was chosen from the typical curve (1.16 A planned, 1.09 A guaranteed).

Between the rounds the gaps were closed and limits from the datasheets were added to the two board descriptions, so a fault of a kind seen before is easier. Counting only kinds of faults that round 1 did not contain, round 2 found **7 of 11**. In round 3, 16 of the 19 faults were of kinds seen before, and **1 of the 3** new kinds was found. Round 3 was not planned: a second run of picker B was opened only after the rules of round 2 were finished, which makes it a fair test of them, but a small one.

## What was missed since round 2

| Fault | Round | Why |
|---|---|---|
| Inductor of a four-switch buck-boost that saturates | 7 | This converter type was not calculated; the formula in the description compared with a fixed number instead of the limit of the part. Block type `buck_boost` added after the round |
| 3.3 V regulator with its input on the 12 V rail | 7 | Reported only as a difference between description and netlist. The check stopped there. It compares the new rail with the limit of the part now |
| Freewheel diode of a pump output removed | 7 | The diodes stood in a block "not calculated, because ...", and nothing said that the output needs one. A load can be declared `inductive` now |
| Electrolytic input capacitor the wrong way round | 6 | No rule looked at the poles of a capacitor. `cap-reversed` added after the round |
| Current shunts of 0.125 W that turn 0.26 W into heat | 6 | The current and the rating had been entered, and the tool skipped resistors with four connections without saying so. An error of the tool, corrected after the round |
| MISO and MOSI of the position sensor crossed | 6 | USB and I2C had such a rule, SPI did not. `spi-crossed` added after the round |
| Crystal moved 25 mm away from the controller | 6 | The run reported only spacing errors that the move had caused, not the reason, so it counts as missed. `decoupling` measures the distance now |
| Freewheel diode of an output the wrong way round; 5 V protection diode on an RS-485 line that goes to 12 V | 5 | Both parts stood in a block "not calculated, because ...". Rules added after the round |
| One via left for a rail of several amperes | 4, 5, 6 | `MISSING`: the copper solver finds no connection and says so; DRC reports the open net |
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

## Public boards: false alarms and planted faults

Blind rounds need a described board, so there are few of them. The rules that need nothing but the wiring can be tried on many boards. The boards of 26 public repositories, chosen for variety (an 800 V inverter, battery packs, chargers, isolated links, audio, radio, motor drivers, laboratory supplies; most of them drawn in KiCad 10), were run for the first time and every violation was traced to its cause. This is development, not a blind test: the rules were corrected on these boards, so the numbers below are the best case.

- **Silence that looked like a pass.** The command-line tool of KiCad 9 cannot open a KiCad 10 schematic, and many board files do not carry pin names. On such boards the wiring rules had nothing to compare and reported 0 violations. The names are now taken from the symbols in the schematic file.
- **False alarms.** The wiring rules of version 1.3.0 print 133 violation lines on 82 netlists of public boards (these and the ones used before, one netlist per design), the rules of 1.3.1 print 22. In the 27 netlists of the new boards 56 lines became 10, and those 10 come from six places: a USB pair that arrives crossed (four lines), two I2C buses joined (two lines), a transistor symbol whose pin order does not exist in that package, small ground pads of a converter left open beside its large one, and two pins that are alone on a named net. The first three look like real faults of the boards; the ground pads do little harm, the last two may be intended. The other 12 are in the 55 older netlists: another crossed USB pair (four lines), a battery that is charged through the body diode of a transistor (its designer names that as a limitation of the board), two enable or reset pins that nothing holds (right only if the datasheet names a pull inside the chip), and five pins that are alone on a named net. No other finding has been confirmed by a designer. A last check against datasheets turned one more line from a violation into a question: an enable pin that is joined to a supply pin which the chip feeds itself.
- **Planted faults.** One fault at a time, by a script, in these and the older public boards, 82 netlists, one per design. The author of the rules chose the kinds, so this says how often a rule fails on foreign names and symbols, not how many faults are found in general:

| Planted | New violation | Question | Silent |
|---|---|---|---|
| A wire cut off one pin | 214 of 214 | 0 | 0 |
| CC resistor removed, or 51 kOhm | 72 of 72 | 0 | 0 |
| Supply and ground exchanged | 115 of 117 | 0 | 2 |
| SDA and SCL exchanged | 39 of 41 | 0 | 2 |
| Enable or reset left open | 75 of 80 | 2 | 3 |
| Bootstrap capacitor removed, or tied to ground | 60 of 68 | 3 | 5 |
| USB D+ and D- exchanged | 43 of 49 | 0 | 6 |
| SPI data lines exchanged (new rule) | 23 of 28 | 0 | 5 |
| Source and drain exchanged | 56 of 79 | 11 | 12 |
| Gate resistor to ground or supply removed | 18 of 40 | 9 | 13 |
| I2C pull-ups removed | 24 of 58 | 32 | 2 |
| Electrolytic capacitor reversed (new rule) | 32 of 115 | 70 | 13 |

Silent cases are mostly nets without a telling name, gates that something else may hold, and motor drivers with a controller inside, whose `BOOT1` may be either kind of pin. A reversed capacitor is often only a question, because only names that leave no doubt (`+12V`, `VCC`) count as proof, a rail called `VOUT` may be negative, and footprints outside the KiCad library may count their pins the other way; with the rail in `--rails` or in the board graph, and a `CP_` footprint of the KiCad library or poles named in the symbol, it is a violation.

- **Broken projects.** Twelve ways to hand over a wrong project (an old netlist, a parts list of another revision, a deleted sheet, switched-off design rules, and so on) were tried on KiCad 10 projects with KiCad 9 installed. Eleven were named, and none returned exit code 0. The twelfth, Gerber files of another board, could not be checked with this KiCad version, and the output says so.

## Limits of this test

- Five boards, 174 counted faults, and pickers that are AI models rather than engineers with field returns. The same model families were used while developing the checks, so they may share blind spots.
- The board descriptions were filled in carefully, four of the five by the developer of the tool. The other one came from the agent that designed the board and was completed for round 5 by someone who had seen the faults of round 4. With empty limits the tool answers `MISSING`, not a verdict.
- A later version is not automatically better: repeat the test after changing rules, with new faults.

## Run it on your own board

1. Get `check` to return 0 or only known findings on the untouched board.
2. Ask someone who does not know the rules for ten faults. Change the netlist or a copy of the layout, one fault at a time.
3. Compare the new lines with the untouched run, and write down the misses too. An [issue](https://github.com/bytarik/hardware-engineering-skills/issues) with a missed fault helps most.
