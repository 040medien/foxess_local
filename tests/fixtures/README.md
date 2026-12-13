# Telemetry replay fixtures

Both files contain one synthetic 251-byte telemetry frame with a 238-byte
payload and a valid Modbus CRC. The M1 fixture has two PV inputs and an AC fault
word. The Q1 fixture has four PV inputs and a nonzero word at the same offset.

Telemetry frames carry no serial. When replaying them with registration frames,
use the placeholder serials `60MLAB000000001` and `60QLAB000000001`.
