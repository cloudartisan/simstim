# Room Check

Run `python3 wireless-control/cli.py room-check` on the host with the matching
firmware and bridge installed. It requests one fresh ambient-light measurement
over the existing authenticated SIMSTIM connection. The camera, microphone,
speaker and motors are not used. No background polling, history or automation
is enabled.

The JSON `result` contains `ch0_counts` and `ch1_counts` from the LTR-553. These
are raw optical readings, not calibrated lux or an indication of who is in the
room. An error means no valid measurement was obtained, not that it was dark.

For physical acceptance, use the command before and after changing the room
lighting, leaving the device and its display unchanged. Check that the numbers
respond to the change, then return towards the baseline when the light is
restored. Record the running firmware identity and use the same device and
authenticated connection throughout. Keep an unavailable result separate from
a valid zero reading.