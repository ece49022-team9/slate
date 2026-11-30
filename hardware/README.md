# Hardware

Keep the team's native schematic and board sources here, including any project-specific libraries needed to open them. `board-prototype.toml` is the ESP32-WROOM-32 breadboard's pin map and `board.toml` is the PCB's. Firmware configuration must follow the hardware revision.

Open `ESP32_PRELIM_DESIGN.kicad_pro` with KiCad 10. The board is a routed four-layer 66 by 40 mm PCB around an ESP32-S3-WROOM-1-N16R8, and `gerber/slate_gerber.zip` holds the fabricated copper, which matches the current `.kicad_pcb`. DRC reports no unconnected pads and no schematic parity issues. `SLATE_Assembly_Parts.pdf` is the hand assembly list.

`board.toml` is the PCB's GPIO map and `make board` checks it against the module's routed pads. `esp32-s3-bringup.md` has the first power-up checklist and `make pcb-check`, and `power-testing.md` covers the power circuit.
