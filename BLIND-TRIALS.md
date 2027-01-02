# Blind trials of the board graph

How well does `board_graph.py` find design faults that its author did not choose? These are the raw results, misses included.

## Method

- **Boards:** two real designs. *Vehicle*: 18-56 V battery, two 25 A motor bridges, three regulators, CAN, brake chopper, several hundred parts. *Sensor*: USB 5 V, one buck regulator, radio module, radar, infrared transmitter. They are private, so parts are described here instead of named.
- **Pickers:** two different AI models, each in a fresh session. They got a parts, net, and track list and the request to pick ten realistic design faults per board. They were not told that a tool exists or what it looks at.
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

The untouched boards produced no false violation in any round. One violation on the vehicle board is real: the current-limit resistor of a power switch was chosen from the typical curve (1.16 A planned, 1.09 A guaranteed).

Between the rounds the gaps were closed and limits from the datasheets were added to the two board descriptions, so a fault of a kind seen before is easier. Counting only kinds of faults that round 1 did not contain, round 2 found **7 of 11**. In round 3, 16 of the 19 faults were of kinds seen before, and **1 of the 3** new kinds was found. Round 3 was not planned: a second run of picker B was opened only after the rules of round 2 were finished, which makes it a fair test of them, but a small one.

## What was missed in the last two rounds

| Fault | Round | Why |
|---|---|---|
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

## Limits of this test

- Two boards, 96 counted faults, and pickers that are AI models rather than engineers with field returns. The same model families were used while developing the checks, so they may share blind spots.
- The board descriptions were filled in carefully. With empty limits the tool answers `MISSING`, not a verdict.
- A later version is not automatically better: repeat the test after changing rules, with new faults.

## Run it on your own board

1. Get `check` to return 0 or only known findings on the untouched board.
2. Ask someone who does not know the rules for ten faults. Change the netlist or a copy of the layout, one fault at a time.
3. Compare the new lines with the untouched run, and write down the misses too. An [issue](https://github.com/bytarik/hardware-engineering-skills/issues) with a missed fault helps most.
